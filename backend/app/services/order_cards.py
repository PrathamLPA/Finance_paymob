"""Complete the one set of money cards of a split order.

After the cross-sell split, every lead of the order is converted by the Bitrix robots: each
gets its own Sales and B2C Ops card. The Finance, Balance Due, Current Revenue and General
copy robots skip the cross-sell Sales cards (condition: name does not contain
"Cross-sell -"), so only the parent's Sales card makes them: one per order.

Those cards are copies of the parent's Sales card, which holds only the first course. This
service makes them stand for the whole order:

  * every course of the order as product rows, and the order total as the amount,
  * the order's instalments and payment summary (total, paid, remaining, status),
  * the parent lead's Payment Proof and Invoice where a card has none, moving a Finance card
    on from "Invoice" when the proof was what it lacked,
  * fields that reached the Sales card after the robots copied it (Lead ID, ...),
  * a note on the Finance card listing every course with its lead and Sales card,

gives each course's lead and Sales card its own share (``split_amounts``),

and records all of the order's cards against the payment, so later instalments update the
money cards with the whole order and each Sales card with its own course's share.

When the Admissions form holds the order, the cards show the courses BOUGHT (the robots copy
the enquiry Products, so the app rewrites them). If none of the enquired course was bought,
the money cards hang off the first new lead's Sales card (``bought_courses.main_lead``).

The robots create the cards a few seconds after the conversion, so this runs in the
background and tries again until they are there. When the lead reaches Deal Won later than
that, the recovery pass (`complete_pending`) finishes the cards once they exist.
"""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.integrations.base import PaymentSummary
from app.integrations.factory import get_bitrix_client
from app.models.customer_workflow import CustomerWorkflow
from app.models.lead_split import LeadSplit
from app.models.workflow_card import WorkflowCard
from app.services import bought_courses, split_amounts

logger = logging.getLogger(__name__)

RETRY_SECONDS = 30
ATTEMPTS = 12  # about six minutes
_order_locks: dict[tuple[int, int], asyncio.Lock] = {}


class NotReady(Exception):
    """The robots have not made every card yet."""


def _blank(value: Any) -> bool:
    return value in (None, "", [], {}, False, "0", "0|AED")


def _rows_total(rows: list[dict[str, Any]]) -> Decimal:
    total = Decimal("0")
    for row in rows:
        try:
            total += Decimal(str(row.get("price") or 0)) * Decimal(str(row.get("quantity") or 1))
        except Exception:
            continue
    return total


async def show_bought_on_card(
    db: Session, settings: Settings, bitrix: Any, lead_id: int, deal_id: int
) -> bool:
    """Put what this lead sold on a card of its own, which Bitrix filled with the enquiry.
    False when the lead's Products are the order (nothing to change)."""
    if not (
        lead_id
        and bought_courses.holds_order(db, settings, lead_id)
        and bought_courses.entries(db, lead_id)
    ):
        return False
    rows = await bought_courses.order_rows(db, settings, bitrix, lead_id)
    if not rows:
        return False
    try:
        await bitrix.set_deal_rows(deal_id, rows)
        await bitrix.update_deal_fields(
            deal_id,
            {"OPPORTUNITY": str(_rows_total(rows).quantize(Decimal("0.01"))),
             "IS_MANUAL_OPPORTUNITY": "Y"},
        )
    except Exception:
        logger.exception("Bought courses not written on the card | lead=%s deal=%s", lead_id, deal_id)
        return False
    return True


