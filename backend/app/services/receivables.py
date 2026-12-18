"""Who still owes money, who is overdue, and who has paid: one row per order.

The numbers come from what is already stored: each order's total and the money recorded
against it, and each installment's amount and due date. An installment counts as paid once
the money recorded covers every installment up to and including it.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models.customer_workflow import CustomerWorkflow
from app.services.cash_collection_service import course_title_from_workflow
from app.services.installment_notices import DUBAI_TZ

CENT = Decimal("0.01")
DUE_SOON_DAYS = 7

STATUSES = ("overdue", "due_soon", "on_track", "unscheduled", "paid")
SORTS = ("days_overdue", "left", "next_due", "customer_name", "total")


def _money(value: Any) -> Decimal:
    return Decimal(str(value or "0")).quantize(CENT)


def _channel(source_type: str | None) -> str:
    return source_type if source_type in ("cash", "pos") else "online"


def _row(workflow: CustomerWorkflow, today: date) -> dict[str, Any]:
    total = _money(workflow.total_amount)
    paid = _money(workflow.amount_paid)
    left = max(total - paid, Decimal("0.00"))
    plan = sorted(workflow.installments or [], key=lambda i: i.installment_number)

    installments: list[dict[str, Any]] = []
    running = Decimal("0.00")
    next_due: dict[str, Any] | None = None
    overdue_through = Decimal("0.00")  # what must be paid by now, in total
    for item in plan:
        running += _money(item.amount)
        amount_left = min(max(running - paid, Decimal("0.00")), _money(item.amount))
        if amount_left <= CENT / 2:
            state = "paid"
        elif item.due_date < today:
            state = "overdue"
            overdue_through = running
        elif (item.due_date - today).days <= DUE_SOON_DAYS:
            state = "due_soon"
        else:
            state = "upcoming"
        entry = {
            "number": item.installment_number,
            "amount": str(_money(item.amount)),
            "due_date": item.due_date.isoformat(),
            "left": str(amount_left),
            "state": state,
        }
        installments.append(entry)
        if next_due is None and state != "paid":
            next_due = entry

    overdue_amount = max(overdue_through - paid, Decimal("0.00"))
    days_overdue = 0
    if next_due is not None and next_due["state"] == "overdue":
        days_overdue = (today - date.fromisoformat(next_due["due_date"])).days

    if left <= CENT / 2:
        status = "paid"
    elif any(i["state"] == "overdue" for i in installments):
        status = "overdue"
    elif next_due is not None and next_due["state"] == "due_soon":
        status = "due_soon"
    elif plan:
        status = "on_track"
    else:
        status = "unscheduled"

    return {
        "workflow_id": workflow.id,
        "bitrix_lead_id": workflow.bitrix_lead_id,
        "customer_name": workflow.customer_name or "",
        "customer_email": workflow.customer_email or "",
        "customer_phone": workflow.customer_phone or "",
        "course_title": course_title_from_workflow(workflow),
        "currency": workflow.currency or "AED",
        "total": str(total),
        "paid": str(paid),
        "left": str(left),
        "status": status,
        "next_due_date": next_due["due_date"] if next_due else None,
        "next_due_amount": next_due["left"] if next_due else None,
        "days_overdue": days_overdue,
        "overdue_amount": str(overdue_amount),
        "installments": installments,
        "payments": [
            {
                "transaction_id": t.transaction_id,
                "amount": str(_money(t.amount)),
                "channel": _channel(t.source_type),
                "paid_at": t.paid_at.isoformat() if t.paid_at else None,
            }
            for t in sorted(workflow.transactions or [], key=lambda t: t.paid_at.isoformat() if t.paid_at else "")
        ],
    }


def build_receivables(
    db: Session,
    *,
    status: str = "all",
    q: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    sort_by: str = "days_overdue",
    sort_dir: str = "desc",
    today: date | None = None,
) -> dict[str, Any]:
    today = today or datetime.now(DUBAI_TZ).date()
    workflows = db.scalars(
        select(CustomerWorkflow)
        .options(
            selectinload(CustomerWorkflow.installments),
            selectinload(CustomerWorkflow.transactions),
        )
        .where(CustomerWorkflow.total_amount > 0)
    ).all()
    rows = [_row(w, today) for w in workflows]

    needle = (q or "").strip().lower()
    if needle:
        rows = [
            r for r in rows
            if needle in " ".join(
                [r["customer_name"], r["customer_email"], r["customer_phone"], r["course_title"],
                 str(r["bitrix_lead_id"]), *(p["transaction_id"] for p in r["payments"])]
            ).lower()
        ]
    # The date range is about the next due date, so a fully paid order drops out of it.
    if date_from or date_to:
        def in_range(r: dict[str, Any]) -> bool:
            due = r["next_due_date"]
            if due is None:
                return False
            day = date.fromisoformat(due)
            return (date_from is None or day >= date_from) and (date_to is None or day <= date_to)

        rows = [r for r in rows if in_range(r)]

    counts = {s: sum(1 for r in rows if r["status"] == s) for s in STATUSES}
    counts["all"] = len(rows)
    open_rows = [r for r in rows if r["status"] != "paid"]
    summary = {
        "currency": rows[0]["currency"] if rows else "AED",
        "total_left": str(sum((Decimal(r["left"]) for r in open_rows), Decimal("0.00"))),
        "overdue_amount": str(sum((Decimal(r["overdue_amount"]) for r in rows), Decimal("0.00"))),
        "overdue_count": counts["overdue"],
        "due_soon_count": counts["due_soon"],
        "due_soon_amount": str(sum(
            (Decimal(r["next_due_amount"] or "0") for r in rows if r["status"] == "due_soon"),
            Decimal("0.00"),
        )),
        "paid_count": counts["paid"],
        "open_count": len(open_rows),
    }

    if status in STATUSES:
        rows = [r for r in rows if r["status"] == status]

    reverse = sort_dir != "asc"
    if sort_by == "left":
        rows.sort(key=lambda r: Decimal(r["left"]), reverse=reverse)
    elif sort_by == "total":
        rows.sort(key=lambda r: Decimal(r["total"]), reverse=reverse)
    elif sort_by == "customer_name":
        rows.sort(key=lambda r: r["customer_name"].lower(), reverse=reverse)
    elif sort_by == "next_due":
        # People with no next due date always go last.
        dated = sorted((r for r in rows if r["next_due_date"]), key=lambda r: r["next_due_date"],
                       reverse=reverse)
        rows = dated + [r for r in rows if not r["next_due_date"]]
    else:  # days_overdue: the most overdue first, then the biggest balance
        rows.sort(key=lambda r: (r["days_overdue"], Decimal(r["left"])), reverse=reverse)

    return {"summary": summary, "counts": counts, "items": rows, "as_of": today.isoformat()}
