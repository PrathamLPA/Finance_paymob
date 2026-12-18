"""The Bitrix24 local app "Admissions": lead tab, popup, hidden listener and events.

Pages (Bitrix opens them in a frame and POSTs its own fields to them):
  /b24/app      the Admissions tab on a lead and the popup (same page)
  /b24/worker   the hidden frame Bitrix loads on every page for pilot users; it keeps
                one stream per browser open to us and opens the popup when told to
  /b24/order    the Courses & Payments tab on a deal (read only)
  /b24/install  an administrator binds the tabs, the hidden frame and the lead events

Identity: a page sends its Bitrix user token (X-B24-Auth). We check it against OUR
portal only (app.info must name this app, user.current names the person); the domain
and endpoint Bitrix posts to the page are never used. Tokens are kept hashed, in memory.

Events: Bitrix posts every lead change to /b24/events with the app's application token.
The answer is immediate; the work runs after the save's burst of events settles.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.session import get_db
from app.services import admission_push, bought_courses
from app.services.admission_service import AdmissionService
from app.services.order_summary import order_summary

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/b24", tags=["bitrix-app"])

_PAGES = Path(__file__).resolve().parent.parent / "b24"
_page_cache: dict[str, str] = {}

_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{16,200}$")
_known: dict[str, tuple[float, dict[str, Any]]] = {}
_KNOWN_SECONDS = 300
_refused: dict[str, float] = {}
_REFUSED_SECONDS = 60

STREAM_MAX_SECONDS = 25 * 60
STREAM_PING_SECONDS = 25


def portal_host() -> str:
    return (urlsplit(get_settings().bitrix24_webhook_url or "").hostname or "").lower()


def _page(name: str) -> HTMLResponse:
    html = _page_cache.get(name)
    if html is None:
        html = (_PAGES / name).read_text(encoding="utf-8")
        _page_cache[name] = html
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


# ── who is asking ─────────────────────────────────────────────────────────────
async def _ask_portal(method: str, token: str, params: dict[str, Any] | None = None) -> Any:
    from app.integrations.http_pool import shared_client

    host = portal_host()
    if not host:
        raise HTTPException(status_code=503, detail="Bitrix is not configured")
    try:
        response = await shared_client().post(
            f"https://{host}/rest/{method}", json={**(params or {}), "auth": token}, timeout=10.0
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Admissions: Bitrix unreachable for %s (%s)", method, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Bitrix is busy, try again") from exc
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if isinstance(payload, dict) and payload.get("error"):
        raise HTTPException(status_code=401, detail="Please reopen this page")
    if response.is_error:
        raise HTTPException(status_code=503, detail="Bitrix is busy, try again")
    return payload.get("result") if isinstance(payload, dict) else None


async def b24_user(request: Request) -> dict[str, Any]:
    """{id, name} of the Bitrix person behind X-B24-Auth, or 401."""
    settings = get_settings()
    if not settings.admissions_enabled:
        raise HTTPException(status_code=503, detail="Admissions are switched off")
    token = (request.headers.get("x-b24-auth") or "").strip()
    # Tests and local runs: "test-<user id>" stands in for a Bitrix token.
    if settings.use_mock_integrations and token.startswith("test-"):
        user_id = token.split("-", 1)[1]
        if user_id.isdigit():
            return {"id": int(user_id), "name": f"Test user {user_id}"}
    if not _TOKEN_RE.fullmatch(token):
        raise HTTPException(status_code=401, detail="Please reopen this page")

    key = hashlib.sha256(token.encode()).hexdigest()
    now = time.monotonic()
    hit = _known.get(key)
    if hit and hit[0] > now:
        return hit[1]
    if _refused.get(key, 0) > now:
        raise HTTPException(status_code=401, detail="Please reopen this page")

    client_id = (settings.b24_app_client_id or "").strip()
    if not client_id:
        raise HTTPException(status_code=503, detail="The Admissions app is not set up yet")
    info = await _ask_portal("app.info", token)
    code = str((info or {}).get("CODE") or (info or {}).get("client_id") or "")
    if code != client_id:
        _refused[key] = now + _REFUSED_SECONDS
        logger.warning("Admissions: token is for another app (%r)", code[:40])
        raise HTTPException(status_code=401, detail="Please reopen this page")
    me = await _ask_portal("user.current", token)
    if not isinstance(me, dict) or not str(me.get("ID") or "").isdigit():
        _refused[key] = now + _REFUSED_SECONDS
        raise HTTPException(status_code=401, detail="Please reopen this page")
    user = {
        "id": int(me["ID"]),
        "name": " ".join(p for p in (me.get("NAME"), me.get("LAST_NAME")) if p).strip()
        or f"User {me['ID']}",
    }
    if len(_known) > 2000:
        _known.clear()
    _known[key] = (now + _KNOWN_SECONDS, user)
    return user


# ── pages ─────────────────────────────────────────────────────────────────────
@router.api_route("/app", methods=["GET", "POST"], include_in_schema=False)
async def app_page() -> HTMLResponse:
    return _page("admissions.html")


@router.api_route("/order", methods=["GET", "POST"], include_in_schema=False)
async def order_page() -> HTMLResponse:
    return _page("order.html")


@router.api_route("/worker", methods=["GET", "POST"], include_in_schema=False)
async def worker_page() -> HTMLResponse:
    # Bitrix removes the hidden frame if this page is slow: no work happens here.
    return _page("worker.html")


@router.api_route("/install", methods=["GET", "POST"], include_in_schema=False)
async def install_page() -> HTMLResponse:
    return _page("install.html")


@router.api_route("/placement-error", methods=["GET", "POST"], include_in_schema=False)
async def placement_error(request: Request) -> dict[str, str]:
    """Bitrix calls this when it removes the hidden frame (it was too slow too often)."""
    try:
        form = dict(await request.form())
    except Exception:  # noqa: BLE001
        form = {}
    logger.error(
        "Admissions: Bitrix removed the hidden popup frame (%s). Bind it again from "
        "the app's install page.",
        str(form.get("ERROR") or form.get("error") or "no reason given")[:120],
    )
    return {"status": "ok"}


# ── data for the tab and popup ────────────────────────────────────────────────
class CourseIn(BaseModel):
    key: str = Field(max_length=300)
    values: dict[str, Any] = Field(default_factory=dict)
    # Sent when the form holds the order: the catalog course, its amount and tax.
    product_id: int | None = Field(default=None, gt=0)
    price: str | None = Field(default=None, max_length=20)
    tax_rate: float = 5


class SaveBody(BaseModel):
    courses: list[CourseIn] = Field(default_factory=list, max_length=50)


async def _lead_title(service: AdmissionService, lead_id: int) -> str:
    try:
        lead = await service.bitrix.get_lead(lead_id)
    except Exception:  # noqa: BLE001
        return f"Lead {lead_id}"
    return str(lead.get("TITLE") or f"Lead {lead_id}")


@router.get("/api/lead/{lead_id}")
async def lead_admissions(
    lead_id: int,
    db: Session = Depends(get_db),
    user: dict[str, Any] = Depends(b24_user),
) -> dict[str, Any]:
    service = AdmissionService(db)
    try:
        view = await service.form_view(lead_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Admissions: could not read lead %s", lead_id)
        raise HTTPException(status_code=503, detail="Could not read the lead from Bitrix") from exc
    view["title"] = await _lead_title(service, lead_id)
    view["user"] = user
    return view


@router.post("/api/lead/{lead_id}")
async def save_lead_admissions(
    lead_id: int,
    body: SaveBody,
    db: Session = Depends(get_db),
    user: dict[str, Any] = Depends(b24_user),
) -> dict[str, Any]:
    service = AdmissionService(db)
    try:
        view = await service.save(
            lead_id,
            [c.model_dump() for c in body.courses],
            user_id=user["id"],
            user_name=user["name"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("Admissions: save failed for lead %s", lead_id)
        raise HTTPException(status_code=503, detail="Could not save, try again") from exc
    view["title"] = await _lead_title(service, lead_id)
    return view


@router.get("/api/lead/{lead_id}/products")
async def search_courses(
    lead_id: int,
    q: str = Query(min_length=2, max_length=100),
    db: Session = Depends(get_db),
    user: dict[str, Any] = Depends(b24_user),
) -> dict[str, Any]:
    """Courses in the catalog whose name contains the text, for "+ Add course"."""
    service = AdmissionService(db)
    if not bought_courses.active(service.settings):
        raise HTTPException(status_code=404, detail="Adding courses is switched off")
    try:
        found = await service.bitrix.search_catalog_courses(q.strip())
    except Exception as exc:  # noqa: BLE001
        logger.exception("Admissions: catalog search failed")
        raise HTTPException(status_code=503, detail="Could not search the catalog") from exc
    return {"products": [{**c, "family_id": c["product_id"]} for c in found]}


@router.get("/api/lead/{lead_id}/products/{course_id}/addons")
async def course_addons(
    lead_id: int,
    course_id: int,
    db: Session = Depends(get_db),
    user: dict[str, Any] = Depends(b24_user),
) -> dict[str, Any]:
    """Labs and study materials linked to a course, with catalog prices, to offer with it."""
    service = AdmissionService(db)
    if not bought_courses.active(service.settings):
        return {"addons": []}
    try:
        addons = await service.bitrix.list_course_addons(course_id)
    except Exception:  # noqa: BLE001 - the offer is optional; the form must keep working
        logger.exception("Admissions: could not read add-ons for course %s", course_id)
        return {"addons": []}
    return {"addons": addons}


@router.get("/api/lead/{lead_id}/products/{course_id}/packages")
async def course_packages(
    lead_id: int,
    course_id: int,
    db: Session = Depends(get_db),
    user: dict[str, Any] = Depends(b24_user),
) -> dict[str, Any]:
    """The packages a course is sold in (Standard, Premium...), each with its catalog price."""
    service = AdmissionService(db)
    if not bought_courses.active(service.settings):
        return {"packages": []}
    try:
        packages = await service.bitrix.list_course_packages(course_id)
    except Exception:  # noqa: BLE001 - fall back to adding the course as it is
        logger.exception("Admissions: could not read packages for course %s", course_id)
        return {"packages": []}
    return {"packages": packages}


@router.get("/api/deal/{deal_id}/order")
async def deal_order(
    deal_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: dict[str, Any] = Depends(b24_user),
) -> dict[str, Any]:
    """The courses and money of the order behind a deal card."""
    service = AdmissionService(db)
    token = (request.headers.get("x-b24-auth") or "").strip()
    # Money is shown only to someone Bitrix lets open this card.
    if not (service.settings.use_mock_integrations and token.startswith("test-")):
        deal = await _ask_portal("crm.deal.get", token, {"id": deal_id})
        if not isinstance(deal, dict) or not deal.get("ID"):
            raise HTTPException(status_code=403, detail="You cannot open this card")
    try:
        return await order_summary(db, service.settings, service.bitrix, deal_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Order tab: could not read deal %s", deal_id)
        raise HTTPException(status_code=503, detail="Could not load the order") from exc


async def _held_popups(user_id: int) -> list[str]:
    """Stream lines for popups that waited for this agent's browser to connect."""
    if not admission_push.held(user_id):
        return []
    from app.services.background_jobs import open_session

    db = open_session()
    try:
        messages = await AdmissionService(db).held_prompts(user_id)
    except Exception:  # noqa: BLE001 - the stream must stay up
        logger.exception("Admissions: kept popups failed | user=%s", user_id)
        return []
    finally:
        db.close()
    return [f"data: {admission_push.encode(m)}\n\n" for m in messages]