class OrderCards:
    def __init__(self, db: Session, settings: Settings | None = None, bitrix: Any = None):
        self.db = db
        self.settings = settings or get_settings()
        self.bitrix = bitrix or get_bitrix_client(self.settings)

    def _money_kinds(self) -> list[tuple[str, str]]:
        s = self.settings
        return [
            ("finance", str(s.course_cards_finance_category or "44")),
            ("balance_due", str(s.course_cards_balance_due_category or "22")),
            ("current_revenue", str(s.course_cards_current_revenue_category or "20")),
            ("general", "0"),
        ]

    def _register(self, workflow: CustomerWorkflow, kind: str, n: int, deal_id: int,
                  category: str, amount: Decimal, course: str | None = None) -> bool:
        """Record one of the order's cards. False when it was recorded already."""
        key = f"LP-{workflow.bitrix_lead_id}-reg-{kind}-{n}"
        row = self.db.scalar(select(WorkflowCard).where(WorkflowCard.card_key == key))
        if row is not None:
            row.bitrix_deal_id, row.amount = int(deal_id), amount
            return False
        self.db.add(WorkflowCard(
            workflow_id=workflow.id, lead_id=int(workflow.bitrix_lead_id), card_key=key,
            kind=kind, course_name=course, category_id=category,
            bitrix_deal_id=int(deal_id), amount=amount,
        ))
        return True

    async def _order_details(self, lead_id: int, splits: list[LeadSplit], currency: str) -> dict[str, Any]:
        """The admission details of every course of the order, as deal fields: costs added
        up, text listing each course, choices and dates from the first course."""
        from app.services import admission_fields as af
        from app.services.admission_service import AdmissionService

        admissions = AdmissionService(self.db, self.settings, self.bitrix)
        if not admissions.enabled:
            return {}
        try:
            records = admissions.records(lead_id)
            moved = {s.course_key for s in splits}
            # The parent's own course first, then the moved ones; courses dropped from the
            # order before payment are left out.
            kept = [r for r in records.values() if not r.removed or r.product_key in moved]
            ordered = sorted(kept, key=lambda r: (r.product_key in moved, r.id))
            courses = [(r.product_name or "Course", dict(r.values or {})) for r in ordered if r.values]
            if not courses:
                return {}
            merged = af.merge_for_lead(courses)
            for spec in af.FIELDS:
                if spec.kind != "money":
                    continue
                amounts = [
                    Decimal(str(values.get(spec.key)))
                    for _, values in courses
                    if str(values.get(spec.key) or "").strip()
                ]
                if amounts:
                    merged[spec.key] = str(sum(amounts, Decimal("0")))
            enum_ids = await self.bitrix.get_entity_enum_ids("deal")
            return af.to_bitrix_fields(merged, entity="deal", enum_ids=enum_ids, currency=currency)
        except Exception:
            logger.exception("Order cards: admission details not gathered | lead=%s", lead_id)
            return {}

    def unfinished_parents(self, *, days: int = 60) -> list[int]:
        """Split orders whose money cards (or a course's Sales card) are not recorded yet."""
        from datetime import datetime, timedelta, timezone

        since = datetime.now(timezone.utc) - timedelta(days=days)
        wanted: dict[int, int] = {}
        for split in self.db.scalars(select(LeadSplit).where(LeadSplit.created_at >= since)).all():
            wanted[int(split.parent_lead_id)] = wanted.get(int(split.parent_lead_id), 0) + 1
        out: list[int] = []
        for parent, courses in wanted.items():
            if bought_courses.parent_not_bought(self.db, parent):
                courses -= 1  # the first new lead's Sales card is the order's main one
            kinds = [
                row.kind for row in
                self.db.scalars(select(WorkflowCard).where(WorkflowCard.lead_id == parent)).all()
            ]
            if "finance" not in kinds or kinds.count("sales") < courses:
                out.append(parent)
        return out

    async def catch_up(self, lead_id: int) -> bool:
        """Complete an order's cards if the robots have made them by now. True when done.

        The robots only make them once the lead is moved to Deal Won, which can be days
        after the payment, so this is tried again on every recovery pass.
        """
        workflow = self.db.scalar(
            select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == int(lead_id))
        )
        if workflow is None:
            return False
        splits = self.db.scalars(select(LeadSplit).where(LeadSplit.parent_lead_id == int(lead_id))).all()
        sales_cat = str(self.settings.bitrix_sales_pipeline_id or "16")
        original = (self.settings.bitrix_field_original_deal_id or "").strip()
        main = bought_courses.main_lead(self.db, lead_id)
        parent_sales = await self.bitrix.find_deals({"CATEGORY_ID": sales_cat, "LEAD_ID": main})
        if not parent_sales or not original:
            return False
        finance_category = self._money_kinds()[0][1]
        if not await self.bitrix.find_deals(
            {"CATEGORY_ID": finance_category, original: int(parent_sales[0]["ID"])}
        ):
            return False
        recorded = self.db.scalar(
            select(WorkflowCard).where(WorkflowCard.card_key == f"LP-{int(lead_id)}-reg-finance-1")
        )
        if recorded is not None:
            # The money cards are done; only come back once every course has its Sales card.
            for split in splits:
                if split.child_lead_id == main:
                    continue
                if not split.child_lead_id or not await self.bitrix.find_deals(
                    {"CATEGORY_ID": sales_cat, "LEAD_ID": int(split.child_lead_id)}
                ):
                    return False
        await self.complete(workflow, final=True)
        return True

    async def complete(self, workflow: CustomerWorkflow, *, final: bool = False) -> dict[str, Any]:
        # The webhook, the first attempts and the recovery pass can arrive together: one
        # at a time per order, or files and notes would be written twice.
        key = (id(asyncio.get_running_loop()), int(workflow.bitrix_lead_id))
        async with _order_locks.setdefault(key, asyncio.Lock()):
            self.db.refresh(workflow)
            return await self._complete(workflow, final=final)

    async def _complete(self, workflow: CustomerWorkflow, *, final: bool) -> dict[str, Any]:
        lead_id = int(workflow.bitrix_lead_id)
        splits = self.db.scalars(
            select(LeadSplit).where(LeadSplit.parent_lead_id == lead_id).order_by(LeadSplit.id)
        ).all()
        if not splits:
            return {"status": "not_split"}
        sales_cat = str(self.settings.bitrix_sales_pipeline_id or "16")
        original = (self.settings.bitrix_field_original_deal_id or "").strip()

        main = bought_courses.main_lead(self.db, lead_id)
        not_bought = bought_courses.parent_not_bought(self.db, lead_id)
        main_split = next((s for s in splits if not_bought and s.child_lead_id == main), None)
        others = [s for s in splits if s is not main_split]
        parent_sales = await self.bitrix.find_deals({"CATEGORY_ID": sales_cat, "LEAD_ID": main})
        if not parent_sales:
            raise NotReady("the parent's Sales card is not there yet")
        sales = parent_sales[0]
        sales_id = int(sales["ID"])

        cards: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        for kind, category in self._money_kinds():
            found = await self.bitrix.find_deals({"CATEGORY_ID": category, original: sales_id}) if original else []
            if found:
                cards[kind] = found[0]
            else:
                missing.append(kind)
        child_sales: list[tuple[LeadSplit, dict[str, Any]]] = []
        for split in others:
            found = await self.bitrix.find_deals(
                {"CATEGORY_ID": sales_cat, "LEAD_ID": int(split.child_lead_id or 0)}
            ) if split.child_lead_id else []
            if found:
                child_sales.append((split, found[0]))
            else:
                missing.append(f"Sales card of {split.course_name}")
        if missing and not final:
            raise NotReady("still waiting for: " + ", ".join(missing))
        if "finance" not in cards:
            raise NotReady("the order has no Finance card")

        parent_rows = await bought_courses.order_rows(self.db, self.settings, self.bitrix, lead_id)
        parent_amount = await split_amounts.parent_amount(self.db, self.bitrix, lead_id)
        # Also restores the order total if the parent's share once overwrote it.
        await split_amounts.course_shares(self.db, self.bitrix, workflow)
        all_rows = [dict(r) for r in parent_rows] + [dict(r) for s in splits for r in (s.rows or [])]
        order_total = Decimal(str(workflow.total_amount or 0)) or _rows_total(all_rows)
        summary = PaymentSummary(
            total_amount=Decimal(str(workflow.total_amount or order_total)),
            amount_paid=Decimal(str(workflow.amount_paid or 0)),
            remaining_balance=workflow.remaining_balance,
            currency=workflow.currency or "AED",
            latest_transaction_id=None,
            payment_percentage=workflow.payment_percentage(),
            payment_status=workflow.payment_status,
        )
        key_field = (self.settings.bitrix_field_deal_card_key or "").strip()

        details = await self._order_details(lead_id, splits, summary.currency)
        instalments = split_amounts.deal_installment_fields(
            self.settings, split_amounts.order_plan(workflow), summary.currency
        ) if workflow.installments else {}
        first_time = self.db.scalar(
            select(WorkflowCard).where(WorkflowCard.card_key == f"LP-{lead_id}-reg-finance-1")
        ) is None
        await self.bitrix.copy_missing_lead_files_to_deal(lead_id, sales_id)
        # Before the money cards: each Sales card shows what its own lead sold.
        for card_lead, deal in [(main, sales)] + [(int(s.child_lead_id), d) for s, d in child_sales]:
            await show_bought_on_card(
                self.db, self.settings, self.bitrix, card_lead, int(deal["ID"])
            )

        refused = ""
        for kind, card in cards.items():
            deal_id = int(card["ID"])
            # Fields the Sales card got after the robots copied it.
            late = {
                code: value for code, value in sales.items()
                if code.startswith("UF_") and code != key_field and not _blank(value)
                and _blank(card.get(code)) and not isinstance(value, dict)
            }
            await self.bitrix.update_deal_fields(
                deal_id,
                {**late, **details, **instalments,
                 "OPPORTUNITY": str(order_total.quantize(Decimal("0.01")))},
            )
            try:
                await self.bitrix.set_deal_rows(deal_id, all_rows)
            except Exception as exc:
                if "not enough stock" not in str(exc).lower():
                    raise
                # Bitrix will not list a course that tracks stock and has none. The card
                # keeps the Products it has; the rest of it is still filled.
                refused = str(exc).split("): ", 1)[-1]
                logger.warning(
                    "Courses not written on the card | lead=%s deal=%s | %s",
                    lead_id, deal_id, refused,
                )
            # A revenue card records one payment only: written once, never updated.
            if kind != "current_revenue" or first_time:
                await self.bitrix.update_deal_payment_summary(deal_id, summary)
            added = await self.bitrix.copy_missing_lead_files_to_deal(lead_id, deal_id)
            if kind == "finance" and "Payment Proof" in added:
                await advance_finance_card(self.bitrix, self.settings, deal_id, workflow)

        self._register(
            workflow, "finance", 1, int(cards["finance"]["ID"]), self._money_kinds()[0][1], order_total
        )
        for kind, category in self._money_kinds()[1:]:
            if kind in cards:
                self._register(workflow, kind, 1, int(cards[kind]["ID"]), category, order_total)
        parent_course = str(sales.get("TITLE") or "first course")
        if main_split is not None:
            parent_course, parent_amount = main_split.course_name, Decimal(main_split.amount)
        self._register(workflow, "sales_main", 1, sales_id, sales_cat, parent_amount, parent_course)
        for n, (split, deal) in enumerate(child_sales, start=1):
            self._register(workflow, "sales", n, int(deal["ID"]), sales_cat,
                           Decimal(split.amount), split.course_name)
        workflow.sales_deal_id = sales_id
        workflow.finance_deal_id = int(cards["finance"]["ID"])
        self.db.commit()
        self.db.refresh(workflow)
        await split_amounts.write_course_shares(self.db, self.settings, self.bitrix, workflow)

        if first_time:
            lines = [f"Order of {len(others) + 1} courses (one Finance card for the whole order):",
                     f"- {parent_course}: lead {main}, Sales card {sales_id}"]
            for split, deal in child_sales:
                lines.append(f"- {split.course_name}: lead {split.child_lead_id}, Sales card {deal['ID']}")
            if not_bought:
                lines.append(f"Enquiry lead {lead_id}: its course was not bought.")
            lines.append(
                f"Total {summary.total_amount:,.2f} {summary.currency}, paid {summary.amount_paid:,.2f}, "
                f"remaining {summary.remaining_balance:,.2f}"
            )
            if refused:
                lines.append(
                    f"Products on the money cards were not updated: {refused}. "
                    "Turn off stock tracking for that course in the catalog."
                )
            await self.bitrix.add_timeline_comment(
                entity_type="deal", entity_id=int(cards["finance"]["ID"]), comment="\n".join(lines)
            )
        logger.info("Order cards completed | lead=%s cards=%s", lead_id,
                    {k: v["ID"] for k, v in cards.items()})
        return {"status": "completed", "cards": {k: int(v["ID"]) for k, v in cards.items()},
                "sales": [sales_id] + [int(d["ID"]) for _, d in child_sales], "missing": missing}


