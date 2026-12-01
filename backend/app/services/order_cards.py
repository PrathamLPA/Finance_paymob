"""Complete the one set of money cards of a split order.

After the cross-sell split, every lead of the order is converted by the Bitrix robots: each
gets its own Sales and B2C Ops card. The Finance, Balance Due, Current Revenue and General
copy robots skip the cross-sell Sales cards (condition: name does not contain
"Cross-sell -"), so only the parent's Sales card makes them: one per order.

Those cards are copies of the parent's Sales card, which holds only the first course. This
service makes them stand for the whole order:

  * every course of the order as product rows, and the order total as the amount,
  * the payment summary (total, paid, remaining, status) on Finance, Balance Due, General,
  * fields that reached the Sales card after the robots copied it (Lead ID, ...),
  * a note on the Finance card listing every course with its lead and Sales card,

and records all of the order's cards against the payment, so later instalments update the
money cards with the whole order and each Sales card with its own course's share.

The robots create the cards a few seconds after the conversion, so this runs in the
background and tries again until they are there.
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

logger = logging.getLogger(__name__)

RETRY_SECONDS = 30
ATTEMPTS = 12  # about six minutes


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

    async def complete(self, workflow: CustomerWorkflow, *, final: bool = False) -> dict[str, Any]:
        lead_id = int(workflow.bitrix_lead_id)
        splits = self.db.scalars(
            select(LeadSplit).where(LeadSplit.parent_lead_id == lead_id).order_by(LeadSplit.id)
        ).all()
        if not splits:
            return {"status": "not_split"}
        sales_cat = str(self.settings.bitrix_sales_pipeline_id or "16")
        original = (self.settings.bitrix_field_original_deal_id or "").strip()

        parent_sales = await self.bitrix.find_deals({"CATEGORY_ID": sales_cat, "LEAD_ID": lead_id})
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
        for split in splits:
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

        parent_rows = await self.bitrix.list_product_rows(owner_type="L", owner_id=lead_id)
        parent_amount = _rows_total(parent_rows)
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

        for kind, card in cards.items():
            deal_id = int(card["ID"])
            # Fields the Sales card got after the robots copied it.
            late = {
                code: value for code, value in sales.items()
                if code.startswith("UF_") and code != key_field and not _blank(value)
                and _blank(card.get(code)) and not isinstance(value, dict)
            }
            await self.bitrix.update_deal_fields(
                deal_id, {**late, "OPPORTUNITY": str(order_total.quantize(Decimal("0.01")))}
            )
            await self.bitrix.set_deal_rows(deal_id, all_rows)
            if kind != "current_revenue":  # a revenue card records one payment only
                await self.bitrix.update_deal_payment_summary(deal_id, summary)

        first_time = self._register(
            workflow, "finance", 1, int(cards["finance"]["ID"]), self._money_kinds()[0][1], order_total
        )
        for kind, category in self._money_kinds()[1:]:
            if kind in cards:
                self._register(workflow, kind, 1, int(cards[kind]["ID"]), category, order_total)
        parent_course = str(sales.get("TITLE") or "first course")
        self._register(workflow, "sales_main", 1, sales_id, sales_cat, parent_amount, parent_course)
        for n, (split, deal) in enumerate(child_sales, start=1):
            self._register(workflow, "sales", n, int(deal["ID"]), sales_cat,
                           Decimal(split.amount), split.course_name)
        workflow.sales_deal_id = sales_id
        workflow.finance_deal_id = int(cards["finance"]["ID"])
        self.db.commit()

        if first_time:
            lines = [f"Order of {len(splits) + 1} courses (one Finance card for the whole order):",
                     f"- {parent_course}: lead {lead_id}, Sales card {sales_id}"]
            for split, deal in child_sales:
                lines.append(f"- {split.course_name}: lead {split.child_lead_id}, Sales card {deal['ID']}")
            lines.append(
                f"Total {summary.total_amount:,.2f} {summary.currency}, paid {summary.amount_paid:,.2f}, "
                f"remaining {summary.remaining_balance:,.2f}"
            )
            await self.bitrix.add_timeline_comment(
                entity_type="deal", entity_id=int(cards["finance"]["ID"]), comment="\n".join(lines)
            )
        logger.info("Order cards completed | lead=%s cards=%s", lead_id,
                    {k: v["ID"] for k, v in cards.items()})
        return {"status": "completed", "cards": {k: int(v["ID"]) for k, v in cards.items()},
                "sales": [sales_id] + [int(d["ID"]) for _, d in child_sales], "missing": missing}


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