@router.get("/api/stream")
async def stream(
    request: Request,
    db: Session = Depends(get_db),
    user: dict[str, Any] = Depends(b24_user),
) -> Response:
    """Kept open by one hidden frame per browser; carries popup requests for this agent."""
    service = AdmissionService(db)
    allowed = service.may_prompt(user["id"])
    db.close()
    if not allowed:
        return Response(status_code=204)
    queue = admission_push.subscribe(user["id"])
    if queue is None:
        return Response(status_code=429)

    async def events():
        started = time.monotonic()
        try:
            yield "retry: 15000\n: connected\n\n"
            for line in await _held_popups(user["id"]):
                yield line
            while time.monotonic() - started < STREAM_MAX_SECONDS:
                if await request.is_disconnected():
                    break
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=STREAM_PING_SECONDS)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    for line in await _held_popups(user["id"]):
                        yield line
                    continue
                yield f"data: {message}\n\n"
        finally:
            admission_push.unsubscribe(user["id"], queue)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        # "identity" stops the app's gzip layer from wrapping this stream: gzip holds
        # small messages back until a buffer fills, so popups would never arrive.
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "Content-Encoding": "identity",
        },
    )


# ── lead events from Bitrix ───────────────────────────────────────────────────
_pending: dict[int, dict[str, Any]] = {}


