"""Cash collection queue, claim/collect, deposits, and staff ledger helpers."""

from __future__ import annotations

import logging
import mimetypes
import secrets
import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from app.config import Settings, get_settings
from app.models.cash_collection import (
    STATUS_CANCELLED,
    STATUS_CLAIMED,
    STATUS_COLLECTED,
    STATUS_OPEN,
    COLLECT_METHOD_CASH,
    COLLECT_METHOD_POS,
    CashCollection,
)
from app.models.cash_deposit import CashDeposit
from app.models.customer_workflow import CustomerWorkflow
from app.models.payment_transaction import PaymentTransaction
from app.models.staff_user import ROLE_ADMIN, ROLE_EMPLOYEE, ROLE_MANAGER, StaffUser
from app.services.installment_plan import (
    charge_installment_number_for_workflow,
    resolve_first_charge_for_workflow,
)
from app.services.staff_auth import hash_password

logger = logging.getLogger(__name__)

ALLOWED_PROOF_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "application/pdf",
}
MAX_PROOF_BYTES = 8 * 1024 * 1024


class CashCollectionQueued(Exception):
    """Raised when payment initiation enqueues cash instead of a Paymob link."""

    def __init__(self, collection: CashCollection):
        self.collection = collection
        super().__init__(
            f"Cash collection queued for lead {collection.bitrix_lead_id} "
            f"installment {collection.installment_number} (id={collection.id})"
        )


def course_title_from_workflow(workflow: CustomerWorkflow) -> str:
    snapshot = workflow.pricing_snapshot or {}
    lines = snapshot.get("lines") or []
    names = [
        str(row.get("product_name") or "").strip()
        for row in lines
        if isinstance(row, dict) and str(row.get("product_name") or "").strip()
    ]
    if names:
        return ", ".join(names[:3]) + ("…" if len(names) > 3 else "")
    lead = workflow.bitrix_lead_payload or {}
    title = str(lead.get("TITLE") or "").strip()
    return title or f"Lead {workflow.bitrix_lead_id}"


