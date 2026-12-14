"""Finance Automation FastAPI application (API / webhooks service)."""

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from app.config import get_settings
from app.routers import (
    admin_api,
    approval_api,
    b24_app,
    cash_api,
    dev,
    health,
    payment_api,
    staff_auth,
    webhooks,
)

settings = get_settings()
logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
# Bitrix polls us constantly; one httpx line per lead fetch drowns real events.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

Path(settings.storage_path).mkdir(parents=True, exist_ok=True)
Path(settings.storage_path, "emails").mkdir(parents=True, exist_ok=True)
Path(settings.storage_path, "pdfs").mkdir(parents=True, exist_ok=True)


async def _reminder_scheduler_loop() -> None:
    """Periodically process payment reminders while the API is running."""
    from app.db.session import SessionLocal
    from app.services import daily_check
    from app.services.reminder_service import ReminderService

    poll = max(30, settings.reminder_scheduler_poll_seconds)
    while True:
        try:
            db = SessionLocal()
            try:
                if settings.reminder_daily_enabled:
                    # The poll only looks at the clock; the work happens once a day.
                    await daily_check.run_if_due(db, settings)
                else:
                    result = await ReminderService(db).process_due_reminders()
                    if result.get("sent"):
                        logger.info("Reminder scheduler: %s", result)
            finally:
                db.close()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Reminder scheduler iteration failed")
        await asyncio.sleep(poll)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task: asyncio.Task | None = None
    logger.info(
        "API starting environment=%s commit=%s mock_integrations=%s reminder_scheduler=%s "
        "paymob_hmac_fallback=%s",
        settings.app_env,
        (settings.railway_git_commit_sha or "unknown")[:8],
        settings.use_mock_integrations,
        settings.reminder_enabled and settings.reminder_scheduler_enabled,
        settings.paymob_hmac_fallback_to_inquiry,
    )
    try:
        from app.db.session import SessionLocal
        from app.services.staff_auth import (
            bootstrap_manager_if_needed,
            sync_bootstrap_admin_credentials,
        )

        db = SessionLocal()
        try:
            created = bootstrap_manager_if_needed(db, settings)
            if created:
                logger.info("Cash Desk bootstrap manager ready email=%s", created.email)
            elif (settings.staff_bootstrap_manager_email or "").strip():
                logger.info(
                    "Cash Desk bootstrap manager email=%s (existing manager kept if different)",
                    settings.staff_bootstrap_manager_email.strip().lower(),
                )
            admin = sync_bootstrap_admin_credentials(db, settings)
            if admin:
                logger.info("Developer admin ready email=%s", admin.email)
        finally:
            db.close()
    except Exception:
        logger.exception("Cash Desk manager bootstrap skipped/failed")

    recovery_task = None
    if settings.post_payment_background:
        # Resume payment follow-ups (invoice, Bitrix, trigger) cut off by a restart.
        from app.services.payment_followup import recovery_loop

        recovery_task = asyncio.create_task(recovery_loop(settings))
        logger.info("Payment follow-up recovery started")

    if settings.reminder_enabled and settings.reminder_scheduler_enabled:
        task = asyncio.create_task(_reminder_scheduler_loop())
        logger.info(
            "Payment reminder scheduler started (every %ss, interval %sh)",
            settings.reminder_scheduler_poll_seconds,
            settings.reminder_interval_hours,
        )
    try:
        yield
    finally:
        if recovery_task:
            recovery_task.cancel()
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        logger.info("API shutdown complete")


_is_production = (settings.app_env or "").strip().lower() in ("production", "prod")
app = FastAPI(
    title=settings.app_name,
    lifespan=lifespan,
    # The interactive API docs map every endpoint for anyone who finds the URL.
    docs_url=None if _is_production else "/docs",
    redoc_url=None if _is_production else "/redoc",
    openapi_url=None if _is_production else "/openapi.json",
)


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if request.url.path.startswith("/b24/"):
        # The Admissions app runs inside Bitrix: only our portal may frame it.
        portal = b24_app.portal_host()
        response.headers.setdefault(
            "Content-Security-Policy",
            f"frame-ancestors https://{portal}" if portal else "frame-ancestors 'none'",
        )
    else:
        response.headers.setdefault("X-Frame-Options", "DENY")
    # Payment and approval links carry a secret in the address; never send it onward.
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if _is_production:
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response

# Cash Desk list responses are large JSON; gzip cuts transfer time a lot.
app.add_middleware(GZipMiddleware, minimum_size=1024)

origins = [o.strip() for o in settings.frontend_origin.split(",") if o.strip()]
for extra in (settings.cashdesk_origin or "").split(","):
    o = extra.strip()
    if o and o not in origins:
        origins.append(o)
if origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

from app.db.data_mode import register_filter  # noqa: E402

register_filter()

app.include_router(health.router)
app.include_router(webhooks.router)
app.include_router(payment_api.router)
app.include_router(approval_api.router)
app.include_router(b24_app.router)
app.include_router(staff_auth.router)
app.include_router(cash_api.router)
app.include_router(admin_api.router)
app.include_router(dev.router)
