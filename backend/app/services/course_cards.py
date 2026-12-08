"""One Sales card and one B2C Ops card per course, and one set of money cards, per paid lead.

Bitrix robots make ONE set of cards when a lead is won (Sales, then copies into General,
Finance, Balance Due, B2C Operations and Current Revenue), so a lead with three courses
gets one Ops card for all three. With this option on, the app makes the cards itself for
a lead with two or more courses:

  * per course:  a Sales card and a B2C Ops card (that course's products, price, share of
                 the payment and admission details)
  * per order:   one Finance, one Balance Due, one Current Revenue and one General card
                 (every product, the full total and the full payment)
  * AM card:     for a new student only, made exactly the way bitrix-cleanup makes one
                 (contact only, nothing from the sale); a returning student keeps theirs

Every card carries every lead field (lead_to_deal_fields.json, worked out from real
conversions), the lead's contact and company, and the payment details. The lead gets a
marker field before anything moves, and each card gets its own card key; the robots that
create cards skip leads and deals that carry these (a condition set once in Bitrix).

Leads with one course, and every lead while the option is off, go through the robots
exactly as before.
"""

from __future__ import annotations

import json
import logging
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.integrations.factory import get_bitrix_client
from app.models.app_setting import AppSetting
from app.models.customer_workflow import CustomerWorkflow
from app.models.workflow_card import (
    KIND_BALANCE_DUE,
    KIND_CURRENT_REVENUE,
    KIND_FINANCE,
    KIND_AM,
    KIND_GENERAL,
    KIND_OPS,
    KIND_SALES,
    WorkflowCard,
)

logger = logging.getLogger(__name__)

SETTING_ENABLED = "course_cards_enabled"
MAP_FILE = Path(__file__).resolve().parent.parent / "content" / "lead_to_deal_fields.json"

STANDARD_FIELDS = (
    "CONTACT_ID", "COMPANY_ID", "SOURCE_ID", "SOURCE_DESCRIPTION", "COMMENTS", "CURRENCY_ID",
    "UTM_SOURCE", "UTM_MEDIUM", "UTM_CAMPAIGN", "UTM_CONTENT", "UTM_TERM",
)
CENT = Decimal("0.01")


@lru_cache(maxsize=1)
def field_map() -> dict[str, dict[str, Any]]:
    """{lead field: {"deal": deal field, "type": ...}} (checked against real conversions)."""
    return json.loads(MAP_FILE.read_text(encoding="utf-8"))


def _blank(value: Any) -> bool:
    return value in (None, "", [], {}, False)


def _money(value: Any) -> tuple[Decimal, str] | None:
    """(amount, currency) from 1575, "1575" or "1575|AED"; None when not an amount."""
    if _blank(value):
        return None
    text = str(value).strip()
    amount, _, currency = text.partition("|")
    try:
        return Decimal(amount.replace(",", "")), currency
    except InvalidOperation:
        return None


def scale_money(value: Any, ratio: Decimal) -> Any:
    parsed = _money(value)
    if parsed is None:
        return value
    amount, currency = parsed
    scaled = (amount * ratio).quantize(CENT, rounding=ROUND_HALF_UP)
    if currency:
        return f"{scaled}|{currency}"
    return float(scaled) if isinstance(value, (int, float)) else str(scaled)


