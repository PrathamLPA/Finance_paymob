"""Developer administrator: people, live counts, and the finance-verification switch."""

from __future__ import annotations

import logging
import secrets
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.deps.staff import require_admin, require_manager, scope_to_data_mode
from app.models.bank_transfer import BankTransferSubmission
from app.models.cash_collection import STATUS_CLAIMED, STATUS_OPEN, CashCollection
from app.config import get_settings
from app.db.data_mode import MODE_LIVE, current_data_mode, set_data_mode
from app.services.data_reset import clear_mode_data
from app.models.customer_workflow import CustomerWorkflow
from app.models.email_log import EmailLog
from app.models.lead_admission import LeadAdmission  # noqa: F401  (registers the table)
from app.models.workflow_card import WorkflowCard  # noqa: F401  (registers the table)
from app.models.lead_split import LeadSplit  # noqa: F401  (registers the table)
from app.models.finance_verification import STATUS_PENDING, FinanceVerification
from app.models.payment_session import PaymentSession
from app.models.price_approval import PriceApproval
from app.models.payment_transaction import PaymentTransaction
from app.models.staff_user import ROLE_ADMIN, ROLE_EMPLOYEE, ROLE_MANAGER, StaffUser
from app.services import pos_verification
from app.services.finance_verification_service import FinanceVerificationService
from app.services.staff_auth import hash_password

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/staff/admin", tags=["admin"], dependencies=[Depends(scope_to_data_mode)]
)

_ROLES = {ROLE_ADMIN, ROLE_MANAGER, ROLE_EMPLOYEE}


class StaffCreateBody(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    name: str = Field(min_length=1, max_length=255)
    # Leave out for people who only sign in with Google.
    password: str | None = Field(default=None, min_length=6)
    role: Literal["admin", "manager", "employee"] = "employee"


class StaffPatchBody(BaseModel):
    is_active: bool | None = None
    role: Literal["admin", "manager", "employee"] | None = None
    name: str | None = Field(default=None, min_length=1, max_length=255)
    password: str | None = Field(default=None, min_length=6)


class VerificationToggleBody(BaseModel):
    enabled: bool


class TermsBody(BaseModel):
    content: str = Field(default="", max_length=70_000)
    note: str | None = Field(default=None, max_length=255)


class DataModeBody(BaseModel):
    mode: Literal["test", "live"]


class ClearDataBody(BaseModel):
    confirm: str = ""


class VerificationDecisionBody(BaseModel):
    note: str | None = None


def _person(user: StaffUser) -> dict[str, Any]:
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "role": user.role,
        "is_active": user.is_active,
    }