async def advance_finance_card(
    bitrix: Any, settings: Settings, deal_id: int, workflow: CustomerWorkflow
) -> str | None:
    """Move a Finance card still waiting in "Invoice" where its stage rules would have put it
    had Payment Proof been there when it arrived. Returns the stage it was moved to."""
    waiting = (settings.bitrix_finance_invoice_stage_id or "").strip()
    if not waiting or workflow.amount_paid <= 0:
        return None
    deal = await bitrix.get_deal(deal_id)
    if str(deal.get("STAGE_ID") or "") != waiting:
        return None
    stage = (
        settings.bitrix_finance_fully_paid_stage_id
        if workflow.remaining_balance <= 0
        else settings.bitrix_finance_partial_paid_stage_id
    ).strip()
    if not stage:
        return None
    await bitrix.set_deal_stage(deal_id, stage)
    logger.info("Finance card moved on from Invoice | deal=%s stage=%s", deal_id, stage)
    return stage


async def _fill_order(
    db: Session, settings: Settings, bitrix: Any, workflow: CustomerWorkflow, sales_id: int
) -> dict[str, Any]:
    """Fill the money cards of a paid order. A split order gets the whole order; any order
    gets the Payment Proof and Invoice its cards are missing."""
    if split_amounts.is_split_order(db, workflow):
        return await OrderCards(db, settings, bitrix).complete(workflow, final=True)
    lead_id = int(workflow.bitrix_lead_id)
    original = (settings.bitrix_field_original_deal_id or "").strip()
    service = OrderCards(db, settings, bitrix)
    done: dict[str, list[str]] = {}
    moved = None
    bought = bought_courses.holds_order(db, settings, lead_id) and bool(
        bought_courses.entries(db, lead_id)
    )
    for kind, category in service._money_kinds():
        for card in await bitrix.find_deals({"CATEGORY_ID": category, original: sales_id}):
            deal_id = int(card["ID"])
            if bought:
                await show_bought_on_card(db, settings, bitrix, lead_id, deal_id)
            done[kind] = added = await bitrix.copy_missing_lead_files_to_deal(lead_id, deal_id)
            if kind == "finance" and "Payment Proof" in added:
                moved = await advance_finance_card(bitrix, settings, deal_id, workflow)
    if "finance" not in done:
        raise NotReady("the order has no Finance card")
    return {"status": "completed", "lead_id": lead_id, "added": done, "moved_to": moved}


