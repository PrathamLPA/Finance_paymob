"""Password hashing and JWT helpers for Cash Desk staff."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models.staff_user import ROLE_MANAGER, StaffUser

logger = logging.getLogger(__name__)
_PBKDF2_ROUNDS = 120_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), _PBKDF2_ROUNDS
    ).hex()
    return f"pbkdf2_sha256${_PBKDF2_ROUNDS}${salt}${digest}"


def verify_password(password: str, password_hash: str) -> bool:
    try:
        algo, rounds_s, salt, digest = password_hash.split("$", 3)
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    try:
        rounds = int(rounds_s)
    except ValueError:
        return False
    candidate = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), rounds
    ).hex()
    return hmac.compare_digest(candidate, digest)


def create_access_token(user: StaffUser, settings: Settings | None = None) -> str:
    settings = settings or get_settings()
    secret = (settings.staff_jwt_secret or "").strip()
    if not secret:
        raise RuntimeError("STAFF_JWT_SECRET is not configured")
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user.id),
        "email": user.email,
        "role": user.role,
        "iat": now,
        "exp": now + timedelta(hours=max(1, settings.staff_jwt_ttl_hours)),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def decode_access_token(token: str, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    secret = (settings.staff_jwt_secret or "").strip()
    if not secret:
        raise RuntimeError("STAFF_JWT_SECRET is not configured")
    return jwt.decode(token, secret, algorithms=["HS256"])


def authenticate_staff(db: Session, email: str, password: str) -> StaffUser | None:
    user = db.scalar(select(StaffUser).where(StaffUser.email == email.strip().lower()))
    if not user or not user.is_active:
        return None
    if not verify_password(password, user.password_hash):
        return None
    return user


def sync_bootstrap_manager_credentials(db: Session, settings: Settings | None = None) -> StaffUser | None:
    """Ensure bootstrap manager exists and password matches env (safe for redeploy password reset)."""
    settings = settings or get_settings()
    email = (settings.staff_bootstrap_manager_email or "").strip().lower()
    password = settings.staff_bootstrap_manager_password or ""
    name = (settings.staff_bootstrap_manager_name or "Cash Desk Manager").strip()
    if not email or not password:
        return None

    user = db.scalar(select(StaffUser).where(StaffUser.email == email))
    if user:
        user.role = ROLE_MANAGER
        user.is_active = True
        user.password_hash = hash_password(password)
        if name:
            user.name = name
        db.commit()
        db.refresh(user)
        return user

    user = StaffUser(
        email=email,
        name=name,
        password_hash=hash_password(password),
        role=ROLE_MANAGER,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def bootstrap_manager_if_needed(db: Session, settings: Settings | None = None) -> StaffUser | None:
    """Create or refresh the bootstrap manager from env."""
    return sync_bootstrap_manager_credentials(db, settings)


def sync_bootstrap_admin_credentials(db: Session, settings: Settings | None = None) -> StaffUser | None:
    """Create or refresh the developer administrator. Does not replace the cash-desk manager."""
    from app.models.staff_user import ROLE_ADMIN

    settings = settings or get_settings()
    email = (settings.developer_admin_email or "").strip().lower()
    password = settings.developer_admin_password or ""
    name = (settings.developer_admin_name or "Developer Admin").strip()
    manager_email = (settings.staff_bootstrap_manager_email or "").strip().lower()
    if not email or not password:
        return None
    if manager_email and email == manager_email:
        logger.warning(
            "DEVELOPER_ADMIN_EMAIL matches the cash-desk manager; admin account was not changed"
        )
        return None
    user = db.scalar(select(StaffUser).where(StaffUser.email == email))
    if user:
        user.role = ROLE_ADMIN
        user.is_active = True
        user.password_hash = hash_password(password)
        if name:
            user.name = name
        db.commit()
        db.refresh(user)
        return user
    user = StaffUser(
        email=email,
        name=name,
        password_hash=hash_password(password),
        role=ROLE_ADMIN,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def staff_history_count(db: Session, user_id: int) -> int:
    """How many records (collections, deposits, transfers, approvals...) point at this person.

    Counted across every table that references staff_users, in every data mode, so a
    person with any history is never removed (that would break the records).
    """
    from sqlalchemy import func

    import app.models  # noqa: F401  (make sure every model is registered)
    from app.db.session import Base

    total = 0
    for table in Base.metadata.sorted_tables:
        for fk in table.foreign_keys:
            if fk.column.table.name == StaffUser.__tablename__ and fk.column.name == "id":
                total += db.execute(
                    select(func.count()).select_from(table).where(fk.parent == user_id)
                ).scalar_one()
    return int(total)


def delete_staff_user(db: Session, user: StaffUser) -> None:
    """Delete an account that was never used. Anyone with history must be deactivated instead."""
    if staff_history_count(db, user.id):
        raise ValueError(
            f"{user.name} has payment or approval history, so the account cannot be deleted. "
            "Deactivate it instead: they can no longer sign in and the records stay."
        )
    db.delete(user)
    db.commit()
