"""Sign in with Google: check the token the browser got from Google, and who it belongs to."""

from __future__ import annotations

import logging
import time

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}


class GoogleLoginError(ValueError):
    """The message is safe to show to the person signing in."""


def is_enabled(settings: Settings | None = None) -> bool:
    return bool((settings or get_settings()).google_login_effective_client_id)


def allowed_domains(settings: Settings | None = None) -> list[str]:
    raw = (settings or get_settings()).google_login_allowed_domain
    return [d.strip().lower().lstrip("@") for d in raw.replace(";", ",").split(",") if d.strip()]


def verify_google_credential(credential: str, settings: Settings | None = None) -> dict[str, str]:
    """Return {"email", "name"} for a valid Google sign-in, or raise GoogleLoginError.

    Google itself checks the signature of the token. We then check that it was made for
    OUR app, is not expired, has a verified email, and the email is in the allowed domain.
    """
    settings = settings or get_settings()
    client_id = settings.google_login_effective_client_id
    if not client_id:
        raise GoogleLoginError("Google sign-in is not set up.")
    token = (credential or "").strip()
    if not token:
        raise GoogleLoginError("Google sign-in failed. Try again.")
    try:
        response = httpx.get(TOKENINFO_URL, params={"id_token": token}, timeout=10.0)
    except httpx.HTTPError as exc:
        logger.warning("Google token check unreachable: %s", exc)
        raise GoogleLoginError("Could not reach Google. Try again in a moment.") from exc
    if response.status_code != 200:
        raise GoogleLoginError("Google sign-in failed. Try again.")
    info = response.json()

    if info.get("aud") != client_id:
        logger.warning("Google sign-in rejected: token was made for another app")
        raise GoogleLoginError("Google sign-in failed. Try again.")
    if info.get("iss") not in _ISSUERS:
        raise GoogleLoginError("Google sign-in failed. Try again.")
    try:
        if int(info.get("exp", 0)) < time.time():
            raise GoogleLoginError("Google sign-in expired. Try again.")
    except (TypeError, ValueError) as exc:
        raise GoogleLoginError("Google sign-in failed. Try again.") from exc
    if str(info.get("email_verified")).lower() != "true":
        raise GoogleLoginError("This Google email is not verified.")

    email = str(info.get("email") or "").strip().lower()
    if not email:
        raise GoogleLoginError("Google did not give an email address.")
    domains = allowed_domains(settings)
    if domains and not any(email.endswith("@" + d) for d in domains):
        shown = " or ".join("@" + d for d in domains)
        raise GoogleLoginError(f"Only {shown} Google accounts can sign in this way.")
    return {"email": email, "name": str(info.get("name") or "").strip()}
