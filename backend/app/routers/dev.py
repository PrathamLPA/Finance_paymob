"""Development and testing helper endpoints."""

import html
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.deps.staff import STAFF_COOKIE, get_current_staff
from app.models.staff_user import ROLE_ADMIN
from app.config import get_settings
from app.integrations.factory import get_bitrix_client
from app.services.seed_mock_data import seed_mock_data
from app.services.workflow_orchestrator import WorkflowOrchestrator

def _dev_tools_gate(
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
    cashdesk_token: str | None = Cookie(default=None, alias=STAFF_COOKIE),
) -> None:
    """In production only a signed-in developer admin may touch the dev / OAuth helpers.

    They list Zoho organisations, reveal which Google account stores proofs and can
    trigger reminder emails, so they must never be open to the internet.
    """
    env = (get_settings().app_env or "").strip().lower()
    if env not in ("production", "prod"):
        return
    staff = get_current_staff(db=db, authorization=authorization, cashdesk_token=cashdesk_token)
    if staff.role != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="Administrator only")


router = APIRouter(
    prefix="/api/dev", tags=["dev"], dependencies=[Depends(_dev_tools_gate)]
)


def _require_non_production_dev_tools() -> None:
    """Block payment-simulation helpers when APP_ENV is production."""
    settings = get_settings()
    env = (settings.app_env or "").strip().lower()
    if env in ("production", "prod"):
        raise HTTPException(
            status_code=403,
            detail=(
                "Dev payment tools are disabled when APP_ENV=production. "
                "Use real Paymob/Tabby/Tamara webhooks instead."
            ),
        )


class SendPaymentLinkRequest(BaseModel):
    lead_id: int | None = None
    finance_deal_id: int | None = None
    customer_email: str | None = None
    customer_name: str | None = None
    total_amount: Decimal | None = Field(default=None, description="Optional total for new leads")


class SimulatePaymobRequest(BaseModel):
    token: str | None = None
    merchant_reference: str | None = None
    amount: Decimal | None = None


