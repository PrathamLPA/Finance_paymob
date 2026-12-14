"""What the customer bought, as opposed to what they enquired about.

With ``admissions_bought_courses`` on, the Admissions form holds the order: the courses,
the amount of each (tax included) and the tax. The lead's own Products stay as the
enquiry and are never changed by the app. Everything that used to read the order from
the lead's Products reads ``order_rows`` instead.

Leads paid before the form held anything, and cross-sell leads made by an earlier split,
have no entries: for them the lead's Products are still the order.
"""

from __future__ import annotations

import logging
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models.app_setting import AppSetting
from app.models.customer_workflow import CustomerWorkflow
from app.models.lead_admission import LeadBoughtCourse
from app.models.lead_split import LeadSplit

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")


def active(settings: Settings) -> bool:
    return bool(settings.admissions_enabled and settings.admissions_bought_courses)


def entries(db: Session, lead_id: int) -> list[LeadBoughtCourse]:
    return list(db.scalars(
        select(LeadBoughtCourse)
        .where(LeadBoughtCourse.lead_id == int(lead_id))
        .order_by(LeadBoughtCourse.position, LeadBoughtCourse.id)
    ).all())


def holds_order(db: Session, settings: Settings, lead_id: int) -> bool:
    """The Admissions form, not the lead's Products, is the order of this lead."""
    if not active(settings) or not lead_id:
        return False
    if entries(db, lead_id):
        return True
    # Nothing added yet: a new lead has no order; one already paid or split keeps its
    # Products as the order, as it was before.
    paid = db.scalar(
        select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == int(lead_id))
    )
    if paid is not None and Decimal(paid.amount_paid or 0) > 0:
        return False
    return db.scalar(select(LeadSplit.id).where(LeadSplit.child_lead_id == int(lead_id))) is None


def row_of(entry: LeadBoughtCourse) -> dict[str, Any]:
    """The entry as a Bitrix product row. The price is the final amount, tax inside."""
    return {
        "productId": int(entry.product_id),
        "productName": entry.product_name,
        "price": float(entry.price or 0),
        "quantity": 1,
        "taxRate": float(entry.tax_rate or 0),
        "taxIncluded": "Y",
    }


def all_rows(db: Session, lead_id: int) -> list[dict[str, Any]]:
    """Every course of the order, those moved to their own leads included."""
    return [row_of(e) for e in entries(db, lead_id)]


async def order_rows(
    db: Session, settings: Settings, bitrix: Any, lead_id: int
) -> list[dict[str, Any]]:
    """The courses this lead is selling now: after a split, only the ones it kept."""
    if not holds_order(db, settings, lead_id):
        return await bitrix.list_product_rows(owner_type="L", owner_id=int(lead_id))
    rows = all_rows(db, lead_id)
    moved = {
        int(row.get("productId") or 0)
        for split in db.scalars(select(LeadSplit).where(LeadSplit.parent_lead_id == int(lead_id)))
        for row in (split.rows or [])
    }
    return [r for r in rows if r["productId"] not in moved]


def total(db: Session, lead_id: int) -> Decimal:
    amount = sum((Decimal(e.price or 0) for e in entries(db, lead_id)), Decimal("0"))
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def names(db: Session, lead_id: int) -> list[str]:
    return [e.product_name for e in entries(db, lead_id)]


# ── enquired and bought ─────────────────────────────────────────────────────
def _norm(name: Any) -> str:
    return " ".join(str(name or "").lower().split())


def _pid(row: dict[str, Any]) -> int:
    try:
        return int(row.get("productId", row.get("PRODUCT_ID")) or 0)
    except (TypeError, ValueError):
        return 0


async def enquired(bitrix: Any, lead_id: int) -> list[dict[str, Any]]:
    """The courses on the lead's Products, with the catalog course each one belongs to."""
    out: list[dict[str, Any]] = []
    for row in await bitrix.list_product_rows(owner_type="L", owner_id=int(lead_id)):
        pid = _pid(row)
        name = str(row.get("productName") or row.get("PRODUCT_NAME") or "").strip()
        if not (pid or name):
            continue
        course = await bitrix.get_catalog_course(pid) if pid else None
        out.append({
            "product_id": pid or None,
            "family_id": (course or {}).get("family_id") or pid or None,
            "name": name or (course or {}).get("name") or "Course",
            "price": row.get("price", row.get("PRICE")),
        })
    return out


def matching_bundle(
    db: Session, lead_id: int, bundles: list[dict[str, Any]], asked: list[dict[str, Any]]
) -> int | None:
    """Which bought bundle is the enquired course; None when none of it was bought."""
    families = {e.product_id: e.family_id for e in entries(db, lead_id)}
    wanted_ids = [a["family_id"] for a in asked if a.get("family_id")]
    wanted_names = [_norm(a["name"]) for a in asked]
    # In the order of the enquiry, so the first course asked about wins.
    for family, name in zip(
        wanted_ids + [None] * len(wanted_names), [None] * len(wanted_ids) + wanted_names
    ):
        for index, bundle in enumerate(bundles):
            for product in bundle["products"]:
                if family is not None and families.get(_pid(product)) == family:
                    return index
                if name and _norm(product.get("productName")) == name:
                    return index
    return None


# ── the enquiry lead when its course was not bought ─────────────────────────
def _not_bought_key(lead_id: int) -> str:
    return f"split_parent_not_bought:{int(lead_id)}"


def mark_not_bought(db: Session, lead_id: int) -> None:
    if db.get(AppSetting, _not_bought_key(lead_id)) is None:
        db.add(AppSetting(key=_not_bought_key(lead_id), value="1"))
        db.commit()


def parent_not_bought(db: Session, lead_id: int) -> bool:
    """The lead was split and none of what it enquired about is part of the order."""
    return bool(lead_id) and db.get(AppSetting, _not_bought_key(lead_id)) is not None


def main_lead(db: Session, lead_id: int) -> int:
    """The lead whose Sales card the order's money cards are copied from."""
    if not parent_not_bought(db, lead_id):
        return int(lead_id)
    first = db.scalars(
        select(LeadSplit).where(LeadSplit.parent_lead_id == int(lead_id)).order_by(LeadSplit.id)
    ).first()
    return int(first.child_lead_id) if first and first.child_lead_id else int(lead_id)


async def close_as_lost(bitrix: Any, lead_id: int) -> bool:
    """Move the enquiry lead to Deal Lost: by its Bitrix trigger when one is set, and by
    setting the stage when there is none or it did not move the lead."""
    try:
        await bitrix.trigger_lead_lost(int(lead_id))
    except Exception:
        logger.warning("Deal Lost trigger failed | lead=%s", lead_id, exc_info=True)
    try:
        if str((await bitrix.get_lead(int(lead_id))).get("STATUS_ID") or "") != "JUNK":
            await bitrix.update_lead_fields(int(lead_id), {"STATUS_ID": "JUNK"})
    except Exception:
        logger.exception("Enquiry lead not moved to Deal Lost | lead=%s", lead_id)
        return False
    return True