def reset_pending() -> None:
    for item in _pending.values():
        handle = item.get("handle")
        if handle is not None:
            handle.cancel()
    _pending.clear()


async def _actor_from_lead(lead_id: int) -> int | None:
    """Who saved: read right away, before integrations write to the lead as themselves."""
    from app.services.background_jobs import open_session

    db = open_session()
    try:
        service = AdmissionService(db)
        lead = await service.bitrix.get_lead(lead_id)
        value = int(lead.get("MODIFY_BY_ID") or 0)
        return value or None
    except Exception:  # noqa: BLE001
        logger.warning("Admissions: could not read who changed lead %s", lead_id)
        return None
    finally:
        db.close()


async def _settle(lead_id: int) -> None:
    from app.services.background_jobs import open_session

    item = _pending.pop(lead_id, None)
    actor = (item or {}).get("actor")
    db = open_session()
    try:
        result = await AdmissionService(db).products_changed(lead_id, actor)
        logger.info("Admissions: lead event handled | %s", result)
    except Exception:  # noqa: BLE001
        logger.exception("Admissions: lead event failed | lead=%s", lead_id)
    finally:
        db.close()


def _schedule(lead_id: int, delay: float) -> None:
    loop = asyncio.get_running_loop()
    item = _pending.setdefault(lead_id, {})
    handle = item.get("handle")
    if handle is not None:
        handle.cancel()
    item["handle"] = loop.call_later(delay, lambda: loop.create_task(_settle(lead_id)))