class CashCollectionService:
    def __init__(self, db: Session, settings: Settings | None = None):
        self.db = db
        self.settings = settings or get_settings()

    def _proof_dir(self) -> Path:
        path = Path(self.settings.storage_path) / "cash_proofs"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def save_proof(
        self,
        row: CashCollection,
        *,
        filename: str,
        content_type: str | None,
        data: bytes,
        staff: StaffUser,
    ) -> CashCollection:
        if row.status == STATUS_COLLECTED:
            raise ValueError("This collection was already recorded")
        if row.status != STATUS_CLAIMED or row.claimed_by_id != staff.id:
            raise ValueError("Only the claiming employee can attach a collection photo")
        if not data:
            raise ValueError("Empty file")
        if len(data) > MAX_PROOF_BYTES:
            raise ValueError("File too large (max 8MB)")
        ctype = (content_type or "").split(";")[0].strip().lower()
        if not ctype:
            guessed, _ = mimetypes.guess_type(filename)
            ctype = (guessed or "").lower()
        if ctype == "image/jpg":
            ctype = "image/jpeg"
        if ctype not in ALLOWED_PROOF_TYPES:
            raise ValueError("Only JPG, PNG, WEBP, or PDF photos are allowed")

        from app.services.proof_storage import (
            detect_content_type,
            delete_proof,
            extension_for,
            person_folder_name,
            store_proof,
        )

        # Trust the file itself, not its name: a JPEG saved as ".png" is stored as a JPEG.
        actual = detect_content_type(data)
        if actual is None:
            raise ValueError("The file does not look like a real photo or PDF")
        ctype = actual
        safe_name = f"{row.id}_{uuid.uuid4().hex[:12]}{extension_for(ctype)}"

        stored = store_proof(
            self.settings,
            local_dir=self._proof_dir(),
            filename=safe_name,
            person_folder=person_folder_name(row.bitrix_lead_id, row.customer_name),
            content_type=ctype,
            data=data,
        )
        delete_proof(self.settings, row.proof_path, local_dir=self._proof_dir())
        row.proof_path = stored
        row.proof_content_type = ctype
        row.proof_original_name = (filename or safe_name)[:255]
        self.db.commit()
        self.db.refresh(row)
        return row

    def read_proof_bytes(self, row: CashCollection) -> tuple[bytes, str, str]:
        if not row.proof_path:
            raise ValueError("No proof uploaded")
        from app.services.proof_storage import read_proof

        data = read_proof(self.settings, row.proof_path)
        name = row.proof_original_name or Path(row.proof_path).name
        return (
            data,
            row.proof_content_type or "application/octet-stream",
            name,
        )

    def _prior_registrant_details(
        self, workflow: CustomerWorkflow
    ) -> tuple[str, str, str] | None:
        """Name/email/phone from an earlier terms acceptance on this workflow."""
        from app.models.payment_session import PaymentSession
        from app.models.terms_acceptance import TermsAcceptance

        prior = self.db.scalar(
            select(TermsAcceptance)
            .join(
                PaymentSession,
                PaymentSession.id == TermsAcceptance.payment_session_id,
            )
            .where(PaymentSession.workflow_id == workflow.id)
            .order_by(TermsAcceptance.id.desc())
        )
        if prior:
            name = (prior.registrant_name or "").strip()
            email = (prior.registrant_email or "").strip()
            phone = (prior.registrant_phone or "").strip()
            if name and email:
                return name, email, phone

        name = (workflow.customer_name or "").strip()
        email = (workflow.customer_email or "").strip()
        phone = (workflow.customer_phone or "").strip()
        if (
            workflow.amount_paid
            and Decimal(workflow.amount_paid) > 0
            and name
            and email
        ):
            return name, email, phone
        return None

    def inherit_details_from_prior_payment(
        self,
        row: CashCollection,
        workflow: CustomerWorkflow | None = None,
    ) -> bool:
        """I2+ cash: reuse first-payment form fill — no second terms visit required."""
        if row.details_ready_at:
            return True
        if row.status == STATUS_COLLECTED:
            return True

        number = int(row.installment_number or 1)
        workflow = workflow or row.workflow or self.db.get(
            CustomerWorkflow, row.workflow_id
        )
        if not workflow:
            return False

        is_subsequent = number > 1 or (
            workflow.amount_paid is not None
            and Decimal(workflow.amount_paid) > 0
        )
        if not is_subsequent:
            return False

        details = self._prior_registrant_details(workflow)
        if not details:
            return False

        name, email, phone = details
        row.customer_name = name
        row.customer_email = email
        row.customer_phone = phone or row.customer_phone
        row.details_ready_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(row)
        logger.info(
            "Cash details inherited from prior payment | collection_id=%s "
            "workflow=%s installment=%s",
            row.id,
            workflow.id,
            number,
        )
        return True

    def enqueue_from_workflow(
        self,
        workflow: CustomerWorkflow,
        *,
        lead: dict[str, Any] | None = None,
        due_amount: Decimal | None = None,
        installment_number: int | None = None,
    ) -> CashCollection:
        lead = lead or workflow.bitrix_lead_payload or {}
        number = installment_number or charge_installment_number_for_workflow(workflow) or 1
        if due_amount is None:
            plan = resolve_first_charge_for_workflow(
                workflow, lead=lead, settings=self.settings
            )
            due_amount = Decimal(plan.amount).quantize(Decimal("0.01"))

        existing = self.db.scalar(
            select(CashCollection).where(
                CashCollection.workflow_id == workflow.id,
                CashCollection.installment_number == number,
            )
        )
        if existing:
            if existing.status == STATUS_COLLECTED:
                return existing
            if existing.status == STATUS_CANCELLED:
                existing.status = STATUS_OPEN
                existing.claimed_by_id = None
                existing.claimed_at = None
                existing.collected_by_id = None
                existing.collected_at = None
                existing.collected_amount = Decimal("0.00")
                existing.details_ready_at = None
                existing.payment_session_id = None
                existing.proof_path = None
                existing.proof_content_type = None
                existing.proof_original_name = None
            existing.due_amount = due_amount
            existing.course_title = course_title_from_workflow(workflow)
            existing.customer_name = workflow.customer_name
            existing.customer_email = workflow.customer_email
            existing.customer_phone = workflow.customer_phone
            existing.currency = workflow.currency or self.settings.default_currency
            self.db.commit()
            self.db.refresh(existing)
            self.inherit_details_from_prior_payment(existing, workflow)
            return existing

        row = CashCollection(
            workflow_id=workflow.id,
            bitrix_lead_id=workflow.bitrix_lead_id,
            installment_number=number,
            course_title=course_title_from_workflow(workflow),
            customer_name=workflow.customer_name,
            customer_email=workflow.customer_email,
            customer_phone=workflow.customer_phone,
            due_amount=due_amount,
            collected_amount=Decimal("0.00"),
            currency=workflow.currency or self.settings.default_currency,
            status=STATUS_OPEN,
        )
        self.db.add(row)
        try:
            self.db.commit()
        except Exception:
            self.db.rollback()
            existing = self.db.scalar(
                select(CashCollection).where(
                    CashCollection.workflow_id == workflow.id,
                    CashCollection.installment_number == number,
                )
            )
            if existing:
                logger.info(
                    "Cash collection race recovered id=%s lead=%s installment=%s",
                    existing.id,
                    existing.bitrix_lead_id,
                    existing.installment_number,
                )
                self.inherit_details_from_prior_payment(existing, workflow)
                return existing
            raise
        self.db.refresh(row)
        self.inherit_details_from_prior_payment(row, workflow)
        logger.info(
            "Cash collection enqueued id=%s lead=%s installment=%s amount=%s "
            "details_ready=%s",
            row.id,
            row.bitrix_lead_id,
            row.installment_number,
            row.due_amount,
            bool(row.details_ready_at),
        )
        return row

    def list_queue(self, *, staff: StaffUser) -> list[CashCollection]:
        stmt = (
            select(CashCollection)
            .options(
                # One query instead of one extra round-trip per row for the workflow.
                joinedload(CashCollection.workflow),
                joinedload(CashCollection.claimed_by),
                joinedload(CashCollection.collected_by),
            )
            .where(
                or_(
                    CashCollection.status == STATUS_OPEN,
                    CashCollection.status == STATUS_CLAIMED,
                )
            )
            .order_by(CashCollection.created_at.asc())
        )
        rows = list(self.db.scalars(stmt).unique().all())
        if staff.role == ROLE_MANAGER:
            return rows
        # Employees see open + their own claimed
        return [
            r
            for r in rows
            if r.status == STATUS_OPEN
            or (r.status == STATUS_CLAIMED and r.claimed_by_id == staff.id)
        ]

    def list_collected(self, *, staff: StaffUser, limit: int = 50) -> list[CashCollection]:
        stmt = (
            select(CashCollection)
            .options(
                joinedload(CashCollection.workflow),
                joinedload(CashCollection.claimed_by),
                joinedload(CashCollection.collected_by),
            )
            .where(CashCollection.status == STATUS_COLLECTED)
            .order_by(CashCollection.collected_at.desc().nullslast(), CashCollection.id.desc())
            .limit(max(1, min(limit, 200)))
        )
        if staff.role != ROLE_MANAGER:
            stmt = stmt.where(CashCollection.collected_by_id == staff.id)
        return list(self.db.scalars(stmt).unique().all())

    def claim(self, collection_id: int, staff: StaffUser) -> CashCollection:
        row = self.db.get(CashCollection, collection_id)
        if not row or row.status == STATUS_CANCELLED:
            raise ValueError("Cash collection not found")
        if row.status == STATUS_COLLECTED:
            raise ValueError("Already collected")
        if row.status == STATUS_CLAIMED and row.claimed_by_id != staff.id:
            raise ValueError("Already claimed by another employee")
        if not self._collection_details_ready(row):
            raise ValueError(
                "Customer must complete the details form and accept terms before this case can be claimed"
            )
        if row.status == STATUS_OPEN:
            row.status = STATUS_CLAIMED
            row.claimed_by_id = staff.id
            row.claimed_at = datetime.now(timezone.utc)
            self.db.commit()
            self.db.refresh(row)
        return row

    def link_payment_session(self, row: CashCollection, session_id: int) -> CashCollection:
        row.payment_session_id = session_id
        self.db.commit()
        self.db.refresh(row)
        return row

    def mark_details_ready(
        self,
        *,
        workflow_id: int,
        installment_number: int | None,
        payment_session_id: int | None,
        customer_name: str,
        customer_email: str,
        customer_phone: str,
    ) -> CashCollection | None:
        row: CashCollection | None = None
        if payment_session_id:
            row = self.db.scalar(
                select(CashCollection).where(
                    CashCollection.payment_session_id == payment_session_id
                )
            )
        if not row:
            number = installment_number or 1
            row = self.db.scalar(
                select(CashCollection).where(
                    CashCollection.workflow_id == workflow_id,
                    CashCollection.installment_number == number,
                )
            )
        if not row:
            # Fallback: any open/claimed cash case for this workflow
            row = self.db.scalar(
                select(CashCollection)
                .where(
                    CashCollection.workflow_id == workflow_id,
                    CashCollection.status.in_([STATUS_OPEN, STATUS_CLAIMED]),
                )
                .order_by(CashCollection.id.desc())
            )
        if not row or row.status == STATUS_COLLECTED:
            if not row:
                logger.warning(
                    "Cash details ready skipped — no collection for workflow=%s "
                    "installment=%s session=%s",
                    workflow_id,
                    installment_number,
                    payment_session_id,
                )
            return row
        row.customer_name = customer_name
        row.customer_email = customer_email
        row.customer_phone = customer_phone
        if payment_session_id:
            row.payment_session_id = payment_session_id
        if not row.details_ready_at:
            row.details_ready_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(row)
        logger.info(
            "Cash details ready | collection_id=%s workflow=%s session=%s",
            row.id,
            workflow_id,
            payment_session_id,
        )
        return row

    def _collection_details_ready(self, row: CashCollection) -> bool:
        if row.details_ready_at:
            return True
        # I2+ already filled details on I1 — inherit without another form visit.
        if self.inherit_details_from_prior_payment(row):
            return True
        if not row.payment_session_id:
            return False
        from app.models.payment_session import CHANNEL_CASH, SESSION_TERMS_ACCEPTED, PaymentSession

        session = self.db.get(PaymentSession, row.payment_session_id)
        if (
            session
            and (getattr(session, "channel", None) or "").strip().lower() == CHANNEL_CASH
            and session.status == SESSION_TERMS_ACCEPTED
        ):
            # Backfill if terms were accepted but flag was missed
            row.details_ready_at = datetime.now(timezone.utc)
            self.db.commit()
            return True
        return False

    def employee_balances(self, employee_id: int) -> dict[str, Decimal]:
        # Only physical cash adds to on-hand. POS desk payments are excluded.
        collected = self.db.scalar(
            select(func.coalesce(func.sum(CashCollection.collected_amount), 0)).where(
                CashCollection.collected_by_id == employee_id,
                CashCollection.status == STATUS_COLLECTED,
                CashCollection.collect_method == COLLECT_METHOD_CASH,
            )
        ) or Decimal("0.00")
        deposited = self.db.scalar(
            select(func.coalesce(func.sum(CashDeposit.amount), 0)).where(
                CashDeposit.employee_id == employee_id
            )
        ) or Decimal("0.00")
        collected = Decimal(collected).quantize(Decimal("0.01"))
        deposited = Decimal(deposited).quantize(Decimal("0.01"))
        on_hand = max(collected - deposited, Decimal("0.00"))
        return {
            "collected": collected,
            "deposited": deposited,
            "on_hand": on_hand,
            "left_to_deposit": on_hand,
        }

    def record_deposit(
        self,
        *,
        employee_id: int,
        amount: Decimal,
        note: str | None,
        recorded_by: StaffUser,
    ) -> CashDeposit:
        amount = Decimal(amount).quantize(Decimal("0.01"))
        if amount <= 0:
            raise ValueError("Deposit amount must be positive")
        employee = self.db.get(StaffUser, employee_id)
        if not employee or not employee.is_active:
            raise ValueError("Employee not found")
        if recorded_by.role not in (ROLE_MANAGER, ROLE_ADMIN) and recorded_by.id != employee_id:
            raise ValueError("Employees can only deposit their own cash")
        balances = self.employee_balances(employee_id)
        if amount > balances["on_hand"]:
            raise ValueError(
                f"Deposit {amount} exceeds cash on hand {balances['on_hand']}"
            )
        row = CashDeposit(
            employee_id=employee_id,
            amount=amount,
            currency=self.settings.default_currency,
            note=(note or "").strip() or None,
            recorded_by_id=recorded_by.id,
            deposited_at=datetime.now(timezone.utc),
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def create_employee(self, *, email: str, name: str, password: str | None = None) -> StaffUser:
        """No password means the person signs in with Google only (a random one is stored)."""
        email = email.strip().lower()
        if not email or not name.strip():
            raise ValueError("Email and name are required")
        password = password or secrets.token_urlsafe(32)
        existing = self.db.scalar(select(StaffUser).where(StaffUser.email == email))
        if existing:
            raise ValueError("An account with this email already exists")
        user = StaffUser(
            email=email,
            name=name.strip(),
            password_hash=hash_password(password),
            role=ROLE_EMPLOYEE,
            is_active=True,
        )
        self.db.add(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def employee_balances_bulk(
        self, employee_ids: list[int]
    ) -> dict[int, dict[str, Decimal]]:
        """Same numbers as employee_balances, in two grouped queries for all staff."""
        zero = Decimal("0.00")
        out: dict[int, dict[str, Decimal]] = {
            emp_id: {
                "collected": zero,
                "deposited": zero,
                "on_hand": zero,
                "left_to_deposit": zero,
            }
            for emp_id in employee_ids
        }
        if not employee_ids:
            return out
        collected_rows = self.db.execute(
            select(
                CashCollection.collected_by_id,
                func.coalesce(func.sum(CashCollection.collected_amount), 0),
            )
            .where(
                CashCollection.collected_by_id.in_(employee_ids),
                CashCollection.status == STATUS_COLLECTED,
                CashCollection.collect_method == COLLECT_METHOD_CASH,
            )
            .group_by(CashCollection.collected_by_id)
        ).all()
        deposited_rows = self.db.execute(
            select(CashDeposit.employee_id, func.coalesce(func.sum(CashDeposit.amount), 0))
            .where(CashDeposit.employee_id.in_(employee_ids))
            .group_by(CashDeposit.employee_id)
        ).all()
        collected_by_id = {int(r[0]): Decimal(r[1] or 0) for r in collected_rows if r[0]}
        deposited_by_id = {int(r[0]): Decimal(r[1] or 0) for r in deposited_rows if r[0]}
        for emp_id in employee_ids:
            collected = collected_by_id.get(emp_id, zero).quantize(Decimal("0.01"))
            deposited = deposited_by_id.get(emp_id, zero).quantize(Decimal("0.01"))
            on_hand = max(collected - deposited, zero)
            out[emp_id] = {
                "collected": collected,
                "deposited": deposited,
                "on_hand": on_hand,
                "left_to_deposit": on_hand,
            }
        return out

    def list_employees(self) -> list[dict[str, Any]]:
        users = list(
            self.db.scalars(
                select(StaffUser)
                .where(StaffUser.role == ROLE_EMPLOYEE)
                .order_by(StaffUser.name.asc())
            ).all()
        )
        balances = self.employee_balances_bulk([u.id for u in users])
        out: list[dict[str, Any]] = []
        for user in users:
            bal = balances[user.id]
            out.append(
                {
                    "id": user.id,
                    "email": user.email,
                    "name": user.name,
                    "is_active": user.is_active,
                    "on_hand": str(bal["on_hand"]),
                    "deposited": str(bal["deposited"]),
                    "left_to_deposit": str(bal["left_to_deposit"]),
                    "collected": str(bal["collected"]),
                }
            )
        return out

    def patch_employee(
        self,
        employee_id: int,
        *,
        is_active: bool | None = None,
        password: str | None = None,
        name: str | None = None,
    ) -> StaffUser:
        user = self.db.get(StaffUser, employee_id)
        if not user or user.role != ROLE_EMPLOYEE:
            raise ValueError("Employee not found")
        if is_active is not None:
            user.is_active = is_active
        if password:
            user.password_hash = hash_password(password)
        if name is not None and name.strip():
            user.name = name.strip()
        self.db.commit()
        self.db.refresh(user)
        return user

    def collection_to_dict(self, row: CashCollection) -> dict[str, Any]:
        workflow = row.workflow or self.db.get(CustomerWorkflow, row.workflow_id)
        total = workflow.total_amount if workflow else Decimal("0.00")
        paid = workflow.amount_paid if workflow else Decimal("0.00")
        remaining = workflow.remaining_balance if workflow else Decimal("0.00")
        return {
            "id": row.id,
            "workflow_id": row.workflow_id,
            "bitrix_lead_id": row.bitrix_lead_id,
            "installment_number": row.installment_number,
            "course_title": row.course_title,
            "customer_name": row.customer_name,
            "customer_email": row.customer_email,
            "customer_phone": row.customer_phone,
            "due_amount": str(row.due_amount),
            "collected_amount": str(row.collected_amount),
            "currency": row.currency,
            "status": row.status,
            "claimed_by_id": row.claimed_by_id,
            "claimed_by_name": row.claimed_by.name if row.claimed_by else None,
            "collected_by_id": row.collected_by_id,
            "collected_by_name": row.collected_by.name if row.collected_by else None,
            "claimed_at": row.claimed_at.isoformat() if row.claimed_at else None,
            "collected_at": row.collected_at.isoformat() if row.collected_at else None,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "course_total": str(total),
            "amount_paid": str(paid),
            "remaining_balance": str(remaining),
            "is_collected": row.status == STATUS_COLLECTED,
            "details_ready": self._collection_details_ready(row),
            "details_ready_at": row.details_ready_at.isoformat() if row.details_ready_at else None,
            "payment_session_id": row.payment_session_id,
            "pos_transaction_id": row.pos_transaction_id,
            "pos_check_status": row.pos_check_status,
            "pos_check_note": row.pos_check_note,
            "has_proof": bool(row.proof_path),
            "proof_original_name": row.proof_original_name,
            "proof_content_type": row.proof_content_type,
            "proof_url": (
                f"/api/staff/cash/{row.id}/proof" if row.proof_path else None
            ),
            "collect_method": row.collect_method or COLLECT_METHOD_CASH,
        }

    def dashboard(self) -> dict[str, Any]:
        employees = list(
            self.db.scalars(select(StaffUser).where(StaffUser.role == ROLE_EMPLOYEE)).all()
        )
        total_on_hand = Decimal("0.00")
        total_deposited = Decimal("0.00")
        balances = self.employee_balances_bulk([e.id for e in employees])
        for emp in employees:
            bal = balances[emp.id]
            total_on_hand += bal["on_hand"]
            total_deposited += bal["deposited"]

        pending = self.db.scalar(
            select(func.count()).select_from(CashCollection).where(
                CashCollection.status.in_([STATUS_OPEN, STATUS_CLAIMED])
            )
        ) or 0

        cash_collected = self.db.scalar(
            select(func.coalesce(func.sum(PaymentTransaction.amount), 0)).where(
                PaymentTransaction.source_type == COLLECT_METHOD_CASH
            )
        ) or Decimal("0.00")
        pos_collected = self.db.scalar(
            select(func.coalesce(func.sum(PaymentTransaction.amount), 0)).where(
                PaymentTransaction.source_type == COLLECT_METHOD_POS
            )
        ) or Decimal("0.00")
        online_collected = self.db.scalar(
            select(func.coalesce(func.sum(PaymentTransaction.amount), 0)).where(
                or_(
                    PaymentTransaction.source_type.is_(None),
                    ~PaymentTransaction.source_type.in_(
                        [COLLECT_METHOD_CASH, COLLECT_METHOD_POS]
                    ),
                )
            )
        ) or Decimal("0.00")

        collectors = self.collection_totals_by_staff(balances)
        return {
            "cash_on_hand": str(Decimal(total_on_hand).quantize(Decimal("0.01"))),
            "total_deposited": str(Decimal(total_deposited).quantize(Decimal("0.01"))),
            "pending_collections": int(pending),
            "cash_collected": str(Decimal(cash_collected).quantize(Decimal("0.01"))),
            "pos_collected": str(Decimal(pos_collected).quantize(Decimal("0.01"))),
            "online_collected": str(Decimal(online_collected).quantize(Decimal("0.01"))),
            "employee_count": len(employees),
            "collectors": collectors,
        }

    def collection_totals_by_staff(
        self, balances: dict[int, dict[str, Decimal]] | None = None
    ) -> list[dict[str, Any]]:
        """Cash and POS each person has collected. On-hand is included when balances are passed."""
        rows = self.db.execute(
            select(
                CashCollection.collected_by_id,
                CashCollection.collect_method,
                func.coalesce(func.sum(CashCollection.collected_amount), 0),
                func.count(),
            )
            .where(
                CashCollection.status == STATUS_COLLECTED,
                CashCollection.collected_by_id.is_not(None),
            )
            .group_by(CashCollection.collected_by_id, CashCollection.collect_method)
        ).all()
        buckets: dict[int, dict[str, Any]] = {}
        for staff_id, method, amount, count in rows:
            if not staff_id:
                continue
            bucket = buckets.setdefault(
                int(staff_id),
                {
                    "cash_collected": Decimal("0.00"),
                    "pos_collected": Decimal("0.00"),
                    "cash_count": 0,
                    "pos_count": 0,
                },
            )
            amt = Decimal(amount or 0).quantize(Decimal("0.01"))
            if (method or COLLECT_METHOD_CASH) == COLLECT_METHOD_POS:
                bucket["pos_collected"] += amt
                bucket["pos_count"] += int(count or 0)
            else:
                bucket["cash_collected"] += amt
                bucket["cash_count"] += int(count or 0)

        staff_ids = set(buckets)
        if balances is not None:
            staff_ids.update(balances)
        if not staff_ids:
            return []
        users = {
            user.id: user
            for user in self.db.scalars(select(StaffUser).where(StaffUser.id.in_(staff_ids)))
        }
        out: list[dict[str, Any]] = []
        for staff_id in staff_ids:
            user = users.get(staff_id)
            bucket = buckets.get(staff_id) or {
                "cash_collected": Decimal("0.00"),
                "pos_collected": Decimal("0.00"),
                "cash_count": 0,
                "pos_count": 0,
            }
            item: dict[str, Any] = {
                "employee_id": staff_id,
                "name": user.name if user else "Unknown",
                "cash_collected": str(bucket["cash_collected"]),
                "pos_collected": str(bucket["pos_collected"]),
                "cash_count": bucket["cash_count"],
                "pos_count": bucket["pos_count"],
            }
            if balances is not None:
                bal = balances.get(staff_id) or {}
                item["on_hand"] = str(bal.get("on_hand", Decimal("0.00")))
            out.append(item)
        out.sort(
            key=lambda row: Decimal(row["cash_collected"]) + Decimal(row["pos_collected"]),
            reverse=True,
        )
        return out

    def collection_receipts(
        self,
        *,
        limit: int = 200,
        employee_id: int | None = None,
        method: str | None = None,
        q: str | None = None,
    ) -> list[dict[str, Any]]:
        """Each collected payment: who took it, from which customer, and how much."""
        stmt = (
            select(CashCollection)
            .options(joinedload(CashCollection.collected_by))
            .where(
                CashCollection.status == STATUS_COLLECTED,
                CashCollection.collected_by_id.is_not(None),
            )
        )
        if employee_id:
            stmt = stmt.where(CashCollection.collected_by_id == employee_id)
        chosen = (method or "").strip().lower()
        if chosen in {COLLECT_METHOD_CASH, COLLECT_METHOD_POS}:
            stmt = stmt.where(CashCollection.collect_method == chosen)
        term = (q or "").strip()
        if term:
            like = f"%{term}%"
            stmt = stmt.where(
                or_(
                    CashCollection.customer_name.ilike(like),
                    CashCollection.course_title.ilike(like),
                    CashCollection.collected_by.has(StaffUser.name.ilike(like)),
                )
            )
        stmt = stmt.order_by(
            CashCollection.collected_at.desc().nullslast(), CashCollection.id.desc()
        ).limit(max(1, min(limit, 500)))
        rows = list(self.db.scalars(stmt).unique().all())
        return [
            {
                "id": row.id,
                "employee_id": row.collected_by_id,
                "employee_name": row.collected_by.name if row.collected_by else "Unknown",
                "customer_name": row.customer_name or "Customer",
                "amount": str(row.collected_amount),
                "currency": row.currency or "AED",
                "collect_method": row.collect_method or COLLECT_METHOD_CASH,
                "collected_at": row.collected_at.isoformat() if row.collected_at else None,
                "course_title": row.course_title,
                "bitrix_lead_id": row.bitrix_lead_id,
                "installment_number": row.installment_number,
            }
            for row in rows
        ]

    def list_transactions(
        self,
        *,
        channel: str = "all",
        employee_id: int | None = None,
        q: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        sort_by: Literal[
            "paid_at", "amount", "customer_name", "channel", "course_title"
        ] = "paid_at",
        sort_dir: Literal["asc", "desc"] = "desc",
        limit: int = 2000,
    ) -> list[dict[str, Any]]:
        stmt = (
            select(PaymentTransaction)
            .options(joinedload(PaymentTransaction.workflow))
        )
        if channel == "cash":
            stmt = stmt.where(PaymentTransaction.source_type == COLLECT_METHOD_CASH)
        elif channel == "pos":
            stmt = stmt.where(PaymentTransaction.source_type == COLLECT_METHOD_POS)
        elif channel == "online":
            stmt = stmt.where(
                or_(
                    PaymentTransaction.source_type.is_(None),
                    ~PaymentTransaction.source_type.in_(
                        [COLLECT_METHOD_CASH, COLLECT_METHOD_POS]
                    ),
                )
            )
        if date_from is not None:
            start = datetime.combine(date_from, time.min, tzinfo=timezone.utc)
            stmt = stmt.where(PaymentTransaction.paid_at >= start)
        if date_to is not None:
            end = datetime.combine(date_to, time.max, tzinfo=timezone.utc)
            stmt = stmt.where(PaymentTransaction.paid_at <= end)

        # Prefer SQL order for paid_at/amount; other sorts applied after enrichment.
        if sort_by == "amount":
            order_col = PaymentTransaction.amount
        else:
            order_col = PaymentTransaction.paid_at
        stmt = stmt.order_by(order_col.asc() if sort_dir == "asc" else order_col.desc())
        stmt = stmt.limit(max(1, min(limit, 5000)))
        rows = list(self.db.scalars(stmt).unique().all())

        # Map desk txn → collector via CASH-{id} / POS-{id} (legacy: CASH-{id}-{hex})
        collection_ids: list[int] = []
        for txn in rows:
            prefix_ok = txn.transaction_id.startswith("CASH-") or txn.transaction_id.startswith(
                "POS-"
            )
            if txn.source_type in {COLLECT_METHOD_CASH, COLLECT_METHOD_POS} and prefix_ok:
                parts = txn.transaction_id.split("-")
                if len(parts) >= 2 and parts[1].isdigit():
                    collection_ids.append(int(parts[1]))
        collections_by_id: dict[int, CashCollection] = {}
        if collection_ids:
            for c in self.db.scalars(
                select(CashCollection)
                .options(joinedload(CashCollection.collected_by))
                .where(CashCollection.id.in_(collection_ids))
            ).unique():
                collections_by_id[c.id] = c

        out: list[dict[str, Any]] = []
        needle = (q or "").strip().lower()
        from app.models.finance_verification import STATUS_PENDING, FinanceVerification

        awaiting_approval_ids = set(
            self.db.scalars(
                select(FinanceVerification.payment_transaction_id).where(
                    FinanceVerification.status == STATUS_PENDING
                )
            )
        )
        for txn in rows:
            wf = txn.workflow
            if txn.source_type == COLLECT_METHOD_CASH:
                channel_label = "cash"
            elif txn.source_type == COLLECT_METHOD_POS:
                channel_label = "pos"
            else:
                channel_label = "online"
            employee_name = None
            employee_email = None
            emp_id = None
            collection_id = None
            prefix_ok = txn.transaction_id.startswith("CASH-") or txn.transaction_id.startswith(
                "POS-"
            )
            if txn.source_type in {COLLECT_METHOD_CASH, COLLECT_METHOD_POS} and prefix_ok:
                parts = txn.transaction_id.split("-")
                if len(parts) >= 2 and parts[1].isdigit():
                    collection_id = int(parts[1])
                    col = collections_by_id.get(collection_id)
                    if col and col.collected_by:
                        employee_name = col.collected_by.name
                        employee_email = col.collected_by.email
                        emp_id = col.collected_by_id
            if employee_id is not None and emp_id != employee_id:
                continue
            course = course_title_from_workflow(wf) if wf else None
            customer = (wf.customer_name if wf else None) or ""
            if needle:
                hay = " ".join(
                    [
                        customer,
                        wf.customer_email or "" if wf else "",
                        course or "",
                        str(wf.bitrix_lead_id if wf else ""),
                        employee_name or "",
                        txn.transaction_id or "",
                        txn.paymob_order_id or "",
                        txn.merchant_order_id or "",
                    ]
                ).lower()
                if needle not in hay:
                    continue
            out.append(
                {
                    "id": txn.id,
                    "transaction_id": txn.transaction_id,
                    "paymob_order_id": txn.paymob_order_id,
                    "workflow_id": wf.id if wf else None,
                    "channel": channel_label,
                    "amount": str(txn.amount),
                    "currency": txn.currency,
                    "paid_at": txn.paid_at.isoformat() if txn.paid_at else None,
                    "bitrix_lead_id": wf.bitrix_lead_id if wf else None,
                    "customer_name": wf.customer_name if wf else None,
                    "customer_email": wf.customer_email if wf else None,
                    "course_title": course,
                    "course_total": str(wf.total_amount) if wf else None,
                    "amount_paid": str(wf.amount_paid) if wf else None,
                    "remaining_balance": str(wf.remaining_balance) if wf else None,
                    "employee_id": emp_id,
                    "employee_name": employee_name,
                    "employee_email": employee_email,
                    "collection_id": collection_id,
                    "zoho_invoice_id": wf.zoho_invoice_id if wf else None,
                    "invoice_synced": bool(wf and wf.zoho_invoice_id),
                    "awaiting_approval": txn.id in awaiting_approval_ids,
                    "follow_up": {
                        "state": txn.post_state or "",
                        "problems": list(txn.post_problems or []),
                    },
                }
            )

        reverse = sort_dir == "desc"

        def sort_key(item: dict[str, Any]) -> Any:
            if sort_by == "amount":
                try:
                    return Decimal(str(item.get("amount") or "0"))
                except Exception:
                    return Decimal("0")
            if sort_by == "customer_name":
                return (item.get("customer_name") or "").lower()
            if sort_by == "channel":
                return item.get("channel") or ""
            if sort_by == "course_title":
                return (item.get("course_title") or "").lower()
            return item.get("paid_at") or ""

        if sort_by in {"customer_name", "channel", "course_title"} or (
            sort_by in {"paid_at", "amount"} and needle
        ):
            out.sort(key=sort_key, reverse=reverse)
        return out

    def list_deposits(
        self,
        *,
        employee_id: int | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        sort_by: Literal["deposited_at", "amount", "employee_name"] = "deposited_at",
        sort_dir: Literal["asc", "desc"] = "desc",
        limit: int = 2000,
    ) -> list[CashDeposit]:
        stmt = select(CashDeposit).options(
            joinedload(CashDeposit.employee), joinedload(CashDeposit.recorded_by)
        )
        if employee_id is not None:
            stmt = stmt.where(CashDeposit.employee_id == employee_id)
        if date_from is not None:
            start = datetime.combine(date_from, time.min, tzinfo=timezone.utc)
            stmt = stmt.where(CashDeposit.deposited_at >= start)
        if date_to is not None:
            end = datetime.combine(date_to, time.max, tzinfo=timezone.utc)
            stmt = stmt.where(CashDeposit.deposited_at <= end)

        if sort_by == "amount":
            order_col = CashDeposit.amount
        else:
            order_col = CashDeposit.deposited_at
        stmt = stmt.order_by(order_col.asc() if sort_dir == "asc" else order_col.desc())
        stmt = stmt.limit(max(1, min(limit, 5000)))
        rows = list(self.db.scalars(stmt).unique().all())

        if sort_by == "employee_name":
            reverse = sort_dir == "desc"
            rows.sort(
                key=lambda r: ((r.employee.name if r.employee else "") or "").lower(),
                reverse=reverse,
            )
        return rows

    @staticmethod
    def new_cash_transaction_id(collection_id: int) -> str:
        # Deterministic: unique key blocks double-collect even if status check races.
        return f"CASH-{collection_id}"

    @staticmethod
    def new_pos_transaction_id(collection_id: int) -> str:
        return f"POS-{collection_id}"
