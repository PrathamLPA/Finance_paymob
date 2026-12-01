"""A paid lead split into one lead per course: the parent keeps the first course and every
other course becomes a "Cross-sell" lead. One row per cross-sell lead.

The course rows are saved when the split is planned, so a retry after the parent's
products were already trimmed still knows which courses belong to which new lead.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, Numeric, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base


class LeadSplit(Base):
    __tablename__ = "lead_splits"

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_id: Mapped[int] = mapped_column(
        ForeignKey("customer_workflows.id", ondelete="CASCADE"), index=True
    )
    parent_lead_id: Mapped[int] = mapped_column(Integer, index=True)
    # "LP-<parent>-xs-<n>", unique, also written on the new lead in Bitrix.
    split_key: Mapped[str] = mapped_column(String(80), unique=True)
    course_key: Mapped[str] = mapped_column(String(300))
    course_name: Mapped[str] = mapped_column(String(500))
    rows: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    child_lead_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    # Parent timeline comments copied onto the new lead (so a retry does not copy twice).
    comments_copied: Mapped[bool] = mapped_column(default=False)
    triggered: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("(CURRENT_TIMESTAMP)")
    )
