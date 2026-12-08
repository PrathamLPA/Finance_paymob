"""The money of an order that was split into one lead per course.

The app keeps the WHOLE order (``customer_workflows.total_amount`` / ``amount_paid`` and the
stored instalment plan). Bitrix shows it two ways:

  * every course's lead and Sales card: that course's share of the total, of each
    instalment and of what is paid (the parent lead too),
  * Finance, Balance Due and General: the whole order.

The shares are rounded so they add up to the cent, both across the courses and across the
instalments. Because the parent lead holds only its own share, its amounts must never be read
back as the order's: see ``order_view``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models.app_setting import AppSetting
from app.models.customer_workflow import CustomerWorkflow
from app.models.lead_split import LeadSplit
from app.services.bought_courses import parent_not_bought

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")


def _money(value: Decimal) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def splits_of(db: Session, lead_id: int) -> list[LeadSplit]:
    return list(db.scalars(
        select(LeadSplit).where(LeadSplit.parent_lead_id == int(lead_id)).order_by(LeadSplit.id)
    ).all())


def parent_of(db: Session, lead_id: int) -> int | None:
    """The parent lead of a cross-sell lead; None for any other lead."""
    if not lead_id:
        return None
    row = db.scalars(select(LeadSplit).where(LeadSplit.child_lead_id == int(lead_id))).first()
    return int(row.parent_lead_id) if row else None


def is_split_order(db: Session, workflow: CustomerWorkflow) -> bool:
    return bool(workflow.bitrix_lead_id) and bool(splits_of(db, workflow.bitrix_lead_id))


# ── the parent's course price ───────────────────────────────────────────────
def _parent_key(lead_id: int) -> str:
    return f"split_parent_amount:{int(lead_id)}"


def remember_parent_amount(db: Session, lead_id: int, amount: Decimal) -> None:
    """Saved when the order is split, so a later product edit cannot move the shares."""
    if db.get(AppSetting, _parent_key(lead_id)) is None:
        db.add(AppSetting(key=_parent_key(lead_id), value=str(_money(amount))))
        db.commit()


async def parent_amount(db: Session, bitrix: Any, lead_id: int) -> Decimal:
    row = db.get(AppSetting, _parent_key(lead_id))
    if row and row.value:
        return Decimal(row.value)
    total = Decimal("0")
    for product in await bitrix.list_product_rows(owner_type="L", owner_id=int(lead_id)):
        total += Decimal(str(product.get("price") or 0)) * Decimal(str(product.get("quantity") or 1))
    return _money(total)


# ── the arithmetic ──────────────────────────────────────────────────────────
def fitted_plan(amounts: list[Decimal], total: Decimal) -> list[Decimal]:
    """The instalments made to add up to the total: filled in order, the last one takes
    whatever is left. A plan that already matches is unchanged."""
    total = _money(total)
    out: list[Decimal] = []
    left = total
    for position, amount in enumerate(amounts):
        piece = left if position == len(amounts) - 1 else min(_money(amount), left)
        out.append(piece)
        left -= piece
    return out


def order_plan(workflow: CustomerWorkflow) -> list[tuple[int, Decimal]]:
    """(number, amount) of the stored whole-order plan, adding up to the order total."""
    rows = sorted(workflow.installments or [], key=lambda r: r.installment_number)
    if not rows:
        return [(1, _money(workflow.total_amount))]
    amounts = fitted_plan([Decimal(r.amount) for r in rows], workflow.total_amount)
    return [(r.installment_number, amount) for r, amount in zip(rows, amounts)]


@dataclass
class Share:
    total: Decimal
    paid: Decimal
    installments: list[tuple[int, Decimal]]

    @property
    def remaining(self) -> Decimal:
        return max(self.total - self.paid, Decimal("0.00"))


def allocate(
    weights: list[Decimal],
    total: Decimal,
    plan: list[tuple[int, Decimal]],
    paid: Decimal,
) -> list[Share]:
    """Share the order between the courses in proportion to their prices."""
    if sum(weights, Decimal("0")) <= 0:
        weights = [Decimal("1")] * len(weights)
    whole = sum(weights, Decimal("0"))
    edges = [Decimal("0")]
    for weight in weights:
        edges.append(edges[-1] + weight)

    def piece(index: int, amount: Decimal) -> Decimal:
        # Rounding running totals (not each share) is what makes everything add up.
        return _money(amount * edges[index + 1] / whole) - _money(amount * edges[index] / whole)

    shares: list[Share] = []
    for index in range(len(weights)):
        running, before = Decimal("0"), Decimal("0.00")
        installments: list[tuple[int, Decimal]] = []
        for number, amount in plan:
            running += amount
            upto = piece(index, running)
            installments.append((number, upto - before))
            before = upto
        shares.append(Share(piece(index, _money(total)), piece(index, _money(paid)), installments))
    return shares


async def course_shares(
    db: Session, bitrix: Any, workflow: CustomerWorkflow
) -> list[tuple[int, Share]]:
    """(lead id, share) for the parent first and then every course that was moved out.
    A parent that bought nothing of what it enquired about has no share: it is left out
    and keeps its amounts."""
    lead_id = int(workflow.bitrix_lead_id)
    splits = splits_of(db, lead_id)
    first = await parent_amount(db, bitrix, lead_id)
    weights = [first] + [Decimal(s.amount) for s in splits]
    # Before this module, the order total could be overwritten with the parent course's
    # price (the parent lead holds only that course after the split). Put it back.
    if splits and workflow.total_amount == first and sum(weights) > first:
        workflow.total_amount = _money(sum(weights, Decimal("0")))
        db.commit()
        logger.warning("Order total restored after split | lead=%s total=%s", lead_id, workflow.total_amount)
    shares = allocate(weights, workflow.total_amount, order_plan(workflow), workflow.amount_paid)
    leads = [lead_id] + [int(s.child_lead_id or 0) for s in splits]
    pairs = [(lead, share) for lead, share in zip(leads, shares) if lead]
    if parent_not_bought(db, lead_id):
        pairs = [(lead, share) for lead, share in pairs if lead != lead_id]
    return pairs


# ── reading the parent lead ─────────────────────────────────────────────────
def _installment_codes(settings: Settings, *, deal: bool) -> dict[int, str]:
    prefix = "bitrix_field_deal_installment_" if deal else "bitrix_field_installment_"
    return {n: (getattr(settings, f"{prefix}{n}", "") or "").strip() for n in range(1, 5)}


def order_view(
    db: Session, settings: Settings, workflow: CustomerWorkflow, lead: dict[str, Any]
) -> dict[str, Any]:
    """The parent lead as the order: for a split order its amounts are replaced by the
    stored whole-order ones. Any other lead is returned unchanged."""
    if not lead or not is_split_order(db, workflow):
        return lead
    view = dict(lead)
    currency = workflow.currency or "AED"
    total = _money(workflow.total_amount)
    view["OPPORTUNITY"] = str(total)
    view[settings.bitrix_field_lead_total_amount] = f"{total}|{currency}"
    view[settings.bitrix_field_complete_paid_amount] = str(_money(workflow.amount_paid))
    if workflow.installments:
        codes = _installment_codes(settings, deal=False)
        for number, amount in order_plan(workflow):
            if codes.get(number):
                view[codes[number]] = f"{amount}|{currency}"
    return view


# ── writing ─────────────────────────────────────────────────────────────────
def deal_installment_fields(
    settings: Settings, installments: list[tuple[int, Decimal]], currency: str
) -> dict[str, Any]:
    codes = _installment_codes(settings, deal=True)
    return {codes[n]: f"{amount}|{currency}" for n, amount in installments if codes.get(n)}


def _lead_fields(
    settings: Settings, lead: dict[str, Any], share: Share, currency: str, *, has_plan: bool
) -> dict[str, Any]:
    wanted: dict[str, Any] = {
        settings.bitrix_field_lead_total_amount: f"{share.total}|{currency}",
        settings.bitrix_field_total_amount: f"{share.total}|{currency}",
        settings.bitrix_field_complete_paid_amount: str(share.paid),
        settings.bitrix_field_amount_paid: str(share.paid),
        settings.bitrix_field_remaining_balance: str(share.remaining),
    }
    codes = _installment_codes(settings, deal=False)
    for number, amount in share.installments:
        # With no stored plan, only an instalment somebody filled is corrected.
        if codes.get(number) and (has_plan or lead.get(codes[number])):
            wanted[codes[number]] = f"{amount}|{currency}"
    # Only fields the lead really has.
    out = {code: value for code, value in wanted.items() if code and code in lead}
    status = (settings.bitrix_field_complete_paid_status or "").strip()
    if status and share.paid > 0:
        out[status] = (
            settings.bitrix_complete_paid_status_fully_paid_enum
            if share.remaining <= 0
            else settings.bitrix_complete_paid_status_partially_paid_enum
        )
    return out


async def write_course_shares(
    db: Session, settings: Settings, bitrix: Any, workflow: CustomerWorkflow
) -> None:
    """Put each course's share on its lead and on its Sales card (when it has one).
    Safe to run any number of times: the numbers always come from the stored order."""
    from app.integrations.base import PaymentSummary

    currency = workflow.currency or "AED"
    sales_category = str(settings.bitrix_sales_pipeline_id or "16")
    for lead_id, share in await course_shares(db, bitrix, workflow):
        lead = await bitrix.get_lead(lead_id)
        fields = _lead_fields(
            settings, lead, share, currency, has_plan=bool(workflow.installments)
        )
        if fields:
            await bitrix.update_lead_fields(lead_id, fields)
        deal_ids: list[int] = []
        for deal in await bitrix.find_deals({"CATEGORY_ID": sales_category, "LEAD_ID": lead_id}):
            deal_ids.append(int(deal["ID"]))
            # The course's B2C Operations card hangs off its Sales card, not off the lead.
            if (settings.bitrix_b2c_pipeline_id or "").strip():
                deal_ids += await bitrix.list_b2c_ops_deal_ids_for_sales(int(deal["ID"]))
        for deal_id in deal_ids:
            if workflow.installments:
                await bitrix.update_deal_fields(
                    deal_id, deal_installment_fields(settings, share.installments, currency)
                )
            await bitrix.update_deal_payment_summary(deal_id, PaymentSummary(
                total_amount=share.total,
                amount_paid=share.paid,
                remaining_balance=share.remaining,
                currency=currency,
                latest_transaction_id=None,
                payment_percentage=workflow.payment_percentage(),
                payment_status=workflow.payment_status,
            ))