@router.post("/send-payment-link")
async def send_payment_link(
    body: SendPaymentLinkRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    _require_non_production_dev_tools()
    orchestrator = WorkflowOrchestrator(db)

    if body.lead_id:
        override_kwargs: dict[str, Any] = {}
        if body.customer_email and body.customer_name and body.total_amount is not None:
            override_kwargs = {
                "customer_email": body.customer_email,
                "customer_name": body.customer_name,
                "total_amount": body.total_amount,
            }
        else:
            bitrix = get_bitrix_client()
            if hasattr(bitrix, "seed_lead") and body.customer_email:
                bitrix.seed_lead(
                    body.lead_id,
                    email=body.customer_email,
                    name=body.customer_name or "Test Customer",
                    amount=body.total_amount or Decimal("10000.00"),
                )
        session = await orchestrator.initiate_payment_from_lead(body.lead_id, **override_kwargs)
        return {
            "status": "ok",
            "source": "lead",
            "lead_id": body.lead_id,
            "token": session.token,
            "payment_url": orchestrator.session_service.build_payment_url(session.token),
            "merchant_reference": session.merchant_reference,
        }

    if body.finance_deal_id:
        try:
            session = await orchestrator.initiate_payment_from_finance_deal(body.finance_deal_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "status": "ok",
            "source": "finance_deal",
            "finance_deal_id": body.finance_deal_id,
            "token": session.token,
            "payment_url": orchestrator.session_service.build_payment_url(session.token),
            "merchant_reference": session.merchant_reference,
        }

    raise HTTPException(status_code=400, detail="Provide lead_id or finance_deal_id")


@router.post("/simulate-paymob-webhook")
async def simulate_paymob_webhook(
    body: SimulatePaymobRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    _require_non_production_dev_tools()
    if not body.token and not body.merchant_reference:
        raise HTTPException(status_code=400, detail="Provide token or merchant_reference")

    orchestrator = WorkflowOrchestrator(db)
    try:
        workflow = await orchestrator.simulate_payment(
            token=body.token,
            merchant_reference=body.merchant_reference,
            amount=body.amount,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if workflow is None:
        return {"status": "duplicate", "reason": "transaction already processed"}

    return {
        "status": "ok",
        "workflow_id": workflow.id,
        "sales_deal_id": workflow.sales_deal_id,
        "finance_deal_id": workflow.finance_deal_id,
        "b2c_deal_id": workflow.b2c_deal_id,
        "zoho_invoice_id": workflow.zoho_invoice_id,
        "amount_paid": str(workflow.amount_paid),
        "remaining_balance": str(workflow.remaining_balance),
        "payment_status": workflow.payment_status,
        "payment_percentage": str(workflow.payment_percentage()),
        "reminders_enabled": workflow.reminders_enabled,
    }


@router.post("/process-reminders")
async def process_reminders(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Manually run due payment reminders (also runs on the background scheduler)."""
    from app.services.reminder_service import ReminderService

    return await ReminderService(db).process_due_reminders()


@router.post("/seed-mock-data")
async def seed_mock_customers(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Seed mock customers with Paymob-shaped payment data for Supabase visualization."""
    _require_non_production_dev_tools()
    return seed_mock_data(db)


class ZohoExchangeCodeRequest(BaseModel):
    code: str = Field(..., description="Authorization code returned by Zoho OAuth redirect")


@router.get("/zoho/status")
async def zoho_status() -> dict[str, Any]:
    """Check Zoho Books connection and list organizations when credentials work."""
    from app.integrations.factory import get_zoho_client
    from app.integrations.zoho import ZohoBooksApiError

    settings = get_settings()
    client = get_zoho_client(settings)
    try:
        result = await client.test_connection()
    except ZohoBooksApiError as exc:
        return {
            "ok": False,
            "mode": "live_error",
            "error_code": exc.code,
            "message": exc.message,
            "status_code": exc.status_code,
            "use_mock_integrations": settings.use_mock_integrations,
        }
    except Exception as exc:
        return {
            "ok": False,
            "mode": "error",
            "message": str(exc),
            "use_mock_integrations": settings.use_mock_integrations,
        }
    result["use_mock_integrations"] = settings.use_mock_integrations
    result["has_client_id"] = bool(settings.zoho_client_id)
    result["has_refresh_token"] = bool(settings.zoho_refresh_token)
    result["has_organization_id"] = bool(settings.zoho_organization_id)
    return result


@router.get("/zoho/oauth-url")
async def zoho_oauth_url(state: str = "zoho-books-connect") -> dict[str, Any]:
    """Build the Zoho OAuth authorize URL (open in browser to connect Books)."""
    from app.integrations.zoho import RealZohoBooksClient

    settings = get_settings()
    if settings.use_mock_integrations:
        raise HTTPException(
            status_code=400,
            detail="Set USE_MOCK_INTEGRATIONS=false before connecting real Zoho Books.",
        )
    try:
        client = RealZohoBooksClient(settings)
        url = client.build_authorization_url(state=state)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "authorization_url": url,
        "redirect_uri": settings.zoho_oauth_redirect_uri,
        "scopes": settings.zoho_oauth_scopes,
        "accounts_url": settings.zoho_accounts_url,
        "instructions": [
            "1. Register a Server-based client at https://api-console.zoho.com/ (or .ae for UAE).",
            "2. Add the same Redirect URI as ZOHO_OAUTH_REDIRECT_URI.",
            "3. Open authorization_url, approve access, copy ?code= from the redirect.",
            "4. POST /api/dev/zoho/exchange-code with that code.",
            "5. Put refresh_token into ZOHO_REFRESH_TOKEN on Railway.",
            "6. GET /api/dev/zoho/status and set ZOHO_ORGANIZATION_ID from organizations list.",
        ],
    }


@router.post("/zoho/exchange-code")
async def zoho_exchange_code(body: ZohoExchangeCodeRequest) -> dict[str, Any]:
    """Exchange Zoho authorization code for refresh_token (paste into Railway env)."""
    from app.integrations.zoho import RealZohoBooksClient, ZohoBooksApiError

    settings = get_settings()
    if settings.use_mock_integrations:
        raise HTTPException(
            status_code=400,
            detail="Set USE_MOCK_INTEGRATIONS=false before connecting real Zoho Books.",
        )
    client = RealZohoBooksClient(settings)
    try:
        tokens = await client.exchange_authorization_code(body.code)
    except (RuntimeError, ZohoBooksApiError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    orgs: list[dict[str, Any]] = []
    org_error = None
    try:
        orgs = await client.list_organizations()
    except Exception as exc:
        org_error = str(exc)

    return {
        "ok": True,
        "refresh_token": tokens["refresh_token"],
        "expires_in": tokens.get("expires_in"),
        "api_domain": tokens.get("api_domain"),
        "organizations": orgs,
        "organization_list_error": org_error,
        "next_steps": [
            "Set ZOHO_REFRESH_TOKEN to refresh_token on Railway (keep secret).",
            "Set ZOHO_ORGANIZATION_ID from organizations[].organization_id.",
            "If api_domain suggests .ae/.eu, set ZOHO_ACCOUNTS_URL and ZOHO_BOOKS_API_URL for that DC.",
            "Redeploy backend, then GET /api/dev/zoho/status.",
        ],
    }


@router.get("/zoho/oauth-callback")
async def zoho_oauth_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Landing page for Zoho OAuth redirect — shows the code to exchange next."""
    if error:
        return {"ok": False, "error": error, "state": state}
    if not code:
        return {
            "ok": False,
            "message": "Missing code. Use /api/dev/zoho/oauth-url to start OAuth again.",
        }
    return {
        "ok": True,
        "code": code,
        "state": state,
        "next": "POST /api/dev/zoho/exchange-code with JSON {\"code\": \"...\"}",
    }


def _google_drive_client():
    from app.integrations.google_drive import GoogleDriveClient

    return GoogleDriveClient(get_settings())


@router.get("/google-drive/status")
async def google_drive_status() -> dict[str, Any]:
    """Whether proof photos will be saved in Google Drive, and which account."""
    from app.integrations.google_drive import GoogleDriveError

    settings = get_settings()
    client = _google_drive_client()
    result: dict[str, Any] = {
        "configured": client.configured,
        "has_client_id": bool((settings.google_drive_client_id or "").strip()),
        "has_client_secret": bool((settings.google_drive_client_secret or "").strip()),
        "has_refresh_token": bool((settings.google_drive_refresh_token or "").strip()),
        "redirect_uri": "",
        "account_email": "",
    }
    try:
        result["redirect_uri"] = client.redirect_uri()
    except GoogleDriveError as exc:
        result["redirect_error"] = str(exc)
    if not client.configured:
        result["message"] = (
            "Set GOOGLE_DRIVE_CLIENT_ID and GOOGLE_DRIVE_CLIENT_SECRET, redeploy, "
            "open /api/dev/google-drive/connect, then set GOOGLE_DRIVE_REFRESH_TOKEN."
        )
        return result
    try:
        result["account_email"] = client.account_email()
        result["ok"] = True
    except GoogleDriveError as exc:
        result["ok"] = False
        result["message"] = str(exc)
    return result


@router.get("/google-drive/oauth-url")
async def google_drive_oauth_url() -> dict[str, Any]:
    """Build the Google sign-in URL. The account you approve owns the Drive folders."""
    from app.integrations.google_drive import GoogleDriveError

    client = _google_drive_client()
    try:
        url = client.build_authorization_url()
    except GoogleDriveError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "authorization_url": url,
        "redirect_uri": client.redirect_uri(),
        "instructions": [
            "1. In Google Cloud, enable the Drive API and create a Web OAuth client.",
            "2. Add redirect_uri exactly as an Authorized redirect URI.",
            "3. Set GOOGLE_DRIVE_CLIENT_ID and GOOGLE_DRIVE_CLIENT_SECRET, then redeploy.",
            "4. Open authorization_url and approve with the Google account that should store the photos.",
            "5. Copy refresh_token from the callback page into GOOGLE_DRIVE_REFRESH_TOKEN and redeploy.",
        ],
    }


@router.get("/google-drive/connect")
async def google_drive_connect() -> RedirectResponse:
    """Send the browser to Google so a person can approve Drive access."""
    from app.integrations.google_drive import GoogleDriveError

    client = _google_drive_client()
    try:
        url = client.build_authorization_url()
    except GoogleDriveError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RedirectResponse(url)


@router.get("/google-drive/oauth-callback", response_class=HTMLResponse)
async def google_drive_oauth_callback(
    code: str | None = None,
    error: str | None = None,
) -> HTMLResponse:
    """Google redirects here once. Shows the refresh token to paste into Railway."""
    from app.integrations.google_drive import GoogleDriveError

    if error:
        return HTMLResponse(_drive_page("Google sign-in was cancelled", html.escape(error)))
    client = _google_drive_client()
    try:
        tokens = client.exchange_authorization_code(code or "")
    except GoogleDriveError as exc:
        return HTMLResponse(_drive_page("Google sign-in failed", html.escape(str(exc))), status_code=400)
    token = html.escape(tokens["refresh_token"])
    return HTMLResponse(
        _drive_page(
            "Google Drive is connected",
            (
                "<p>Copy this value into Railway as <strong>GOOGLE_DRIVE_REFRESH_TOKEN</strong>, "
                "then redeploy the backend.</p>"
                f"<textarea readonly rows=\"6\" cols=\"80\">{token}</textarea>"
                "<p>After redeploy, open /api/dev/google-drive/status. "
                "account_email should be the Google account you just approved. "
                "Close this page after you copy the token. Do not share it.</p>"
            ),
        )
    )


def _drive_page(title: str, body: str) -> str:
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<title>{html.escape(title)}</title></head><body>"
        f"<h1>{html.escape(title)}</h1>{body}</body></html>"
    )


def _gmail_client():
    from app.integrations.gmail import GmailClient

    return GmailClient(get_settings())


@router.get("/gmail/status")
async def gmail_status() -> dict[str, Any]:
    """Whether Gmail can send, and which mailbox it sends as."""
    from app.integrations.gmail import GmailError

    settings = get_settings()
    client = _gmail_client()
    result: dict[str, Any] = {
        "email_provider": (settings.email_provider or "sendgrid"),
        "configured": client.configured,
        "has_client_id": bool(settings.gmail_oauth_client_id),
        "has_client_secret": bool(settings.gmail_oauth_client_secret),
        "has_refresh_token": bool(settings.gmail_oauth_refresh_token),
        "shares_drive_token": not (settings.gmail_refresh_token or "").strip(),
        "sender_shown": settings.sendgrid_from_email,
        "redirect_uri": "",
        "account_email": "",
    }
    try:
        result["redirect_uri"] = client.redirect_uri()
    except GmailError as exc:
        result["redirect_error"] = str(exc)
    if not client.configured:
        result["message"] = (
            "Set the Google client ID and secret, redeploy, open /api/dev/gmail/connect, "
            "then set GMAIL_REFRESH_TOKEN."
        )
        return result
    try:
        result["account_email"] = client.account_email()
        result["ok"] = True
        if result["account_email"].lower() != str(settings.sendgrid_from_email or "").lower():
            result["note"] = (
                "SENDGRID_FROM_EMAIL differs from the mailbox. Gmail only keeps that address "
                "if it is a verified Send-as alias of the mailbox; otherwise it sends as the mailbox."
            )
    except GmailError as exc:
        result["ok"] = False
        result["message"] = str(exc)
    return result


@router.get("/gmail/connect")
async def gmail_connect() -> RedirectResponse:
    """Send the browser to Google so the sending mailbox can approve "send email"."""
    from app.integrations.gmail import GmailError

    try:
        url = _gmail_client().build_authorization_url()
    except GmailError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RedirectResponse(url)


@router.get("/gmail/oauth-callback", response_class=HTMLResponse)
async def gmail_oauth_callback(code: str | None = None, error: str | None = None) -> HTMLResponse:
    """Google redirects here once. Shows the refresh token to paste into Railway."""
    from app.integrations.gmail import GmailError

    if error:
        return HTMLResponse(_drive_page("Google sign-in was cancelled", html.escape(error)))
    try:
        tokens = _gmail_client().exchange_authorization_code(code or "")
    except GmailError as exc:
        return HTMLResponse(_drive_page("Google sign-in failed", html.escape(str(exc))), status_code=400)
    token = html.escape(tokens["refresh_token"])
    return HTMLResponse(
        _drive_page(
            "Gmail is connected",
            (
                "<p>Copy this value into Railway as <strong>GMAIL_REFRESH_TOKEN</strong>, "
                "then set <strong>EMAIL_PROVIDER=gmail</strong> and redeploy the backend.</p>"
                f"<textarea readonly rows=\"6\" cols=\"80\">{token}</textarea>"
                "<p>After redeploy, open /api/dev/gmail/status. account_email should be the "
                "mailbox you approved. Close this page after you copy the token. Do not share it.</p>"
            ),
        )
    )


class _GmailTest(BaseModel):
    to: str = Field(min_length=3, max_length=254)


@router.post("/gmail/send-test")
async def gmail_send_test(payload: _GmailTest) -> dict[str, Any]:
    """Send one plain test message to the given address with the configured provider."""
    import asyncio

    from app.integrations.factory import get_email_client

    client = get_email_client(get_settings())
    if not hasattr(client, "_send_mail") or not getattr(client, "_ready", lambda: False)():
        raise HTTPException(status_code=400, detail="Email is not configured for real sending")
    sent = await asyncio.to_thread(
        client._send_mail,
        to_email=payload.to.strip(),
        subject="Finance Paymob test email",
        body="This is a test message from the Finance Paymob backend.",
    )
    return {"sent": bool(sent), "provider": get_settings().email_provider or "sendgrid"}


@router.get("/zoho/organizations")
async def zoho_organizations() -> dict[str, Any]:
    """List Zoho Books organizations for the connected refresh token."""
    from app.integrations.factory import get_zoho_client
    from app.integrations.zoho import ZohoBooksApiError

    client = get_zoho_client()
    try:
        orgs = await client.list_organizations()
    except (RuntimeError, ZohoBooksApiError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"organizations": orgs}
