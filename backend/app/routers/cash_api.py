"""Cash Desk collection, deposit, employee, and ledger APIs."""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.db.session import get_db
from app.deps.staff import get_current_staff, require_manager, scope_to_data_mode
from app.models.staff_user import ROLE_EMPLOYEE, ROLE_MANAGER, StaffUser
from app.services.cash_collection_service import CashCollectionService
from app.services.workflow_orchestrator import WorkflowOrchestrator

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/staff", tags=["cash-desk"], dependencies=[Depends(scope_to_data_mode)]
)


def _parse_optional_date(value: str | None, field_name: str) -> date | None:
    if value is None or not str(value).strip():
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid {field_name}. Use YYYY-MM-DD."
        ) from exc


class EmployeeCreateBody(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    name: str = Field(min_length=1, max_length=255)
    password: str | None = Field(default=None, min_length=6)


class EmployeePatchBody(BaseModel):
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=6)
    name: str | None = Field(default=None, min_length=1, max_length=255)


class CollectBody(BaseModel):
    amount: Decimal | None = None


class DepositBody(BaseModel):
    amount: Decimal
    note: str | None = None
    employee_id: int | None = None


class BankTransferReviewBody(BaseModel):
    note: str | None = None
    amount: Decimal | None = None


@router.get("/cash/queue")
def cash_queue(
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(get_current_staff),
) -> dict[str, Any]:
    service = CashCollectionService(db)
    rows = service.list_queue(staff=staff)
    return {"items": [service.collection_to_dict(r) for r in rows]}