def _paid_workflow(db: Session, lead_id: int) -> CustomerWorkflow | None:
    workflow = db.scalar(select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == int(lead_id)))
    return workflow if workflow is not None and workflow.amount_paid > 0 else None


async def sales_card_arrived(db: Session, deal_id: int) -> dict[str, Any]:
    """A Sales card was made (the Sales pipeline's outbound webhook, which runs after the
    copy robots). The card gets the lead's Payment Proof and Invoice; then the order's money
    cards are filled."""
    settings = get_settings()
    bitrix = get_bitrix_client(settings)
    deal = await bitrix.get_deal(deal_id)
    if str(deal.get("CATEGORY_ID") or "") != str(settings.bitrix_sales_pipeline_id or "16"):
        return {"status": "ignored", "reason": "not_a_sales_card"}
    lead_id = int(deal.get("LEAD_ID") or 0)
    parent = split_amounts.parent_of(db, lead_id)
    workflow = _paid_workflow(db, parent or lead_id) if lead_id else None
    if workflow is None:
        return {"status": "ignored", "reason": "no_paid_order", "lead_id": lead_id}
    added = await bitrix.copy_missing_lead_files_to_deal(lead_id, deal_id)
    await show_bought_on_card(db, settings, bitrix, lead_id, deal_id)
    if parent and lead_id != bought_courses.main_lead(db, parent):
        await split_amounts.write_course_shares(db, settings, bitrix, workflow)
        return {"status": "completed", "lead_id": lead_id, "added": added, "parent": parent}
    try:
        result = await _fill_order(db, settings, bitrix, workflow, deal_id)
    except NotReady as exc:
        return {"status": "waiting", "reason": str(exc), "lead_id": lead_id}
    return {**result, "sales_added": added}


