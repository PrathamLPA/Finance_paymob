"""Customer workflow model — central entity per customer journey."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Optional

from sqlalchemy import JSON, Boolean, DateTime, Integer, Numeric, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.data_mode import current_data_mode
from app.db.session import Base

if TYPE_CHECKING:
    from app.models.payment_session import PaymentSession
    from app.models.payment_transaction import PaymentTransaction
    from app.models.price_approval import PriceApproval
    from app.models.workflow_installment import WorkflowInstallment

MINIMUM_PAYMENT = Decimal("1.00")

STATUS_PENDING = "pending"
STATUS_PARTIAL = "partial"
STATUS_THRESHOLD_MET = "threshold_met"
STATUS_PAID = "paid"


class CustomerWorkflow(Base):
    __tablename__ = "customer_workflows"

    id: Mapped[int] = mapped_column(primary_key=True)
    data_mode: Mapped[str] = mapped_column(
        String(10), default=current_data_mode, server_default="test", index=True
    )
    bitrix_lead_id: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    bitrix_lead_stage_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    bitrix_lead_payload: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    lead_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    sales_deal_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    finance_deal_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    # First B2C Ops card (compat); full list is b2c_deal_ids (one per course unit).
    b2c_deal_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    b2c_deal_ids: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    bitrix_estimate_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    # Fingerprint of the last price-gate comment, so re-running the stage does not
    # post an identical comment (which would retrigger the Bitrix update webhook).
    last_gate_comment_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Same idea for Paymob checkout failures (invalid email, etc.) — one alert per email.
    last_paymob_failure_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    customer_email: Mapped[Optional[str]] = mapped_column(String(320), nullable=True)
    customer_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    customer_phone: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0.00"))
    amount_paid: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0.00"))
    currency: Mapped[str] = mapped_column(String(10), default="AED")
    zoho_invoice_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    zoho_customer_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    payment_status: Mapped[str] = mapped_column(String(50), default=STATUS_PENDING)
    threshold_met_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reminders_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_reminder_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reminder_count: Mapped[int] = mapped_column(Integer, default=0)
    # Installment numbers already emailed on their due date, e.g. {"2": "2026-08-24"}
    installment_notices_sent: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # Exact estimate breakdown frozen at first payment-link creation.
    pricing_snapshot: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    first_payment_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("(CURRENT_TIMESTAMP)"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("(CURRENT_TIMESTAMP)"),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    payment_sessions: Mapped[list[PaymentSession]] = relationship(
        back_populates="workflow", cascade="all, delete-orphan"
    )
    transactions: Mapped[list[PaymentTransaction]] = relationship(
        back_populates="workflow", cascade="all, delete-orphan"
    )
    price_approvals: Mapped[list[PriceApproval]] = relationship(
        back_populates="workflow", cascade="all, delete-orphan"
    )
    installments: Mapped[list[WorkflowInstallment]] = relationship(
        back_populates="workflow",
        cascade="all, delete-orphan",
        order_by="WorkflowInstallment.installment_number",
    )
    # Cards the app made itself for this lead (one Sales and Ops card per course, etc.).
    cards: Mapped[list["WorkflowCard"]] = relationship(
        cascade="all, delete-orphan", passive_deletes=True, order_by="WorkflowCard.id"
    )

    @property
    def remaining_balance(self) -> Decimal:
        return max(self.total_amount - self.amount_paid, Decimal("0.00"))

    def related_bitrix_deal_ids(self) -> list[int]:
        """Sales + Finance + all B2C Ops cards (deduped, order preserved)."""
        ordered: list[int] = []
        seen: set[int] = set()
        candidates: list[int | None] = [self.sales_deal_id, self.finance_deal_id]
        if self.b2c_deal_ids:
            for raw in self.b2c_deal_ids:
                try:
                    candidates.append(int(raw))
                except (TypeError, ValueError):
                    continue
        candidates.append(self.b2c_deal_id)
        # Every card of the order, except the AM card (bitrix-cleanup keeps it clean) and
        # Current Revenue cards (each records one payment; the robots make one per instalment).
        for card in self.cards or []:
            if card.kind not in ("am", "current_revenue"):
                candidates.append(card.bitrix_deal_id)
        for raw in candidates:
            if not raw:
                continue
            try:
                deal_id = int(raw)
            except (TypeError, ValueError):
                continue
            if deal_id in seen:
                continue
            seen.add(deal_id)
            ordered.append(deal_id)
        return ordered

    def deal_share(self, deal_id: int) -> Decimal:
        """Part of the order a card stands for: a course's Sales or Ops card shows its own
        share (course price / all course prices); every other card shows the whole order."""
        # "sales_main" is the Sales card of a split order's parent lead: it carries the
        # whole order (it drives Finance and the instalment webhooks) but counts as one
        # course when the shares are worked out.
        per_course = [
            c for c in self.cards or [] if c.kind in ("sales", "sales_main") and c.amount is not None
        ]
        total = sum((Decimal(c.amount) for c in per_course), Decimal("0"))
        for card in self.cards or []:
            if card.bitrix_deal_id == int(deal_id) and card.kind in ("sales", "ops"):
                if total > 0 and card.amount is not None:
                    return Decimal(card.amount) / total
        return Decimal("1")

    @property
    def is_first_payment_pending(self) -> bool:
        return self.first_payment_at is None

    def payment_percentage(self) -> Decimal:
        if self.total_amount <= 0:
            return Decimal("0.00")
        pct = (self.amount_paid / self.total_amount) * Decimal("100")
        return pct.quantize(Decimal("0.01"))

    def meets_required_percent(self, required_percent: float) -> bool:
        return self.payment_percentage() >= Decimal(str(required_percent))

    def minimum_due(self, required_percent: float) -> Decimal:
        """Smallest amount this customer may pay now to keep the workflow valid."""
        remaining = self.remaining_balance
        if remaining <= 0:
            return Decimal("0.00")
        required_total = (
            self.total_amount * Decimal(str(required_percent)) / Decimal("100")
        ).quantize(Decimal("0.01"))
        shortfall = required_total - self.amount_paid
        if shortfall < MINIMUM_PAYMENT:
            shortfall = MINIMUM_PAYMENT
        return min(shortfall, remaining)

    def derive_payment_status(self, required_percent: float) -> str:
        if self.total_amount > 0 and self.amount_paid >= self.total_amount:
            return STATUS_PAID
        if self.meets_required_percent(required_percent):
            return STATUS_THRESHOLD_MET
        if self.amount_paid > 0:
            return STATUS_PARTIAL
        return STATUS_PENDING


from app.models.workflow_card import WorkflowCard  # noqa: E402  (resolves `cards`)
