"""What one deal card's order is made of: each course with its share of the money, what has
been collected and what is left. Read only: the "Courses & Payments" tab on a deal."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models.customer_workflow import CustomerWorkflow
from app.models.workflow_card import WorkflowCard
from app.services import bought_courses, split_amounts


async def workflow_of_deal(
    db: Session, settings: Settings, bitrix: Any, deal_id: int
) -> CustomerWorkflow | None:
    """The order a Sales, Finance or other copy of a card belongs to."""
    card = db.scalars(select(WorkflowCard).where(WorkflowCard.bitrix_deal_id == int(deal_id))).first()
    if card is not None:
        return db.get(CustomerWorkflow, card.workflow_id)
    workflow = db.scalars(select(CustomerWorkflow).where(or_(
        CustomerWorkflow.finance_deal_id == int(deal_id),
        CustomerWorkflow.sales_deal_id == int(deal_id),
    ))).first()
    if workflow is not None:
        return workflow
    # A copy the app has not recorded: follow it back to its Sales card and that card's lead.
    deal = await bitrix.get_deal(int(deal_id))
    lead_id = _whole(deal.get("LEAD_ID"))
    original = (settings.bitrix_field_original_deal_id or "").strip()
    sales_id = _whole(deal.get(original)) if original else 0
    if not lead_id and sales_id and sales_id != int(deal_id):
        lead_id = _whole((await bitrix.get_deal(sales_id)).get("LEAD_ID"))
    if not lead_id:
        return None
    lead_id = split_amounts.parent_of(db, lead_id) or lead_id
    return db.scalar(select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == lead_id))


def _whole(value: Any) -> int:
    try:
        return int(str(value or "").strip() or 0)
    except ValueError:
        return 0


def _row_name(row: dict[str, Any]) -> str:
    return str(row.get("productName") or row.get("PRODUCT_NAME") or "Course").strip()


def _row_amount(row: dict[str, Any]) -> Decimal:
    price = row.get("price", row.get("PRICE"))
    quantity = row.get("quantity", row.get("QUANTITY"))
    return Decimal(str(price or 0)) * Decimal(str(quantity or 1))


async def _courses(
    db: Session, settings: Settings, bitrix: Any, lead_id: int
) -> list[tuple[str, Decimal, int | None]]:
    """(course, price, lead holding it) for everything the order sells."""
    splits = split_amounts.splits_of(db, lead_id)
    if splits:
        out: list[tuple[str, Decimal, int | None]] = []
        first = await split_amounts.parent_amount(db, bitrix, lead_id)
        if first > 0 and not bought_courses.parent_not_bought(db, lead_id):
            rows = await bought_courses.order_rows(db, settings, bitrix, lead_id)
            name = " + ".join(_row_name(r) for r in rows) or "First course"
            out.append((name, first, lead_id))
        return out + [(s.course_name, Decimal(s.amount), s.child_lead_id) for s in splits]
    rows = bought_courses.all_rows(db, lead_id) if bought_courses.active(settings) else []
    if not rows:
        rows = await bitrix.list_product_rows(owner_type="L", owner_id=lead_id)
    return [(_row_name(r), _row_amount(r), lead_id) for r in rows]


def _method(txn: Any) -> str:
    kind = str(txn.source_type or "").strip()
    if kind.lower() == "cash":
        return "Cash"
    return str(txn.source_sub_type or kind or "Online").strip().title()


async def order_summary(
    db: Session, settings: Settings, bitrix: Any, deal_id: int
) -> dict[str, Any]:
    workflow = await workflow_of_deal(db, settings, bitrix, deal_id)
    if workflow is None:
        return {"found": False}
    lead_id = int(workflow.bitrix_lead_id)
    courses = await _courses(db, settings, bitrix, lead_id)
    total = Decimal(workflow.total_amount or 0) or sum((c[1] for c in courses), Decimal("0"))
    paid = Decimal(workflow.amount_paid or 0)
    # The same sharing the app writes on each course's card.
    shares = split_amounts.allocate(
        [c[1] for c in courses], total, split_amounts.order_plan(workflow), paid
    ) if courses else []
    plan = dict(split_amounts.order_plan(workflow))
    return {
        "found": True,
        "lead_id": lead_id,
        "customer": workflow.customer_name or "",
        "currency": workflow.currency or "AED",
        "total": str(split_amounts._money(total)),
        "collected": str(split_amounts._money(paid)),
        "remaining": str(split_amounts._money(max(total - paid, Decimal("0")))),
        "courses": [
            {"name": name, "lead_id": holder, "amount": str(share.total),
             "collected": str(share.paid), "remaining": str(share.remaining)}
            for (name, _, holder), share in zip(courses, shares)
        ],
        "payments": [
            {"date": t.paid_at.date().isoformat() if t.paid_at else "", "method": _method(t),
             "amount": str(split_amounts._money(t.amount))}
            for t in sorted(workflow.transactions, key=lambda t: t.id)
            if t.success and not t.is_voided and not t.is_refunded
        ],
        "installments": [
            {"number": r.installment_number, "due": r.due_date.isoformat() if r.due_date else "",
             "amount": str(plan.get(r.installment_number, r.amount))}
            for r in sorted(workflow.installments or [], key=lambda r: r.installment_number)
        ],
    }
