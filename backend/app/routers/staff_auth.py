"""Cash Desk staff authentication APIs."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.session import get_db
from app.deps.staff import STAFF_COOKIE, get_current_staff
from app.models.staff_user import StaffUser
from app.services.staff_auth import authenticate_staff, create_access_token

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/staff", tags=["staff"])


class LoginBody(BaseModel):
    email: str = Field(min_length=3)
    password: str = Field(min_length=1)


def _user_public(user: StaffUser) -> dict[str, Any]:
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "role": user.role,
        "is_active": user.is_active,
    }


@router.post("/login")
def staff_login(
    body: LoginBody,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.services import login_throttle

    email = body.email.strip().lower()
    # Behind Railway's proxy the real address is the first X-Forwarded-For entry.
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    address = forwarded or (request.client.host if request.client else "unknown")
    locked_for = login_throttle.seconds_locked(email, address)
    if locked_for:
        logger.warning("Staff login blocked email=%s ip=%s locked_for=%ss", email, address, locked_for)
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed sign-in attempts. Try again in {max(1, locked_for // 60)} minutes.",
            headers={"Retry-After": str(locked_for)},
        )
    logger.info("Staff login attempt email=%s", email)
    user = authenticate_staff(db, email, body.password)
    if not user:
        login_throttle.record_failure(email, address)
        logger.warning("Staff login failed email=%s reason=invalid_credentials", email)
        raise HTTPException(
            status_code=401,
            detail="Invalid email or password.",
        )
    result = _start_session(user, response)
    login_throttle.record_success(email)
    logger.info("Staff login ok email=%s role=%s user_id=%s", user.email, user.role, user.id)
    return result


def _start_session(user: StaffUser, response: Response) -> dict[str, Any]:
    try:
        token = create_access_token(user)
    except RuntimeError as exc:
        logger.exception("Staff login failed email=%s reason=jwt_not_configured", user.email)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    settings = get_settings()
    response.set_cookie(
        key=STAFF_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        secure=settings.app_env.lower() == "production",
        max_age=max(1, settings.staff_jwt_ttl_hours) * 3600,
        path="/",
    )
    return {"token": token, "user": _user_public(user)}


@router.get("/google-config")
def google_config() -> dict[str, Any]:
    """What the sign-in page needs to show the Google button. The client id is public."""
    from app.services import google_login

    settings = get_settings()
    enabled = google_login.is_enabled(settings)
    return {
        "enabled": enabled,
        "client_id": settings.google_login_effective_client_id if enabled else "",
        "domains": google_login.allowed_domains(settings) if enabled else [],
    }


class GoogleLoginBody(BaseModel):
    credential: str = Field(min_length=10)


@router.post("/google-login")
def staff_google_login(
    body: GoogleLoginBody,
    response: Response,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Sign in with a Google account. The email must already be added in People."""
    from sqlalchemy import select

    from app.services import google_login

    try:
        identity = google_login.verify_google_credential(body.credential)
    except google_login.GoogleLoginError as exc:
        logger.warning("Google sign-in refused: %s", exc)
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    user = db.scalar(select(StaffUser).where(StaffUser.email == identity["email"]))
    if user is None or not user.is_active:
        logger.warning("Google sign-in refused email=%s reason=not_registered_or_inactive", identity["email"])
        raise HTTPException(
            status_code=403,
            detail=f"{identity['email']} has not been given access. Ask the admin to add this email in People.",
        )
    logger.info("Google sign-in ok email=%s role=%s user_id=%s", user.email, user.role, user.id)
    return _start_session(user, response)


@router.post("/logout")
def staff_logout(response: Response) -> dict[str, str]:
    response.delete_cookie(STAFF_COOKIE, path="/")
    return {"status": "ok"}


@router.get("/me")
def staff_me(staff: StaffUser = Depends(get_current_staff)) -> dict[str, Any]:
    from app.db.data_mode import current_data_mode

    return {**_user_public(staff), "data_mode": current_data_mode()}
