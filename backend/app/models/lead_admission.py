"""Admission details per course on a Bitrix lead, and what the app knows about each lead."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from decimal import Decimal

from sqlalchemy import JSON, Boolean, DateTime, Integer, Numeric, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base


class LeadAdmission(Base):
    """One course on one lead. The key is lead + product, never the product row ID,
    because Bitrix gives rows new IDs when the products are saved again."""

    __tablename__ = "lead_admissions"
    __table_args__ = (UniqueConstraint("lead_id", "product_key", name="uq_lead_admission"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(Integer, index=True)
    # "p:<catalog id>" or, for a free-text row, "n:<lower-case name>".
    product_key: Mapped[str] = mapped_column(String(300))
    product_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Kept as well as the ID: catalog IDs have been reused for another course before.
    product_name: Mapped[str] = mapped_column(String(500), default="")
    values: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    complete: Mapped[bool] = mapped_column(Boolean, default=False)
    # The course was taken off the lead; its details are kept.
    removed: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_by_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    updated_by_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("(CURRENT_TIMESTAMP)")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("(CURRENT_TIMESTAMP)")
    )


class LeadAdmissionState(Base):
    """Per lead: the last product list seen, the Deal Won hold, and the last prompt."""

    __tablename__ = "lead_admission_states"

    lead_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Sorted product keys, joined; a change means the products were saved with a change.
    products_sig: Mapped[str] = mapped_column(String(4000), default="")
    last_prompt_sig: Mapped[str] = mapped_column(String(4000), default="")
    last_prompt_user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_prompt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Last value written to the lead's "Admission details" field (only written on change).
    status_text: Mapped[str] = mapped_column(String(255), default="")
    # held -> the payment follow-up stopped before Deal Won; released -> it went on.
    hold_status: Mapped[str] = mapped_column(String(20), default="")
    held_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    released_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("(CURRENT_TIMESTAMP)")
    )


class LeadBoughtCourse(Base):
    """One course the customer bought on this lead, typed in the Admissions form. The
    amount is what they pay for it, tax included. The lead's own Products are what they
    enquired about and are never changed from here."""

    __tablename__ = "lead_bought_courses"
    __table_args__ = (UniqueConstraint("lead_id", "product_id", name="uq_lead_bought_course"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(Integer, index=True)
    # The catalog ID written on product rows (the offer, for a course with variations).
    product_id: Mapped[int] = mapped_column(Integer)
    # The catalog course itself (the offer's parent): what enquired and bought match on.
    family_id: Mapped[int] = mapped_column(Integer)
    product_name: Mapped[str] = mapped_column(String(500), default="")
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    tax_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("5"))
    position: Mapped[int] = mapped_column(Integer, default=0)
    updated_by_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("(CURRENT_TIMESTAMP)")
    )
