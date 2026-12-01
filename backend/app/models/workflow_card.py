"""Every Bitrix card the app made for one paid lead (one row per card).

`card_key` is also written into a deal field on the card itself, so a card created just
before a crash is found again in Bitrix and never made twice.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Integer, Numeric, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base

KIND_SALES = "sales"
KIND_OPS = "ops"
KIND_FINANCE = "finance"
KIND_BALANCE_DUE = "balance_due"
KIND_CURRENT_REVENUE = "current_revenue"
KIND_GENERAL = "general"
# The student's Account Management card, made only when they have none yet.
KIND_AM = "am"


class WorkflowCard(Base):
    __tablename__ = "workflow_cards"

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_id: Mapped[int] = mapped_column(
        ForeignKey("customer_workflows.id", ondelete="CASCADE"), index=True
    )
    lead_id: Mapped[int] = mapped_column(Integer, index=True)
    # "LP-<lead>-<kind>-<n>", unique across the app and stored on the Bitrix card.
    card_key: Mapped[str] = mapped_column(String(80), unique=True)
    kind: Mapped[str] = mapped_column(String(20))
    # Per-course cards (Sales, Ops) name their course; whole-order cards leave it empty.
    course_key: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    course_name: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    category_id: Mapped[str] = mapped_column(String(10))
    bitrix_deal_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("(CURRENT_TIMESTAMP)")
    )