def lead_to_deal_fields(
    lead: dict[str, Any],
    *,
    lead_enum_ids: dict[str, dict[str, str]],
    deal_enum_ids: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """Every filled lead field written onto its deal field (choices matched by label)."""
    out: dict[str, Any] = {}
    for lead_code, spec in field_map().items():
        value = lead.get(lead_code)
        if _blank(value):
            continue
        deal_code = spec["deal"]
        if spec.get("type") == "enumeration":
            by_id = {v: k for k, v in (lead_enum_ids.get(lead_code) or {}).items()}
            targets = deal_enum_ids.get(deal_code) or {}

            def remap(one: Any) -> str | None:
                label = by_id.get(str(one))
                return targets.get(label) if label else None

            if isinstance(value, list):
                mapped = [m for m in (remap(v) for v in value) if m]
                if mapped:
                    out[deal_code] = mapped
            else:
                mapped_one = remap(value)
                if mapped_one:
                    out[deal_code] = mapped_one
            continue
        out[deal_code] = value
    for code in STANDARD_FIELDS:
        if not _blank(lead.get(code)) and str(lead.get(code)) != "0":
            out[code] = lead[code]
    return out


class CourseCardBuilder:
    def __init__(self, db: Session, settings: Settings | None = None, bitrix: Any = None):
        self.db = db
        self.settings = settings or get_settings()
        self.bitrix = bitrix or get_bitrix_client(self.settings)

    # ── the switch ────────────────────────────────────────────────────────────
    def is_on(self) -> bool:
        row = self.db.get(AppSetting, SETTING_ENABLED)
        return bool(row and row.value == "1")

    def missing_setup(self) -> list[str]:
        """What has to be in place before the option may be switched on."""
        missing = []
        if not (self.settings.bitrix_field_deal_card_key or "").strip():
            missing.append("BITRIX_FIELD_DEAL_CARD_KEY (deal field for the card key)")
        if not (self.settings.bitrix_field_lead_cards_by_app or "").strip():
            missing.append("BITRIX_FIELD_LEAD_CARDS_BY_APP (lead field for the marker)")
        return missing

    def active(self) -> bool:
        return self.is_on() and not self.missing_setup()

    def status(self) -> dict[str, Any]:
        built = self.db.scalars(
            select(WorkflowCard.lead_id).distinct()
        ).all()
        return {
            "enabled": self.is_on(),
            "missing_setup": self.missing_setup(),
            "leads_with_cards": len(built),
            "cards_made": self.db.query(WorkflowCard).count(),
        }

    def set_on(self, on: bool, staff_id: int | None) -> dict[str, Any]:
        if on and self.missing_setup():
            raise ValueError(
                "Set up first: " + "; ".join(self.missing_setup())
                + ". Without these the robots would make a second set of cards."
            )
        row = self.db.get(AppSetting, SETTING_ENABLED)
        if row is None:
            row = AppSetting(key=SETTING_ENABLED, value="0")
            self.db.add(row)
        row.value = "1" if on else "0"
        row.updated_by_id = staff_id
        self.db.commit()
        return self.status()

    # ── building ──────────────────────────────────────────────────────────────
    async def build(
        self, workflow: CustomerWorkflow, *, context: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Make the cards for this paid lead. Safe to run again: it never makes a card twice.

        Returns {"status": "built", ...} when the app made the cards; any other status
        means the lead goes through the Bitrix robots as before.
        """
        from app.integrations.bitrix import (
            CATALOG_PRODUCT_KIND_KEY,
            _bundle_display_name,
            is_catalog_addon_kind,
            _bundle_opportunity,
            build_deal_payment_fields_from_lead,
            expand_course_bundle_units,
            payment_field_codes,
        )
        from app.services.admission_service import AdmissionService, product_key

        if not self.active():
            return {"status": "off"}
        lead_id = int(workflow.bitrix_lead_id)
        lead = await self.bitrix.get_lead(lead_id)
        from app.services import bought_courses

        rows = await bought_courses.order_rows(self.db, self.settings, self.bitrix, lead_id)
        rows = await self.bitrix.enrich_product_rows_with_catalog(rows)
        units = [u for u in expand_course_bundle_units(rows) if u]
        already = self.db.scalars(
            select(WorkflowCard).where(WorkflowCard.lead_id == lead_id)
        ).first()
        if len(units) < 2 and already is None:
            return {"status": "single_course", "courses": len(units)}
        if _blank(lead.get("CONTACT_ID")) or str(lead.get("CONTACT_ID")) == "0":
            logger.warning("Course cards: lead %s has no contact; left to the robots", lead_id)
            return {"status": "no_contact"}

        # The marker goes on first, so no lead robot makes its own set of cards.
        await self.bitrix.update_lead_fields(
            lead_id, {self.settings.bitrix_field_lead_cards_by_app: "Yes"}
        )

        context = dict(context or {})
        lead_enums = await self.bitrix.get_entity_enum_ids("lead")
        deal_enums = await self.bitrix.get_entity_enum_ids("deal")
        base = lead_to_deal_fields(lead, lead_enum_ids=lead_enums, deal_enum_ids=deal_enums)
        base.update(build_deal_payment_fields_from_lead(self.settings, lead, context))
        try:
            base.update(await self.bitrix.file_payloads_from_lead(lead) or {})
        except Exception:
            logger.exception("Course cards: invoice/proof files not copied | lead=%s", lead_id)
        currency = str(lead.get("CURRENCY_ID") or workflow.currency or "AED")
        base["CURRENCY_ID"] = currency
        title = str(lead.get("TITLE") or workflow.customer_name or f"Lead {lead_id}")

        # Money fields that belong to one course on per-course cards.
        money_codes = {
            c for c in (
                self.settings.bitrix_field_deal_total_amount,
                self.settings.bitrix_field_deal_amount_paid,
                self.settings.bitrix_field_deal_remaining_balance,
                self.settings.bitrix_field_deal_installment_1,
                self.settings.bitrix_field_deal_installment_2,
                self.settings.bitrix_field_deal_installment_3,
                self.settings.bitrix_field_deal_installment_4,
            ) if c
        }
        for lead_code in payment_field_codes(self.settings):
            spec = field_map().get(lead_code)
            if spec and spec.get("type") in ("money", "double", "string"):
                money_codes.add(spec["deal"])

        prices = [Decimal(str(_bundle_opportunity(u) or "0")) for u in units]
        total = sum(prices, Decimal("0"))
        if total <= 0:
            total = Decimal(str(lead.get("OPPORTUNITY") or "0"))
        sales_owner = lead.get("ASSIGNED_BY_ID")
        paid_in_full = Decimal(str(workflow.remaining_balance or "0")) <= 0
        names = [_bundle_display_name(u) for u in units]

        ops_owners: list[Any] = []
        if self.settings.bitrix_b2c_ops_assign_by_course_handling_dept:
            try:
                from app.services.b2c_ops_course_assignment import assignees_for_course_units

                ops_owners = await assignees_for_course_units(self.bitrix, names, db=self.db)
            except Exception:
                logger.exception("Course cards: Ops owners not resolved | lead=%s", lead_id)

        admissions = AdmissionService(self.db, self.settings, self.bitrix)
        made: list[dict[str, Any]] = []
        sales_ids: list[int] = []
        ops_ids: list[int] = []
        for n, (unit, name, price) in enumerate(zip(units, names, prices), start=1):
            if total > 0:
                ratio = (price / total) if price > 0 else Decimal("0")
            else:
                ratio = Decimal(1) / Decimal(len(units))
            course_row = next(
                (r for r in unit if not is_catalog_addon_kind(r.get(CATALOG_PRODUCT_KIND_KEY))),
                unit[0],
            )
            course_key = product_key(course_row)
            fields = dict(base)
            for code in money_codes:
                if code in fields:
                    fields[code] = scale_money(fields[code], ratio)
            fields.update(
                await admissions.deal_fields_for_rows(lead_id, unit, currency=currency)
            )
            fields["TITLE"] = f"{title} - {name}"
            fields["OPPORTUNITY"] = str(price.quantize(CENT))

            sales_id = await self._card(
                workflow, kind=KIND_SALES, n=n, course_key=course_key, course_name=name,
                category=str(self.settings.bitrix_sales_pipeline_id or "16"),
                stage=(self.settings.course_cards_sales_stage_paid if paid_in_full
                       else self.settings.course_cards_sales_stage_partial),
                owner=sales_owner, fields={**fields, "LEAD_ID": lead_id}, rows=unit, amount=price,
            )
            sales_ids.append(sales_id)
            ops_owner = ops_owners[n - 1] if n - 1 < len(ops_owners) and ops_owners[n - 1] else sales_owner
            ops_fields = dict(fields)
            original = (self.settings.bitrix_field_original_deal_id or "").strip()
            if original:
                ops_fields[original] = sales_id
            ops_id = await self._card(
                workflow, kind=KIND_OPS, n=n, course_key=course_key, course_name=name,
                category=str(self.settings.bitrix_b2c_pipeline_id or "42"),
                stage=self.settings.course_cards_ops_stage,
                owner=ops_owner, fields=ops_fields, rows=unit, amount=price,
            )
            ops_ids.append(ops_id)
            made += [{"kind": KIND_SALES, "course": name, "deal_id": sales_id},
                     {"kind": KIND_OPS, "course": name, "deal_id": ops_id}]

        whole = {**base, "TITLE": title, "OPPORTUNITY": str(total.quantize(CENT))}
        money_owner = self.settings.course_cards_money_owner_id or sales_owner
        whole_cards = (
            (KIND_FINANCE, self.settings.course_cards_finance_category,
             self.settings.course_cards_finance_stage),
            (KIND_BALANCE_DUE, self.settings.course_cards_balance_due_category,
             self.settings.course_cards_balance_due_stage),
            (KIND_CURRENT_REVENUE, self.settings.course_cards_current_revenue_category,
             self.settings.course_cards_current_revenue_stage),
            (KIND_GENERAL, "0", self.settings.course_cards_general_stage),
        )
        finance_id = None
        for kind, category, stage in whole_cards:
            deal_id = await self._card(
                workflow, kind=kind, n=1, course_key=None, course_name=None,
                category=str(category), stage=stage, owner=money_owner,
                fields=whole, rows=rows, amount=total,
            )
            if kind == KIND_FINANCE:
                finance_id = deal_id
            made.append({"kind": kind, "deal_id": deal_id})

        am_id = await self._am_card(workflow, lead)
        if am_id:
            made.append({"kind": KIND_AM, "deal_id": am_id})

        workflow.sales_deal_id = sales_ids[0]
        workflow.finance_deal_id = finance_id
        workflow.b2c_deal_id = ops_ids[0]
        workflow.b2c_deal_ids = list(ops_ids)
        self.db.commit()
        logger.info(
            "Course cards made | lead=%s courses=%s sales=%s ops=%s finance=%s",
            lead_id, len(units), sales_ids, ops_ids, finance_id,
        )
        return {"status": "built", "courses": len(units), "cards": made}

    async def _card(
        self,
        workflow: CustomerWorkflow,
        *,
        kind: str,
        n: int,
        course_key: str | None,
        course_name: str | None,
        category: str,
        stage: str,
        owner: Any,
        fields: dict[str, Any],
        rows: list[dict[str, Any]],
        amount: Decimal,
    ) -> int:
        """Create one card, or return the one already made for this key."""
        lead_id = int(workflow.bitrix_lead_id)
        key = f"LP-{lead_id}-{kind}-{n}"
        record = self.db.scalar(select(WorkflowCard).where(WorkflowCard.card_key == key))
        if record is not None and record.bitrix_deal_id:
            return int(record.bitrix_deal_id)
        if record is None:
            record = WorkflowCard(
                workflow_id=workflow.id, lead_id=lead_id, card_key=key, kind=kind,
                course_key=course_key, course_name=(course_name or None),
                category_id=category, amount=amount,
            )
            self.db.add(record)
            self.db.commit()
        key_field = self.settings.bitrix_field_deal_card_key
        # Made before a crash but not recorded: find it by its key instead of making another.
        found = await self.bitrix.find_deal_ids_by_field(key_field, key)
        if found:
            deal_id = found[0]
        else:
            deal_id = await self.bitrix.add_deal(
                {
                    **fields,
                    "CATEGORY_ID": category,
                    "STAGE_ID": stage,
                    "ASSIGNED_BY_ID": owner,
                    key_field: key,
                }
            )
        await self.bitrix.set_deal_rows(deal_id, [dict(r) for r in rows])
        record.bitrix_deal_id = int(deal_id)
        self.db.commit()
        return int(deal_id)


    async def _am_card_impl(self, workflow: CustomerWorkflow, lead: dict[str, Any]) -> int | None:
        lead_id = int(workflow.bitrix_lead_id)
        contact_id = int(lead.get("CONTACT_ID") or 0)
        key = f"LP-{lead_id}-am-1"
        record = self.db.scalar(select(WorkflowCard).where(WorkflowCard.card_key == key))
        if record is not None and record.bitrix_deal_id:
            return int(record.bitrix_deal_id)
        category = str(self.settings.course_cards_am_category or "48")
        existing = await self.bitrix.list_deals_in_category(
            category_id=category, contact_id=contact_id
        )
        if existing:
            if record is None:
                # A returning student: their one AM card stays as it is (the purchase is
                # noted on it separately).
                return None
            # Made just before a crash: take it instead of making another.
            deal_id = int(sorted(existing, key=lambda c: int(c["ID"]))[-1]["ID"])
        else:
            if record is None:
                record = WorkflowCard(
                    workflow_id=workflow.id, lead_id=lead_id, card_key=key, kind=KIND_AM,
                    category_id=category,
                )
                self.db.add(record)
                self.db.commit()
            contact = await self.bitrix.get_contact(contact_id) or {}
            name = " ".join(
                part for part in (
                    str(contact.get(k) or "").strip() for k in ("NAME", "SECOND_NAME", "LAST_NAME")
                ) if part
            ) or str(lead.get("TITLE") or workflow.customer_name or f"Contact {contact_id}")
            # Exactly what bitrix-cleanup puts on a new AM card: nothing from the sale.
            deal_id = await self.bitrix.add_deal(
                {
                    "TITLE": name,
                    "CATEGORY_ID": category,
                    "STAGE_ID": self.settings.course_cards_am_stage or "C48:NEW",
                    "ASSIGNED_BY_ID": self.settings.course_cards_am_owner_id or "163368",
                    "CONTACT_ID": contact_id,
                    "UF_CRM_CONTACT_CLASS": "AM Contact",
                }
            )
        record.bitrix_deal_id = int(deal_id)
        self.db.commit()
        logger.info("AM card for a new student | lead=%s contact=%s deal=%s", lead_id, contact_id, deal_id)
        return int(deal_id)

    async def _am_card(self, workflow: CustomerWorkflow, lead: dict[str, Any]) -> int | None:
        """A new student's one AM card. Never stops the other cards: on a failure the
        bitrix-cleanup backfill still gives the student a card later."""
        try:
            return await self._am_card_impl(workflow, lead)
        except Exception:
            logger.exception("AM card not made | lead=%s", workflow.bitrix_lead_id)
            return None


def cards_for_lead(db: Session, lead_id: int) -> list[WorkflowCard]:
    return list(
        db.scalars(
            select(WorkflowCard).where(WorkflowCard.lead_id == int(lead_id)).order_by(WorkflowCard.id)
        ).all()
    )
