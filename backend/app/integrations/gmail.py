"""Send email through Gmail (Google Workspace or Gmail) over HTTPS.

One mailbox signs in once (OAuth, like Google Drive). The app then sends as that
mailbox with the Gmail API, so nothing needs an SMTP port. Messages also appear in
the mailbox's Sent folder, and customer replies come back to it.
"""

from __future__ import annotations

import base64
import logging
import time
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from app.config import Settings, get_settings
from app.integrations.google_drive import _AUTH_URL, _TOKEN_URL, _http

logger = logging.getLogger(__name__)

_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
# Send only: the app cannot read the mailbox. "openid email" lets the status page name the account.
_SCOPE = "https://www.googleapis.com/auth/gmail.send openid email"
OAUTH_CALLBACK_PATH = "/api/dev/gmail/oauth-callback"
_token_cache: dict[str, Any] = {"token": "", "exp": 0.0, "key": ""}


class GmailError(RuntimeError):
    pass


class GmailClient:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()

    @property
    def configured(self) -> bool:
        return bool(self._client_id() and self._client_secret() and self._refresh_token())

    def _client_id(self) -> str:
        return (self.settings.gmail_oauth_client_id or "").strip()

    def _client_secret(self) -> str:
        return (self.settings.gmail_oauth_client_secret or "").strip()

    def _refresh_token(self) -> str:
        return self.settings.gmail_oauth_refresh_token

    def redirect_uri(self) -> str:
        explicit = (self.settings.gmail_redirect_uri or "").strip()
        if explicit:
            return explicit
        base = (self.settings.public_base_url or "").strip().rstrip("/")
        if not base:
            raise GmailError("PUBLIC_BASE_URL is required for the Google sign-in redirect")
        return f"{base}{OAUTH_CALLBACK_PATH}"

    def build_authorization_url(self) -> str:
        if not self._client_id():
            raise GmailError("GMAIL_CLIENT_ID (or GOOGLE_DRIVE_CLIENT_ID) is required")
        params = {
            "client_id": self._client_id(),
            "redirect_uri": self.redirect_uri(),
            "response_type": "code",
            "scope": _SCOPE,
            "access_type": "offline",
            "prompt": "consent",
        }
        hint = (self.settings.sendgrid_from_email or "").strip()
        if hint and "@" in hint and not hint.endswith("@example.com"):
            params["login_hint"] = hint
        return f"{_AUTH_URL}?{urlencode(params)}"

    def exchange_authorization_code(self, code: str) -> dict[str, Any]:
        """Trade the one-time Google code for a refresh token to store in Railway."""
        if not self._client_id() or not self._client_secret():
            raise GmailError("The Google client ID and secret are required")
        grant = (code or "").strip()
        if not grant:
            raise GmailError("Google did not return a sign-in code")
        response = _http().post(
            _TOKEN_URL,
            data={
                "code": grant,
                "client_id": self._client_id(),
                "client_secret": self._client_secret(),
                "redirect_uri": self.redirect_uri(),
                "grant_type": "authorization_code",
            },
            timeout=30.0,
        )
        data = response.json() if response.content else {}
        if response.status_code >= 400 or data.get("error"):
            raise GmailError(self._error("Google sign-in", response, data))
        refresh = str(data.get("refresh_token") or "").strip()
        if not refresh:
            raise GmailError(
                "Google did not return a refresh token. Open the connect link again and "
                "approve access. If this account already approved the app, remove it at "
                "https://myaccount.google.com/permissions and retry."
            )
        return {"refresh_token": refresh, "scope": data.get("scope")}

    @staticmethod
    def _error(what: str, response: Any, data: dict[str, Any]) -> str:
        detail = data.get("error_description") or data.get("error") or response.text[:300]
        hint = ""
        if data.get("error") == "invalid_grant":
            hint = " The sign-in expired or was revoked: open /api/dev/gmail/connect again."
        return f"{what} failed ({response.status_code}): {detail}.{hint}"

    def _access_token(self) -> str:
        refresh = self._refresh_token()
        if not self._client_id() or not self._client_secret() or not refresh:
            raise GmailError(
                "Gmail is not configured. Set GMAIL_REFRESH_TOKEN and the Google client ID and secret."
            )
        cache_key = f"{self._client_id()}:{refresh[:12]}"
        now = time.time()
        if (
            _token_cache["token"]
            and _token_cache["key"] == cache_key
            and float(_token_cache["exp"]) > now + 60
        ):
            return str(_token_cache["token"])
        response = _http().post(
            _TOKEN_URL,
            data={
                "client_id": self._client_id(),
                "client_secret": self._client_secret(),
                "refresh_token": refresh,
                "grant_type": "refresh_token",
            },
            timeout=30.0,
        )
        data = response.json() if response.content else {}
        if response.status_code >= 400 or data.get("error"):
            raise GmailError(self._error("Gmail sign-in", response, data))
        token = str(data.get("access_token") or "")
        if not token:
            raise GmailError("Gmail sign-in returned no access token")
        _token_cache.update(token=token, key=cache_key, exp=now + 3500)
        return token

    def account_email(self) -> str:
        """The mailbox that approved the app (what the messages are sent as)."""
        response = _http().get(
            _TOKENINFO_URL, params={"access_token": self._access_token()}, timeout=30.0
        )
        if response.status_code >= 400:
            raise GmailError(f"Gmail account check failed ({response.status_code}): {response.text[:200]}")
        return str(response.json().get("email") or "")

    @staticmethod
    def build_message(
        *,
        to_email: str,
        subject: str,
        body: str,
        from_email: str,
        from_name: str,
        attachment_path: str | None = None,
    ) -> EmailMessage:
        message = EmailMessage()
        message["From"] = formataddr((from_name, from_email)) if from_name else from_email
        message["To"] = to_email
        message["Subject"] = subject
        message.set_content(body)
        if attachment_path and Path(attachment_path).exists():
            message.add_attachment(
                Path(attachment_path).read_bytes(),
                maintype="application",
                subtype="pdf",
                filename=Path(attachment_path).name,
            )
        return message

    def send(
        self,
        *,
        to_email: str,
        subject: str,
        body: str,
        from_email: str,
        from_name: str,
        attachment_path: str | None = None,
    ) -> str:
        """Send one message and return Gmail's message id. Blocking: call from a thread."""
        message = self.build_message(
            to_email=to_email, subject=subject, body=body,
            from_email=from_email, from_name=from_name, attachment_path=attachment_path,
        )
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        response = _http().post(
            _SEND_URL,
            json={"raw": raw},
            headers={"Authorization": f"Bearer {self._access_token()}"},
            timeout=60.0,
        )
        if response.status_code >= 400:
            raise GmailError(f"Gmail refused the message ({response.status_code}): {response.text[:300]}")
        return str((response.json() or {}).get("id") or "")