@router.get("/overview")
def admin_overview(
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    service = FinanceVerificationService(db)
    staff = service.staff_counts()
    txn_count = db.scalar(select(func.count()).select_from(PaymentTransaction)) or 0
    open_cash = db.scalar(
        select(func.count())
        .select_from(CashCollection)
        .where(CashCollection.status.in_([STATUS_OPEN, STATUS_CLAIMED]))
    ) or 0
    pending_bank = db.scalar(
        select(func.count())
        .select_from(BankTransferSubmission)
        .where(BankTransferSubmission.status == "pending_review")
    ) or 0
    return {
        "finance_manager_verification": service.is_enabled(),
        "verification_channels": service.channel_settings(),
        "pos_verification_mode": pos_verification.get_mode(db),
        "staff": staff,
        "staff_total": sum(staff.values()),
        "transactions": int(txn_count),
        "open_cash_collections": int(open_cash),
        "pending_bank_transfers": int(pending_bank),
        "pending_verifications": service.counts()["pending"],
        "data_mode": current_data_mode(),
    }


@router.put("/data-mode")
def set_mode(
    body: DataModeBody,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    mode = set_data_mode(db, body.mode, admin.id)
    logger.warning("Data mode set to %s by %s", mode, admin.email)
    return {"data_mode": mode}


@router.post("/clear-data")
def clear_data(
    body: ClearDataBody,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    """Delete every payment record of the ACTIVE mode only (the other mode is untouched)."""
    mode = current_data_mode()
    phrase = "DELETE LIVE DATA" if mode == MODE_LIVE else "CLEAR TEST DATA"
    if body.confirm.strip() != phrase:
        raise HTTPException(status_code=400, detail=f"Type {phrase} to confirm")
    logger.warning("Clearing %s payment data | requested by %s", mode, admin.email)
    deleted = clear_mode_data(db, mode)
    return {"data_mode": mode, "deleted": deleted}


class PosModeBody(BaseModel):
    mode: str


@router.put("/pos-verification")
def set_pos_verification(
    body: PosModeBody,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    try:
        mode = pos_verification.set_mode(db, body.mode, admin)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"pos_verification_mode": mode}


@router.put("/verification/channels/{channel}")
def set_verification_channel(
    channel: str,
    body: VerificationToggleBody,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    service = FinanceVerificationService(db)
    try:
        service.set_channel(channel, body.enabled, admin)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"channels": service.channel_settings(), "finance_manager_verification": service.is_enabled()}


@router.put("/verification")
def set_verification(
    body: VerificationToggleBody,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    service = FinanceVerificationService(db)
    enabled = service.set_enabled(body.enabled, admin)
    return {"finance_manager_verification": enabled, "channels": service.channel_settings()}


@router.get("/people")
def list_people(
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    users = list(db.scalars(select(StaffUser).order_by(StaffUser.role, StaffUser.name)).all())
    return {"items": [_person(u) for u in users]}


@router.post("/people")
def create_person(
    body: StaffCreateBody,
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    email = body.email.strip().lower()
    if body.role not in _ROLES:
        raise HTTPException(status_code=400, detail="Unknown role")
    existing = db.scalar(select(StaffUser).where(StaffUser.email == email))
    if existing:
        raise HTTPException(status_code=400, detail="An account with this email already exists")
    user = StaffUser(
        email=email,
        name=body.name.strip(),
        password_hash=hash_password(body.password or secrets.token_urlsafe(32)),
        role=body.role,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return _person(user)


@router.patch("/people/{user_id}")
def patch_person(
    user_id: int,
    body: StaffPatchBody,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    user = db.get(StaffUser, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="Person not found")
    if user.id == admin.id and body.is_active is False:
        raise HTTPException(status_code=400, detail="You cannot deactivate your own account")
    if user.id == admin.id and body.role and body.role != ROLE_ADMIN:
        raise HTTPException(status_code=400, detail="You cannot remove your own administrator role")
    if body.role is not None:
        user.role = body.role
    if body.is_active is not None:
        user.is_active = body.is_active
    if body.name is not None and body.name.strip():
        user.name = body.name.strip()
    if body.password:
        user.password_hash = hash_password(body.password)
    db.commit()
    db.refresh(user)
    return _person(user)


@router.delete("/people/{user_id}")
def delete_person(
    user_id: int,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    from app.services.staff_auth import delete_staff_user

    user = db.get(StaffUser, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="Person not found")
    if user.id == admin.id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account")
    try:
        delete_staff_user(db, user)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"deleted": True, "id": user_id}


@router.get("/verifications")
def list_verifications(
    status: str | None = None,
    db: Session = Depends(get_db),
    _reviewer: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    service = FinanceVerificationService(db)
    return {
        "enabled": service.is_enabled(),
        "channels": service.channel_settings(),
        "items": service.list_items(status=status),
    }


@router.post("/verifications/{verification_id}/approve")
async def approve_verification(
    verification_id: int,
    body: VerificationDecisionBody,
    db: Session = Depends(get_db),
    reviewer: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    try:
        return await FinanceVerificationService(db).decide(
            verification_id, staff=reviewer, approve=True, note=body.note
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/verifications/{verification_id}/reject")
async def reject_verification(
    verification_id: int,
    body: VerificationDecisionBody,
    db: Session = Depends(get_db),
    reviewer: StaffUser = Depends(require_manager),
) -> dict[str, Any]:
    try:
        return await FinanceVerificationService(db).decide(
            verification_id, staff=reviewer, approve=False, note=body.note
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


@router.get("/payment-links")
def payment_links_overview(
    limit: int = 200,
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    """Every payment link, the emails sent, the mode chosen and what still needs approval."""
    limit = max(1, min(limit, 500))
    settings = get_settings()
    base = (settings.payment_frontend_base_url or settings.public_base_url or "").rstrip("/")

    emails = list(
        db.scalars(select(EmailLog).order_by(EmailLog.id.desc()).limit(500)).all()
    )
    rows = db.execute(
        select(PaymentSession, CustomerWorkflow)
        .join(CustomerWorkflow, CustomerWorkflow.id == PaymentSession.workflow_id)
        .order_by(PaymentSession.id.desc())
        .limit(limit)
    ).all()

    session_ids = [session.id for session, _ in rows]
    txn_by_session: dict[int, PaymentTransaction] = {}
    verification_by_txn: dict[int, FinanceVerification] = {}
    if session_ids:
        for txn in db.scalars(
            select(PaymentTransaction).where(PaymentTransaction.payment_session_id.in_(session_ids))
        ):
            if txn.payment_session_id is not None:
                txn_by_session[txn.payment_session_id] = txn
        txn_ids = [t.id for t in txn_by_session.values()]
        if txn_ids:
            for ver in db.scalars(
                select(FinanceVerification).where(
                    FinanceVerification.payment_transaction_id.in_(txn_ids)
                )
            ):
                verification_by_txn[ver.payment_transaction_id] = ver

    def _emails_for(token: str) -> list[dict[str, Any]]:
        return [
            {
                "id": mail.id,
                "to": mail.to_email,
                "subject": mail.subject,
                "status": mail.status,
                "sent_at": _iso(mail.created_at),
            }
            for mail in emails
            if token and token in (mail.body or "")
        ]

    links: list[dict[str, Any]] = []
    for session, workflow in rows:
        txn = txn_by_session.get(session.id)
        ver = verification_by_txn.get(txn.id) if txn is not None else None
        links.append(
            {
                "id": session.id,
                "lead_id": workflow.bitrix_lead_id,
                "customer_name": workflow.customer_name,
                "customer_email": workflow.customer_email,
                "customer_phone": workflow.customer_phone,
                "bitrix_posted_at": _iso(session.link_commented_at),
                "amount": str(session.charge_amount),
                "currency": session.currency,
                "installment_number": session.installment_number,
                "channel": session.channel,
                "chosen_mode": session.customer_payment_mode,
                "paid_with": txn.source_type if txn is not None else None,
                "status": session.status,
                "payment_url": f"{base}/payment/{session.token}",
                "paymob_checkout_url": session.paymob_checkout_url,
                "created_at": _iso(session.created_at),
                "expires_at": _iso(session.expires_at),
                "completed_at": _iso(session.completed_at),
                "emails": _emails_for(session.token),
                "approval": (
                    {"id": ver.id, "status": ver.status} if ver is not None else None
                ),
            }
        )

    pending: list[dict[str, Any]] = []
    for ver in db.scalars(
        select(FinanceVerification)
        .where(FinanceVerification.status == STATUS_PENDING)
        .order_by(FinanceVerification.id.desc())
    ):
        txn = db.get(PaymentTransaction, ver.payment_transaction_id)
        session = (
            db.get(PaymentSession, txn.payment_session_id)
            if txn is not None and txn.payment_session_id
            else None
        )
        pending.append(
            {
                "id": ver.id,
                "lead_id": ver.bitrix_lead_id,
                "customer_name": ver.customer_name,
                "amount": ver.amount,
                "currency": ver.currency,
                "channel": ver.channel,
                "chosen_mode": session.customer_payment_mode if session is not None else None,
                "paid_with": txn.source_type if txn is not None else None,
                "transaction_id": txn.transaction_id if txn is not None else None,
                "created_at": _iso(ver.created_at),
            }
        )

    def _naive(value: Any) -> Any:
        return value.replace(tzinfo=None) if value is not None else None

    def _link_after(approval: PriceApproval, workflow: CustomerWorkflow) -> dict[str, Any] | None:
        """The payment link created for this lead once the manager approved."""
        if approval.status != "approved" or approval.decided_at is None:
            return None
        decided = _naive(approval.decided_at)
        for session in db.scalars(
            select(PaymentSession)
            .where(PaymentSession.workflow_id == workflow.id)
            .order_by(PaymentSession.id.desc())
            .limit(5)
        ):
            if _naive(session.created_at) is not None and _naive(session.created_at) >= decided:
                return {
                    "url": f"{base}/payment/{session.token}",
                    "status": session.status,
                    "created_at": _iso(session.created_at),
                    "bitrix_posted_at": _iso(session.link_commented_at),
                    "emails": _emails_for(session.token),
                }
        return None

    approvals: list[dict[str, Any]] = []
    for approval, workflow in db.execute(
        select(PriceApproval, CustomerWorkflow)
        .join(CustomerWorkflow, CustomerWorkflow.id == PriceApproval.workflow_id)
        .order_by(PriceApproval.id.desc())
        .limit(limit)
    ).all():
        approvals.append(
            {
                "id": approval.id,
                "lead_id": approval.bitrix_lead_id,
                "lead_title": approval.lead_title,
                "customer_name": workflow.customer_name,
                "sales_owner": approval.owner_name,
                "manager_name": approval.manager_name,
                "manager_email": approval.manager_email,
                "status": approval.status,
                "reason": approval.reason,
                "currency": approval.currency,
                "total_payable": approval.total_payable,
                "catalog_minimum_total": approval.catalog_minimum_total,
                "sent_at": _iso(approval.notified_at),
                "sent_via": approval.notified_via,
                "created_at": _iso(approval.created_at),
                "expires_at": _iso(approval.expires_at),
                "decided_at": _iso(approval.decided_at),
                "decision_note": approval.decision_note,
                "approval_url": f"{base}/approvals/{approval.token}",
                "emails": _emails_for(approval.token),
                "customer_email": workflow.customer_email,
                "customer_phone": workflow.customer_phone,
                "payment_link": _link_after(approval, workflow),
            }
        )

    return {
        "verification_enabled": FinanceVerificationService(db).is_enabled(),
        "price_approvals": approvals,
        "links": links,
        "pending_approvals": pending,
        "emails": [
            {
                "id": mail.id,
                "to": mail.to_email,
                "subject": mail.subject,
                "status": mail.status,
                "has_attachment": mail.has_attachment,
                "sent_at": _iso(mail.created_at),
                "body": mail.body,
            }
            for mail in emails[:limit]
        ],
    }


def _terms_item(service: Any, row: Any, *, with_content: bool = False) -> dict[str, Any]:
    item = {
        "id": row.id,
        "version": row.version,
        "note": row.note,
        "published_by": row.published_by_name,
        "published_at": _iso(row.published_at),
        "is_active": bool(row.is_active),
    }
    if with_content:
        item["content"] = row.content
        item["html"] = service.markdown_to_html(row.content)
    return item


@router.get("/terms")
def get_terms(
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    """What customers see now, the original text, and every version published so far."""
    from app.services.terms_service import TermsService

    service = TermsService(db)
    document = service.active_document()
    built_in = service.built_in_markdown()
    if document is not None:
        active = _terms_item(service, document, with_content=True)
    else:
        active = {
            "id": None,
            "version": service.current_version(),
            "note": "Original text that came with the app",
            "published_by": None,
            "published_at": None,
            "is_active": True,
            "content": built_in,
            "html": service.markdown_to_html(built_in),
        }
    return {
        "active": active,
        "built_in_content": built_in,
        "history": [_terms_item(service, row) for row in service.history()],
    }


@router.get("/terms/{terms_id}")
def get_terms_version(
    terms_id: int,
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    from app.models.terms_document import TermsDocument
    from app.services.terms_service import TermsService

    row = db.get(TermsDocument, terms_id)
    if row is None:
        raise HTTPException(status_code=404, detail="That version was not found")
    return _terms_item(TermsService(db), row, with_content=True)


@router.post("/terms/preview")
def preview_terms(
    body: TermsBody,
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    """The customer-facing HTML for text that has not been published yet."""
    from app.services.terms_service import TermsService

    return {"html": TermsService(db).markdown_to_html(body.content)}


@router.post("/terms")
def publish_terms(
    body: TermsBody,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    """Publish an edit. Customers see it from their next page load."""
    from app.services.terms_service import TermsService

    service = TermsService(db)
    try:
        row = service.publish(body.content, staff=admin, note=body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _terms_item(service, row, with_content=True)


@router.post("/terms/{terms_id}/restore")
def restore_terms(
    terms_id: int,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    """Publish an earlier version again as a new version."""
    from app.models.terms_document import TermsDocument
    from app.services.terms_service import TermsService

    old = db.get(TermsDocument, terms_id)
    if old is None:
        raise HTTPException(status_code=404, detail="That version was not found")
    service = TermsService(db)
    try:
        row = service.publish(
            old.content, staff=admin, note=f"Restored from version {old.version}"
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _terms_item(service, row, with_content=True)


class AdmissionsBody(BaseModel):
    popup_enabled: bool | None = None
    pilot_user_ids: list[int] | None = Field(default=None, max_length=500)


@router.get("/admissions")
def get_admissions(
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    """Switches and live state of the Bitrix "Admissions" app."""
    from app.models.lead_admission import LeadAdmission, LeadAdmissionState
    from app.services.admission_service import AdmissionService

    info = AdmissionService(db).switches()
    info["leads_with_details"] = db.scalar(
        select(func.count(func.distinct(LeadAdmission.lead_id)))
    ) or 0
    info["leads_waiting"] = db.scalar(
        select(func.count()).select_from(LeadAdmissionState).where(
            LeadAdmissionState.hold_status == "held"
        )
    ) or 0
    held = db.scalars(
        select(LeadAdmissionState)
        .where(LeadAdmissionState.hold_status == "held")
        .order_by(LeadAdmissionState.held_at.desc())
        .limit(50)
    ).all()
    info["waiting"] = [
        {"lead_id": row.lead_id, "held_at": _iso(row.held_at)} for row in held
    ]
    return info


@router.put("/admissions")
def put_admissions(
    body: AdmissionsBody,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    from app.services.admission_service import AdmissionService

    return AdmissionService(db).set_switches(
        popup_enabled=body.popup_enabled,
        pilot_user_ids=body.pilot_user_ids,
        staff_id=admin.id,
    )


class CourseCardsBody(BaseModel):
    enabled: bool


@router.get("/course-cards")
def get_course_cards(
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    """One card per course: the switch, what is still to set up, and the cards made."""
    from app.models.workflow_card import WorkflowCard
    from app.services.course_cards import CourseCardBuilder

    info = CourseCardBuilder(db).status()
    rows = db.scalars(select(WorkflowCard).order_by(WorkflowCard.id.desc()).limit(200)).all()
    leads: dict[int, dict[str, Any]] = {}
    for row in rows:
        lead = leads.setdefault(row.lead_id, {"lead_id": row.lead_id, "cards": []})
        lead["cards"].append(
            {
                "kind": row.kind,
                "course": row.course_name,
                "deal_id": row.bitrix_deal_id,
                "amount": str(row.amount) if row.amount is not None else None,
                "created_at": _iso(row.created_at),
            }
        )
    info["recent"] = list(leads.values())[:20]
    from app.routers.b24_app import portal_host

    info["portal"] = portal_host()
    return info


@router.put("/course-cards")
def put_course_cards(
    body: CourseCardsBody,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    from app.services.course_cards import CourseCardBuilder

    try:
        return CourseCardBuilder(db).set_on(body.enabled, admin.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class AmUpdatesBody(BaseModel):
    timeline_note: bool | None = None
    todo: bool | None = None


@router.get("/am-updates")
def get_am_updates(
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    """Repeat purchases on a returning student's AM card: which updates are on."""
    from app.services.am_updates import AmPurchaseUpdates

    return AmPurchaseUpdates(db).switches()


@router.put("/am-updates")
def put_am_updates(
    body: AmUpdatesBody,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    from app.services.am_updates import AmPurchaseUpdates

    return AmPurchaseUpdates(db).set_switches(
        timeline_note=body.timeline_note, todo=body.todo, staff_id=admin.id
    )


class ApprovalNotifyBody(BaseModel):
    enabled: bool


@router.get("/approval-notify")
def get_approval_notify(
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    """Whether the responsible sales agent is told when the manager approves."""
    from app.services import approval_notice

    return {"enabled": approval_notice.is_on(db)}


@router.put("/approval-notify")
def put_approval_notify(
    body: ApprovalNotifyBody,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    from app.services import approval_notice

    return approval_notice.set_on(db, body.enabled, admin.id)


class CrossSellBody(BaseModel):
    enabled: bool


@router.get("/crosssell")
def get_crosssell(
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    """Cross-sell split: the switch, what is still to set up, recent splits."""
    from app.routers.b24_app import portal_host
    from app.services.crosssell_split import CrossSellSplit

    info = CrossSellSplit(db).status()
    info["portal"] = portal_host()
    return info


@router.put("/crosssell")
def put_crosssell(
    body: CrossSellBody,
    db: Session = Depends(get_db),
    admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    from app.services.crosssell_split import CrossSellSplit

    try:
        return CrossSellSplit(db).set_on(body.enabled, admin.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/crosssell/{lead_id}/complete")
async def complete_crosssell_order(
    lead_id: int,
    db: Session = Depends(get_db),
    _admin: StaffUser = Depends(require_admin),
) -> dict[str, Any]:
    """Fill the split order's Finance / Balance Due / Current Revenue / General cards now."""
    from app.models.customer_workflow import CustomerWorkflow
    from app.services.order_cards import NotReady, OrderCards

    workflow = db.scalar(select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == lead_id))
    if workflow is None:
        raise HTTPException(status_code=404, detail="No payment record for this lead")
    try:
        return await OrderCards(db).complete(workflow, final=True)
    except NotReady as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