@router.get("/cash/collected")
def cash_collected_list(
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(get_current_staff),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    service = CashCollectionService(db)
    rows = service.list_collected(staff=staff, limit=limit)
    return {"items": [service.collection_to_dict(r) for r in rows]}


@router.post("/cash/{collection_id}/claim")
def cash_claim(
    collection_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(get_current_staff),
) -> dict[str, Any]:
    service = CashCollectionService(db)
    try:
        row = service.claim(collection_id, staff)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return service.collection_to_dict(row)


class PosVerifyBody(BaseModel):
    transaction_id: str = ""
    amount: str | None = None


@router.post("/cash/{collection_id}/verify-pos")
async def cash_verify_pos(
    collection_id: int,
    body: PosVerifyBody,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(get_current_staff),
) -> dict[str, Any]:
    """Look the POS slip's transaction number up in Paymob before the payment is confirmed."""
    from app.integrations.factory import get_paymob_client
    from app.models.cash_collection import CashCollection
    from app.services import pos_verification

    row = db.get(CashCollection, collection_id)
    if not row:
        raise HTTPException(status_code=404, detail="Cash collection not found")
    if staff.role == ROLE_EMPLOYEE and row.claimed_by_id != staff.id:
        raise HTTPException(status_code=403, detail="Only the claiming employee can check this payment")
    mode = pos_verification.get_mode(db)
    if mode == "off":
        return {"mode": mode, "status": "off", "ok": True, "message": "", "amount": None}
    try:
        amount = Decimal(body.amount.strip()) if body.amount and body.amount.strip() else None
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid amount") from exc
    check = await pos_verification.check_pos_transaction(
        db, get_paymob_client(), row, body.transaction_id, amount
    )
    return {"mode": mode, "status": check.status, "ok": check.ok,
            "message": check.message, "amount": check.amount}


@router.post("/cash/{collection_id}/collect")
async def cash_collect(
    collection_id: int,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(get_current_staff),
    proof: UploadFile = File(...),
    amount: str | None = Form(default=None),
    collect_method: str = Form(default="cash"),
    pos_transaction_id: str | None = Form(default=None),
) -> dict[str, Any]:
    from app.models.cash_collection import (
        COLLECT_METHOD_CASH,
        COLLECT_METHOD_POS,
        CashCollection,
    )

    method = (collect_method or COLLECT_METHOD_CASH).strip().lower()
    if method not in {COLLECT_METHOD_CASH, COLLECT_METHOD_POS}:
        raise HTTPException(status_code=400, detail="collect_method must be 'cash' or 'pos'")

    service = CashCollectionService(db)
    row = db.get(CashCollection, collection_id)
    if not row:
        raise HTTPException(status_code=404, detail="Cash collection not found")

    chosen: Decimal | None = None
    if amount and str(amount).strip():
        try:
            chosen = Decimal(str(amount).strip())
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid amount") from exc

    pos_check = None
    pos_mode = "off"
    if method == COLLECT_METHOD_POS:
        from app.integrations.factory import get_paymob_client
        from app.services import pos_verification

        pos_mode = pos_verification.get_mode(db)
        if pos_mode != "off":
            # Checked again here, so a result shown on the screen cannot be faked.
            pos_check = await pos_verification.check_pos_transaction(
                db, get_paymob_client(), row, pos_transaction_id, chosen
            )
            if pos_mode == "block" and not pos_check.ok:
                raise HTTPException(status_code=400, detail=pos_check.message)

    data = await proof.read()
    try:
        # The Google Drive upload is blocking (about 5 s with folder creation). Run it
        # on a worker thread so it does not freeze every other request on the event loop.
        await run_in_threadpool(
            service.save_proof,
            row,
            filename=proof.filename or "payment-proof.jpg",
            content_type=proof.content_type,
            data=data,
            staff=staff,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    orchestrator = WorkflowOrchestrator(db)
    try:
        workflow = await orchestrator.collect_cash(
            collection_id,
            staff_id=staff.id,
            amount=chosen,
            collect_method=method,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    row = db.get(CashCollection, collection_id)
    if row is not None and method == COLLECT_METHOD_POS:
        row.pos_transaction_id = (pos_transaction_id or "").strip()[:64] or None
        row.pos_check_status = pos_check.status if pos_check else "not_checked"
        row.pos_check_note = (pos_check.message if pos_check else "")[:500] or None
        db.commit()
        db.refresh(row)
    return {
        "collection": service.collection_to_dict(row) if row else None,
        "workflow": {
            "id": workflow.id,
            "amount_paid": str(workflow.amount_paid),
            "remaining_balance": str(workflow.remaining_balance),
            "payment_status": workflow.payment_status,
        },
        "job": orchestrator.last_job_key,
    }


@router.get("/cash/{collection_id}/proof")
def cash_collection_proof(
    collection_id: int,
    db: Session = Depends(get_db),
    _staff: StaffUser = Depends(get_current_staff),
):
    from fastapi.responses import Response

    from app.models.cash_collection import CashCollection

    row = db.get(CashCollection, collection_id)
    if not row:
        raise HTTPException(status_code=404, detail="Cash collection not found")
    try:
        data, ctype, name = CashCollectionService(db).read_proof_bytes(row)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(
        content=data,
        media_type=ctype,
        headers={"Content-Disposition": f'inline; filename="{name}"'},
    )


@router.get("/cash/my-summary")
def cash_my_summary(
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(get_current_staff),
) -> dict[str, Any]:
    service = CashCollectionService(db)
    bal = service.employee_balances(staff.id)
    mine = next(
        (
            row
            for row in service.collection_totals_by_staff()
            if row["employee_id"] == staff.id
        ),
        None,
    )
    return {
        "employee_id": staff.id,
        "on_hand": str(bal["on_hand"]),
        "deposited": str(bal["deposited"]),
        "left_to_deposit": str(bal["left_to_deposit"]),
        "collected": str(bal["collected"]),
        "pos_collected": (mine or {}).get("pos_collected", "0.00"),
        "cash_count": (mine or {}).get("cash_count", 0),
        "pos_count": (mine or {}).get("pos_count", 0),
        "currency": "AED",
    }


@router.get("/cash/collectors")
def cash_collectors(
    db: Session = Depends(get_db),
    _staff: StaffUser = Depends(get_current_staff),
) -> dict[str, Any]:
    """Who collected how much, and from which customer. No one else's cash still in hand."""
    service = CashCollectionService(db)
    return {"items": service.collection_totals_by_staff()}


@router.get("/cash/receipts")
def cash_receipts(
    db: Session = Depends(get_db),
    _staff: StaffUser = Depends(get_current_staff),
    q: str | None = None,
    method: str | None = None,
    employee_id: int | None = None,
    limit: int = Query(default=200, ge=1, le=500),
) -> dict[str, Any]:
    """Who collected from which customer. Filter by person, cash or POS, or a name search."""
    return {
        "items": CashCollectionService(db).collection_receipts(
            limit=limit,
            employee_id=employee_id,
            method=method,
            q=q,
        )
    }


@router.post("/cash/deposits")
def cash_deposit(
    body: DepositBody,
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(get_current_staff),
) -> dict[str, Any]:
    service = CashCollectionService(db)
    employee_id = body.employee_id or staff.id
    try:
        row = service.record_deposit(
            employee_id=employee_id,
            amount=body.amount,
            note=body.note,
            recorded_by=staff,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    bal = service.employee_balances(employee_id)
    return {
        "id": row.id,
        "employee_id": row.employee_id,
        "amount": str(row.amount),
        "note": row.note,
        "deposited_at": row.deposited_at.isoformat() if row.deposited_at else None,
        "balances": {
            "on_hand": str(bal["on_hand"]),
            "deposited": str(bal["deposited"]),
            "left_to_deposit": str(bal["left_to_deposit"]),
        },
    }


@router.get("/cash/deposits")
def cash_deposits_list(
    employee_id: int | None = None,
    date_from: str | None = Query(default=None, description="YYYY-MM-DD"),
    date_to: str | None = Query(default=None, description="YYYY-MM-DD"),
    sort_by: Literal["deposited_at", "amount", "employee_name"] = Query(
        default="deposited_at"
    ),
    sort_dir: Literal["asc", "desc"] = Query(default="desc"),
    db: Session = Depends(get_db),
    staff: StaffUser = Depends(get_current_staff),
) -> dict[str, Any]:
    service = CashCollectionService(db)
    if staff.role != ROLE_MANAGER:
        employee_id = staff.id
    rows = service.list_deposits(
        employee_id=employee_id,
        date_from=_parse_optional_date(date_from, "date_from"),
        date_to=_parse_optional_date(date_to, "date_to"),
        sort_by=sort_by,
        sort_dir=sort_dir,
    )
    return {
        "items": [
            {
                "id": r.id,
                "employee_id": r.employee_id,
                "employee_name": r.employee.name if r.employee else None,
                "amount": str(r.amount),
                "currency": r.currency,
                "note": r.note,
                "deposited_at": r.deposited_at.isoformat() if r.deposited_at else None,
                "recorded_by_name": r.recorded_by.name if r.recorded_by else None,
            }
            for r in rows
        ]
    }


@router.get("/employees")
def list_employees(
    db: Session = Depends(get_db),
    _manager: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    return {"items": CashCollectionService(db).list_employees()}


@router.post("/employees")
def create_employee(
    body: EmployeeCreateBody,
    db: Session = Depends(get_db),
    _manager: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    try:
        user = CashCollectionService(db).create_employee(
            email=body.email, name=body.name, password=body.password
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"id": user.id, "email": user.email, "name": user.name, "role": user.role}


@router.patch("/employees/{employee_id}")
def patch_employee(
    employee_id: int,
    body: EmployeePatchBody,
    db: Session = Depends(get_db),
    _manager: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    try:
        user = CashCollectionService(db).patch_employee(
            employee_id,
            is_active=body.is_active,
            password=body.password,
            name=body.name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "is_active": user.is_active,
        "role": user.role,
    }


@router.delete("/employees/{employee_id}")
def delete_employee(
    employee_id: int,
    db: Session = Depends(get_db),
    _manager: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    from app.models.staff_user import ROLE_EMPLOYEE
    from app.services.staff_auth import delete_staff_user

    user = db.get(StaffUser, employee_id)
    if user is None or user.role != ROLE_EMPLOYEE:
        raise HTTPException(status_code=404, detail="Employee not found")
    try:
        delete_staff_user(db, user)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"deleted": True, "id": employee_id}


@router.get("/dashboard")
def manager_dashboard(
    db: Session = Depends(get_db),
    _manager: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    return CashCollectionService(db).dashboard()


@router.get("/transactions")
def manager_transactions(
    channel: Literal["all", "cash", "pos", "online"] = Query(default="all"),
    employee_id: int | None = None,
    q: str | None = None,
    date_from: str | None = Query(default=None, description="YYYY-MM-DD"),
    date_to: str | None = Query(default=None, description="YYYY-MM-DD"),
    sort_by: Literal[
        "paid_at", "amount", "customer_name", "channel", "course_title"
    ] = Query(default="paid_at"),
    sort_dir: Literal["asc", "desc"] = Query(default="desc"),
    db: Session = Depends(get_db),
    _manager: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    items = CashCollectionService(db).list_transactions(
        channel=channel,
        employee_id=employee_id,
        q=q,
        date_from=_parse_optional_date(date_from, "date_from"),
        date_to=_parse_optional_date(date_to, "date_to"),
        sort_by=sort_by,
        sort_dir=sort_dir,
    )
    return {"items": items}


@router.get("/receivables")
def receivables(
    status: Literal["all", "overdue", "due_soon", "on_track", "unscheduled", "paid"] = Query(default="all"),
    q: str | None = None,
    date_from: str | None = Query(default=None, description="Next due date from, YYYY-MM-DD"),
    date_to: str | None = Query(default=None, description="Next due date to, YYYY-MM-DD"),
    sort_by: Literal["days_overdue", "left", "next_due", "customer_name", "total"] = Query(
        default="days_overdue"
    ),
    sort_dir: Literal["asc", "desc"] = Query(default="desc"),
    db: Session = Depends(get_db),
    _manager: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    """Who still owes money, who is overdue, and who has paid, one row per order."""
    from app.services.receivables import build_receivables

    return build_receivables(
        db,
        status=status,
        q=q,
        date_from=_parse_optional_date(date_from, "date_from"),
        date_to=_parse_optional_date(date_to, "date_to"),
        sort_by=sort_by,
        sort_dir=sort_dir,
    )


@router.get("/bank-transfers")
def bank_transfers_list(
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
    _manager: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    from app.services.bank_transfer_service import BankTransferService

    service = BankTransferService(db)
    rows = service.list_for_manager(status=status)
    return {"items": [service.submission_to_dict(r) for r in rows]}


@router.get("/bank-transfers/{submission_id}")
def bank_transfer_detail(
    submission_id: int,
    db: Session = Depends(get_db),
    _manager: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    from app.models.bank_transfer import BankTransferSubmission
    from app.services.bank_transfer_service import BankTransferService

    service = BankTransferService(db)
    row = db.get(BankTransferSubmission, submission_id)
    if not row:
        raise HTTPException(status_code=404, detail="Bank transfer not found")
    return service.submission_to_dict(row)


@router.get("/bank-transfers/{submission_id}/proof")
def bank_transfer_proof(
    submission_id: int,
    db: Session = Depends(get_db),
    _manager: StaffUser = Depends(require_manager),
):
    from fastapi.responses import Response

    from app.models.bank_transfer import BankTransferSubmission
    from app.services.bank_transfer_service import BankTransferService

    row = db.get(BankTransferSubmission, submission_id)
    if not row:
        raise HTTPException(status_code=404, detail="Bank transfer not found")
    try:
        data, ctype, name = BankTransferService(db).read_proof_bytes(row)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(
        content=data,
        media_type=ctype,
        headers={"Content-Disposition": f'inline; filename="{name}"'},
    )


@router.post("/bank-transfers/{submission_id}/approve")
async def bank_transfer_approve(
    submission_id: int,
    body: BankTransferReviewBody,
    db: Session = Depends(get_db),
    manager: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    from app.services.bank_transfer_service import BankTransferService

    service = BankTransferService(db)
    try:
        row = await service.approve(
            submission_id, staff=manager, note=body.note, amount=body.amount
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {**service.submission_to_dict(row), "job": service.last_job_key}


@router.post("/bank-transfers/{submission_id}/reject")
async def bank_transfer_reject(
    submission_id: int,
    body: BankTransferReviewBody,
    db: Session = Depends(get_db),
    manager: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    from app.services.bank_transfer_service import BankTransferService

    service = BankTransferService(db)
    try:
        row = await service.reject(submission_id, staff=manager, note=body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return service.submission_to_dict(row)


class InvoiceRetriggerBody(BaseModel):
    payment_transaction_id: int | None = None
    transaction_id: str | None = None
    workflow_id: int | None = None
    lead_id: int | None = None


@router.post("/invoices/retrigger")
async def retrigger_invoice(
    body: InvoiceRetriggerBody,
    db: Session = Depends(get_db),
    _manager: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    """Create missing Zoho invoice and (re)send to Bitrix + customer email.

    A payment that is still waiting for finance-manager approval is approved here
    instead, so the button cannot send an invoice while skipping the Bitrix
    trigger, the paid-status update and the lead stage move.
    """
    from sqlalchemy import select

    from app.models.customer_workflow import CustomerWorkflow
    from app.models.payment_transaction import PaymentTransaction
    from app.services.invoice_service import InvoiceService

    txn: PaymentTransaction | None = None
    if body.payment_transaction_id is not None:
        txn = db.get(PaymentTransaction, body.payment_transaction_id)
    elif body.transaction_id:
        txn = db.scalar(
            select(PaymentTransaction).where(
                PaymentTransaction.transaction_id == body.transaction_id
            )
        )

    workflow: CustomerWorkflow | None = None
    if txn is not None:
        workflow = txn.workflow
    elif body.workflow_id is not None:
        workflow = db.get(CustomerWorkflow, body.workflow_id)
    elif body.lead_id is not None:
        workflow = db.scalar(
            select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == body.lead_id)
        )

    if workflow is None:
        raise HTTPException(status_code=404, detail="Workflow not found for this payment")

    if txn is None:
        txn = db.scalar(
            select(PaymentTransaction)
            .where(PaymentTransaction.workflow_id == workflow.id)
            .order_by(PaymentTransaction.paid_at.desc())
        )
    if txn is None:
        raise HTTPException(
            status_code=400,
            detail="No recorded payment found for this workflow - cannot create invoice",
        )

    from app.models.finance_verification import STATUS_PENDING, FinanceVerification
    from app.services.finance_verification_service import FinanceVerificationService

    pending = db.scalar(
        select(FinanceVerification).where(
            FinanceVerification.payment_transaction_id == txn.id,
            FinanceVerification.status == STATUS_PENDING,
        )
    )
    if pending is not None:
        logger.info(
            "Invoice retrigger on a held payment - approving it instead | "
            "verification=%s txn=%s lead=%s by=%s",
            pending.id,
            txn.id,
            workflow.bitrix_lead_id,
            _manager.email,
        )
        try:
            released = await FinanceVerificationService(db).decide(
                pending.id,
                staff=_manager,
                approve=True,
                note="Approved from Create & send invoice",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        db.refresh(workflow)
        return {
            "ok": True,
            "released_hold": True,
            "created_new": False,
            "zoho_invoice_id": workflow.zoho_invoice_id,
            "invoice_number": workflow.zoho_invoice_id,
            "verification": released,
            "steps": {"zoho": "released", "bitrix": "released", "email": "released"},
        }

    from app.config import get_settings
    from app.services import background_jobs

    if get_settings().post_payment_background and txn.post_state in ("problem", "running"):
        # The payment's follow-up did not finish: carry on from where it stopped.
        from app.services.payment_followup import start_resume

        key = f"payment:{txn.id}"
        live = background_jobs.get_job(key)
        if live is None or live.state != background_jobs.STATE_RUNNING:
            start_resume(
                txn.id,
                get_settings(),
                label=f"Finishing the follow-up for lead {workflow.bitrix_lead_id}",
            )
        return {"ok": True, "queued": True, "job": key, "steps": {}}

    if get_settings().post_payment_background:
        # Zoho + Bitrix + email take many seconds. Answer now, finish in the background,
        # and let the screen follow the job and show any step that failed.
        workflow_id, txn_id = workflow.id, txn.id

        async def _run() -> list[str]:
            with background_jobs.open_session() as bg:
                bg_workflow = bg.get(CustomerWorkflow, workflow_id)
                bg_txn = bg.get(PaymentTransaction, txn_id)
                if bg_workflow is None or bg_txn is None:
                    return ["The payment record could not be found"]
                outcome = await InvoiceService(bg).retrigger_invoice_delivery(
                    bg_workflow, bg_txn
                )
            problems = [
                f"{step}: {str(state)[:120]}"
                for step, state in (outcome.get("steps") or {}).items()
                if str(state).startswith("error")
            ]
            if not outcome.get("ok") and not problems:
                problems.append(str(outcome.get("detail") or "Invoice delivery failed"))
            return problems

        key = f"invoice:{txn_id}"
        background_jobs.spawn(key, f"Invoice for lead {workflow.bitrix_lead_id}", _run)
        return {"ok": True, "queued": True, "job": key, "steps": {}}

    result = await InvoiceService(db).retrigger_invoice_delivery(workflow, txn)
    if not result.get("ok") and str(result.get("steps", {}).get("zoho", "")).startswith(
        "error"
    ):
        raise HTTPException(
            status_code=400,
            detail=result.get("detail") or "Invoice retrigger failed in Zoho",
        )
    return result


@router.get("/jobs/{job_key}")
def job_status(
    job_key: str,
    db: Session = Depends(get_db),
    _staff: StaffUser = Depends(get_current_staff),
) -> dict[str, Any]:
    """Progress of work started by an Approve / Collect button (invoice, Bitrix, email)."""
    from app.models.payment_transaction import PaymentTransaction
    from app.services.background_jobs import get_job

    job = get_job(job_key)
    if job is not None:
        return job.to_dict()
    # Not in memory (finished long ago, or the server restarted): use the saved state.
    if job_key.startswith("payment:") and job_key[8:].isdigit():
        txn = db.get(PaymentTransaction, int(job_key[8:]))
        if txn is not None and txn.post_state:
            return {
                "key": job_key,
                "state": txn.post_state,
                "problems": list(txn.post_problems or []),
                "label": "",
                "seconds": 0,
            }
    return {"key": job_key, "state": "unknown", "problems": [], "label": "", "seconds": 0}