async def finance_card_arrived(db: Session, deal_id: int) -> dict[str, Any]:
    """The same from the Finance card's side (optional robot on the Finance pipeline)."""
    settings = get_settings()
    bitrix = get_bitrix_client(settings)
    deal = await bitrix.get_deal(deal_id)
    if str(deal.get("CATEGORY_ID") or "") != str(settings.course_cards_finance_category or "44"):
        return {"status": "ignored", "reason": "not_a_finance_card"}
    original = (settings.bitrix_field_original_deal_id or "").strip()
    try:
        sales_id = int(str(deal.get(original) or "").strip())
        lead_id = int((await bitrix.get_deal(sales_id)).get("LEAD_ID") or 0)
    except (TypeError, ValueError):
        return {"status": "ignored", "reason": "no_sales_card"}
    parent = split_amounts.parent_of(db, lead_id)
    if parent and lead_id != bought_courses.main_lead(db, parent):
        parent = None  # only the order's main Sales card has money cards
    workflow = _paid_workflow(db, parent or lead_id)
    if workflow is None:
        return {"status": "ignored", "reason": "no_paid_order", "lead_id": lead_id}
    await bitrix.copy_missing_lead_files_to_deal(lead_id, sales_id)
    try:
        return await _fill_order(db, settings, bitrix, workflow, sales_id)
    except NotReady as exc:
        return {"status": "waiting", "reason": str(exc), "lead_id": lead_id}


