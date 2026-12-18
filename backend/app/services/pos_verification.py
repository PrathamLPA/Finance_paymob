"""Check a POS slip's transaction number with Paymob: was this amount really received?"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models.app_setting import KEY_POS_VERIFICATION_MODE, AppSetting
from app.models.cash_collection import CashCollection
from app.models.staff_user import StaffUser

MODES = ("off", "warn", "block")


@dataclass
class PosCheck:
    status: str  # verified, empty, already_used, not_found, unavailable, not_paid, refunded, amount_mismatch
    message: str
    amount: str | None = None  # what Paymob shows

    @property
    def ok(self) -> bool:
        return self.status == "verified"


def get_mode(db: Session, settings: Settings | None = None) -> str:
    row = db.get(AppSetting, KEY_POS_VERIFICATION_MODE)
    value = (row.value if row is not None else (settings or get_settings()).pos_verification_mode) or ""
    value = value.strip().lower()
    return value if value in MODES else "warn"


def set_mode(db: Session, mode: str, staff: StaffUser) -> str:
    if mode not in MODES:
        raise ValueError("Mode must be off, warn or block")
    row = db.get(AppSetting, KEY_POS_VERIFICATION_MODE)
    if row is None:
        row = AppSetting(key=KEY_POS_VERIFICATION_MODE, value="")
        db.add(row)
    row.value = mode
    row.updated_by_id = staff.id
    row.updated_at = datetime.now(timezone.utc)
    db.commit()
    return mode


def _amount(data: dict[str, Any]) -> Decimal | None:
    try:
        return (Decimal(str(data["amount_cents"])) / 100).quantize(Decimal("0.01"))
    except (KeyError, ArithmeticError, ValueError):
        return None


async def check_pos_transaction(
    db: Session,
    paymob: Any,
    row: CashCollection,
    transaction_id: str | None,
    amount: Decimal | None = None,
) -> PosCheck:
    """`amount` is what is being collected now; it defaults to the amount due."""
    number = str(transaction_id or "").strip()
    if not number:
        return PosCheck("empty", "Enter the transaction number from the POS slip.")

    used = db.scalar(
        select(CashCollection.id).where(
            CashCollection.pos_transaction_id == number, CashCollection.id != row.id
        ).limit(1)
    )
    if used is not None:
        return PosCheck("already_used", "This number was already used for another collection.")

    state, data = await paymob.lookup_transaction(number)
    if state == "unavailable":
        return PosCheck("unavailable", "Could not check with Paymob right now. Try again in a moment.")
    if state != "ok" or not data:
        return PosCheck(
            "not_found",
            "Paymob has no payment with this number. Check the number again, or the payment was not received.",
        )

    paid = _amount(data)
    shown = f"{paid:.2f}" if paid is not None else None
    if data.get("is_refunded") or data.get("is_voided"):
        return PosCheck("refunded", "This payment was refunded or cancelled in Paymob.", shown)
    if not data.get("success") or data.get("pending"):
        return PosCheck(
            "not_paid",
            "Paymob shows this payment as not completed (declined or still pending). The money may not have been received.",
            shown,
        )
    due = Decimal(str(amount if amount is not None else row.due_amount)).quantize(Decimal("0.01"))
    currency = str(data.get("currency") or row.currency or "").upper()
    if paid is None or abs(paid - due) > Decimal("0.01") or (
        currency and row.currency and currency != str(row.currency).upper()
    ):
        return PosCheck(
            "amount_mismatch",
            f"Paymob shows {shown or '?'} {currency} for this number, but you are collecting {due:.2f} "
            f"{row.currency}. Check the number or the amount.",
            shown,
        )
    return PosCheck("verified", f"Paymob confirms this payment: {paid:.2f} {currency} received.", shown)