async def _note_event(lead_id: int, actor: int | None) -> None:
    settings = get_settings()
    from app.services.background_jobs import open_session

    db = open_session()
    try:
        service = AdmissionService(db)
        if not service.popup_enabled():
            return
        skip = service.skip_user_ids()
        if actor is not None and actor in skip and lead_id not in _pending:
            # An integration's write (bitrix-cleanup runs as user 31 after every save):
            # nothing for a person to fill, and no Bitrix read for it.
            return
        item = _pending.setdefault(lead_id, {})
        if actor is None and "actor" not in item:
            item["actor"] = None  # reserve, so one burst reads the lead once
            actor = await _actor_from_lead(lead_id)
        if actor is not None and actor not in skip:
            # A person's save wins over the integrations' writes that follow it.
            item["actor"] = actor
        if not service.may_prompt(item.get("actor")):
            if item.get("handle") is None:
                _pending.pop(lead_id, None)
            return
    finally:
        db.close()
    _schedule(lead_id, float(settings.admissions_event_debounce_seconds))


@router.post("/events", include_in_schema=False)
async def bitrix_event(request: Request, db: Session = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    try:
        form = await request.form()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Bad event") from None
    domain = str(form.get("auth[domain]") or "").lower()
    if not settings.admissions_enabled:
        return {"status": "ignored"}
    if not domain or domain != portal_host():
        raise HTTPException(status_code=403, detail="Unknown portal")
    if not AdmissionService(db).check_app_token(str(form.get("auth[application_token]") or "")):
        raise HTTPException(status_code=403, detail="Unknown app")
    event = str(form.get("event") or "").upper()
    raw_id = str(form.get("data[FIELDS][ID]") or "")
    if event != "ONCRMLEADUPDATE" or not raw_id.isdigit():
        # New leads (web forms, imports) never open a popup; the first save by a person does.
        return {"status": "ignored", "event": event}
    raw_user = str(form.get("auth[user_id]") or "")
    actor = int(raw_user) if raw_user.isdigit() and int(raw_user) > 0 else None
    task = asyncio.get_running_loop().create_task(_note_event(int(raw_id), actor))
    _event_tasks.add(task)
    task.add_done_callback(_event_tasks.discard)
    return {"status": "ok"}


# Keep a reference so a running event task is not garbage-collected.
_event_tasks: set[asyncio.Task] = set()