def schedule_sales_card_fill(deal_id: int) -> None:
    """Run `sales_card_arrived` in the background, again while the copies are not there yet."""
    from app.services.background_jobs import open_session, spawn

    async def runner() -> list[str]:
        for attempt in range(ATTEMPTS):
            await asyncio.sleep(RETRY_SECONDS if attempt else 15)
            db = open_session()
            try:
                result = await sales_card_arrived(db, int(deal_id))
                logger.info("Sales card filled | deal=%s result=%s", deal_id, result)
                if result.get("status") != "waiting":
                    return []
            except Exception as exc:  # noqa: BLE001
                logger.exception("Filling Sales card failed | deal=%s", deal_id)
                return [f"{type(exc).__name__}: {exc}"[:300]]
            finally:
                db.close()
        return ["The Finance card was not there after six minutes"]

    try:
        spawn(f"sales-card:{deal_id}", "Fill the order's cards", runner)
    except RuntimeError:
        logger.warning("Sales card fill not scheduled (no running loop) | deal=%s", deal_id)


def schedule_completion(lead_id: int) -> None:
    """Finish the order's money cards in the background, waiting for the robots."""
    from app.services.background_jobs import open_session, spawn

    async def runner() -> list[str]:
        for attempt in range(ATTEMPTS):
            await asyncio.sleep(RETRY_SECONDS if attempt else 10)
            db = open_session()
            try:
                workflow = db.scalar(
                    select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == int(lead_id))
                )
                if workflow is None:
                    return ["No payment record for this lead"]
                result = await OrderCards(db).complete(workflow, final=attempt == ATTEMPTS - 1)
                logger.info("Order cards | lead=%s %s", lead_id, result.get("status"))
                return []
            except NotReady as exc:
                logger.info("Order cards not ready (%s) | lead=%s attempt=%s", exc, lead_id, attempt + 1)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Order cards failed | lead=%s", lead_id)
                return [f"{type(exc).__name__}: {exc}"[:300]]
            finally:
                db.close()
        return ["The order's cards were not all there after six minutes"]

    try:
        spawn(f"order:{lead_id}", "Complete the order's Finance card", runner)
    except RuntimeError:
        logger.warning("Order cards not scheduled (no running loop) | lead=%s", lead_id)


async def complete_pending() -> int:
    """One pass over split orders still waiting for their cards. Returns how many were done."""
    from app.services.background_jobs import open_session

    db = open_session()
    try:
        parents = OrderCards(db).unfinished_parents()
    finally:
        db.close()
    done = 0
    for lead_id in parents:
        db = open_session()
        try:
            if await OrderCards(db).catch_up(lead_id):
                done += 1
        except Exception:
            logger.exception("Order cards catch-up failed | lead=%s", lead_id)
        finally:
            db.close()
    return done
