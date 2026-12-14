"""Webhook endpoints for Bitrix24 and Paymob."""

import json
import hmac
import logging
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.session import get_db
from app.integrations.paymob import extract_transaction_obj
from app.models.lead_split import LeadSplit
from app.services.payment_readiness import PaymentNotReady
from app.services.price_approval_service import PriceApprovalPending
from app.services.cash_collection_service import CashCollectionQueued
from app.services.workflow_orchestrator import WorkflowOrchestrator

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])

# Cross-sell leads already told why they get no link (once per arrival in the stage).
_explained_cross_sell: set[int] = set()


async def _drop_copied_split_key(
    db: Session, bitrix: Any, lead_id: int, field: str, split_key: str
) -> bool:
    """A Cross-sell lead copied by hand carries the original's key and would be taken for
    paid. The split record says which lead the key was made for: on any other, clear it."""
    split = db.scalar(select(LeadSplit).where(LeadSplit.split_key == split_key))
    if split is None or not split.child_lead_id or int(split.child_lead_id) == int(lead_id):
        return False
    logger.info(
        "Copied cross-sell key cleared | lead_id=%s key=%s belongs_to=%s",
        lead_id, split_key, split.child_lead_id,
    )
    try:
        await bitrix.update_lead_fields(lead_id, {field: ""})
    except Exception:
        logger.exception("Copied cross-sell key not cleared | lead_id=%s", lead_id)
    return True


async def _explain_cross_sell_skip(
    bitrix: Any, lead_id: int, split_key: str, *, at_payment_stage: bool
) -> None:
    """Say on a lead the app has no split record for why it got no link."""
    if not at_payment_stage:
        _explained_cross_sell.discard(lead_id)
        return
    if lead_id in _explained_cross_sell:
        return
    _explained_cross_sell.add(lead_id)
    try:
        await bitrix.add_timeline_comment(
            entity_type="LEAD",
            entity_id=lead_id,
            comment=(
                f'No payment link: "Cross-sell of lead" is {split_key}, so this lead is an '
                "extra course of an order that is already paid. If this is a new order, clear "
                "that field and move the lead to the payment stage again."
            ),
        )
    except Exception:
        logger.exception("Cross-sell skip not noted | lead_id=%s", lead_id)


def _redact_sensitive(value: Any) -> Any:
    """Redact credentials while preserving CRM fields for temporary diagnostics."""
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, child in value.items():
            normalized = str(key).lower()
            if any(word in normalized for word in ("token", "password", "secret", "authorization")):
                redacted[str(key)] = "[REDACTED]"
            else:
                redacted[str(key)] = _redact_sensitive(child)
        return redacted
    if isinstance(value, list):
        return [_redact_sensitive(item) for item in value]
    return value


def _moved_into_stage_again(db: Session, lead_id: int, lead: dict[str, Any]) -> bool:
    """True when the lead was moved into this stage since we last looked.

    Leaving the stage sends the backend nothing, so the stored stage never changes and
    a return would look like another edit. Bitrix's MOVED_TIME changes on every stage
    move, so a new value means a fresh entry. With nothing stored yet, a move in the
    last two minutes counts (the first one after this check was added)."""
    from datetime import datetime, timedelta, timezone

    from app.models.app_setting import AppSetting

    moved = str(lead.get("MOVED_TIME") or "").strip()
    if not moved:
        return False
    key = f"lead_moved:{lead_id}"
    row = db.get(AppSetting, key)
    if row and row.value == moved:
        return False
    if row:
        row.value = moved
    else:
        db.add(AppSetting(key=key, value=moved))
    db.commit()
    if row:
        return True
    try:
        stamp = datetime.fromisoformat(moved)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - stamp < timedelta(minutes=2)
    except ValueError:
        return False


async def _payment_mode_switched(
    orchestrator: Any,
    db: Session,
    workflow: Any,
    active_session: Any,
    lead: dict[str, Any],
    lead_id: int,
) -> bool:
    """The agent changed Payment Mode in Bitrix (e.g. Card -> Cash) after a link was sent
    and pressed Generate Payment Link again, before the customer paid or chose a method.

    Then the old link no longer matches what the agent arranged: cancel it (and an
    untouched cash case) so a new one is made for the new mode. Nothing changes once
    the customer has picked a method on the link or the mode is blank.
    """
    from app.models.cash_collection import (
        STATUS_CANCELLED,
        STATUS_CLAIMED,
        STATUS_OPEN,
        CashCollection,
    )
    from app.models.payment_session import CHANNEL_ONLINE
    from app.services.payment_mode import (
        is_payment_mode_blank,
        resolve_session_channel_from_bitrix,
    )

    settings = get_settings()
    number = int(getattr(active_session, "installment_number", None) or 1)
    if getattr(active_session, "customer_payment_mode", None):
        return False  # the customer already chose how to pay on the link
    if is_payment_mode_blank(lead, installment_number=number, settings=settings):
        return False
    try:
        wanted = await resolve_session_channel_from_bitrix(
            lead,
            installment_number=number,
            settings=settings,
            bitrix=orchestrator.bitrix,
            allow_cross_installment_fallback=False,
        )
    except Exception:
        logger.exception("Could not read Payment Mode for lead %s", lead_id)
        return False
    current = (getattr(active_session, "channel", None) or CHANNEL_ONLINE).strip().lower()
    if not wanted or str(wanted).strip().lower() == current:
        return False

    claimed = db.scalars(
        select(CashCollection.id).where(
            CashCollection.workflow_id == workflow.id,
            CashCollection.status == STATUS_CLAIMED,
        )
    ).first()
    if claimed:
        return False  # Finance is already collecting the cash: leave it alone

    expired = orchestrator.session_service.expire_active_sessions_for_workflow(workflow)
    cancelled = 0
    for case in db.scalars(
        select(CashCollection).where(
            CashCollection.workflow_id == workflow.id,
            CashCollection.status == STATUS_OPEN,
        )
    ).all():
        case.status = STATUS_CANCELLED
        cancelled += 1
    db.commit()
    logger.info(
        "Payment mode changed in Bitrix before payment | lead=%s %s -> %s | "
        "links cancelled=%s cash cases cancelled=%s",
        lead_id, current, wanted, expired, cancelled,
    )
    try:
        await orchestrator.bitrix.add_timeline_comment(
            entity_type="LEAD",
            entity_id=int(lead_id),
            comment=(
                f"Payment mode changed to {str(wanted).replace('_', ' ')} before payment. "
                "The previous payment link is cancelled; the new one follows."
            ),
        )
    except Exception:
        logger.exception("Mode-change comment failed | lead=%s", lead_id)
    return True


def _lead_summary(lead: dict[str, Any]) -> dict[str, Any]:
    email = None
    emails = lead.get("EMAIL") or []
    if isinstance(emails, list) and emails:
        email = emails[0].get("VALUE")
    phone = None
    phones = lead.get("PHONE") or []
    if isinstance(phones, list) and phones:
        phone = phones[0].get("VALUE")
    return {
        "title": lead.get("TITLE") or "-",
        "stage": lead.get("STATUS_ID") or "-",
        "opportunity": lead.get("OPPORTUNITY") or "0",
        "currency": lead.get("CURRENCY_ID") or "-",
        "email": email or "-",
        "phone": phone or "-",
        "name": " ".join(
            p for p in (lead.get("NAME"), lead.get("LAST_NAME")) if p
        ).strip()
        or "-",
    }


def _deal_summary(deal: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": deal.get("TITLE") or "-",
        "stage": deal.get("STAGE_ID") or "-",
        "opportunity": deal.get("OPPORTUNITY") or "-",
        "currency": deal.get("CURRENCY_ID") or "-",
    }


def _log_bitrix_entity(entity_type: str, entity_id: int, payload: dict[str, Any]) -> None:
    """Log a short CRM summary; full payload only when LOG_BITRIX_PAYLOADS=true."""
    settings = get_settings()
    if entity_type == "lead":
        summary = _lead_summary(payload)
        # Only leads at the payment stage matter; the rest is background chatter.
        at_payment_stage = str(payload.get("STATUS_ID") or "") == settings.bitrix_lead_payment_stage_id
    elif entity_type == "deal":
        summary = _deal_summary(payload)
        at_payment_stage = True
    else:
        summary = {"keys": len(payload)}
        at_payment_stage = True

    log = logger.info if at_payment_stage else logger.debug
    log(
        "Bitrix %s fetched id=%s title=%s stage=%s amount=%s %s email=%s",
        entity_type,
        entity_id,
        summary.get("title", "-"),
        summary.get("stage", "-"),
        summary.get("opportunity", "-"),
        summary.get("currency", "-"),
        summary.get("email", "-"),
    )

    if not settings.log_bitrix_payloads:
        return
    # Opt-in dump for deep debugging only — keep it short in the main log stream.
    logger.debug(
        "Bitrix %s full payload id=%s keys=%s payload=%s",
        entity_type,
        entity_id,
        sorted(payload.keys()),
        json.dumps(_redact_sensitive(payload), default=str, ensure_ascii=False)[:4000],
    )


def _expand_bracket_keys(flat: dict[str, Any]) -> dict[str, Any]:
    """Turn Bitrix form keys like data[FIELDS][ID] into nested dicts."""
    nested: dict[str, Any] = {}
    for raw_key, value in flat.items():
        if "[" not in raw_key:
            nested[raw_key] = value
            continue

        head, _, rest = raw_key.partition("[")
        parts = [head] + [segment.rstrip("]") for segment in rest.split("[") if segment]
        cursor = nested
        for part in parts[:-1]:
            existing = cursor.get(part)
            if not isinstance(existing, dict):
                existing = {}
                cursor[part] = existing
            cursor = existing
        cursor[parts[-1]] = value
    return nested


async def _read_payload(request: Request) -> dict[str, Any]:
    """Bitrix outbound webhooks post form-encoded data; dev/tests post JSON."""
    content_type = (request.headers.get("content-type") or "").lower()

    if "application/json" in content_type:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        return payload if isinstance(payload, dict) else {}

    form = await request.form()
    if form:
        return _expand_bracket_keys({key: form[key] for key in form.keys()})

    try:
        payload = await request.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _authorize(request: Request, payload: dict[str, Any]) -> None:
    """Accept Bitrix application token, header secret, or query token.

    Business Process Outbound webhook often cannot set custom headers, so the
    Handler URL may include ``?token=<BITRIX_WEBHOOK_SECRET>``.

    Empty secret is allowed only outside production (local/tests). In production
    an empty secret rejects all Bitrix webhooks instead of skipping auth.
    """
    settings = get_settings()
    expected = (settings.bitrix_webhook_secret or "").strip()
    if not expected:
        env = (settings.app_env or "").strip().lower()
        if env in {"production", "prod"}:
            logger.error(
                "BITRIX_WEBHOOK_SECRET is empty while APP_ENV=%s — rejecting webhook",
                settings.app_env,
            )
            raise HTTPException(
                status_code=503,
                detail="BITRIX_WEBHOOK_SECRET is not configured",
            )
        logger.warning(
            "BITRIX_WEBHOOK_SECRET empty — Bitrix webhook auth skipped (APP_ENV=%s)",
            settings.app_env or "development",
        )
        return

    auth = payload.get("auth") or {}
    application_token = auth.get("application_token") or payload.get("application_token")
    header_secret = request.headers.get("X-Webhook-Secret")
    query_token = request.query_params.get("token") or request.query_params.get("secret")

    for supplied in (application_token, header_secret, query_token):
        if supplied and hmac.compare_digest(str(supplied), expected):
            return

    logger.warning(
        "Bitrix webhook authentication rejected content_type=%s",
        request.headers.get("content-type"),
    )
    raise HTTPException(status_code=401, detail="Invalid webhook token")


def _extract_installment_number(request: Request, payload: dict[str, Any]) -> int | None:
    raw = (
        request.query_params.get("installment")
        or request.query_params.get("installment_number")
        or payload.get("installment")
        or payload.get("installment_number")
    )
    if raw in (None, ""):
        return None
    try:
        number = int(raw)
    except (TypeError, ValueError):
        return None
    return number if number >= 1 else None

def _fields(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        return {}
    fields = data.get("FIELDS") or data.get("fields") or {}
    return fields if isinstance(fields, dict) else {}


def _extract_entity_id(payload: dict[str, Any], *fallback_keys: str) -> int | None:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    candidates = [_fields(payload).get("ID"), data.get("ID")]
    candidates.extend(payload.get(key) for key in fallback_keys)
    for candidate in candidates:
        if candidate in (None, ""):
            continue
        try:
            return int(candidate)
        except (TypeError, ValueError):
            continue
    return None


def _automation_document(payload: dict[str, Any]) -> tuple[str | None, int | None]:
    """Read the record a CRM automation robot fired for.

    Automation webhooks carry no `event`/`data[FIELDS]`; they identify the record as
    document_id[] = ("crm", "CCrmDocumentLead", "LEAD_107").
    """
    raw = payload.get("document_id")
    if isinstance(raw, dict):
        parts = [raw[key] for key in sorted(raw, key=lambda k: str(k))]
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        return None, None

    for part in reversed([str(p) for p in parts if p]):
        prefix, _, number = part.partition("_")
        if not number.isdigit():
            continue
        kind = prefix.strip().upper()
        if kind in ("LEAD", "DEAL"):
            return kind, int(number)
    return None, None


def _extract_lead_id(payload: dict[str, Any]) -> int | None:
    lead_id = _extract_entity_id(payload, "lead_id")
    if lead_id:
        return lead_id
    kind, doc_id = _automation_document(payload)
    return doc_id if kind == "LEAD" else None


def _extract_deal_id(payload: dict[str, Any]) -> int | None:
    deal_id = _extract_entity_id(payload, "deal_id")
    if deal_id:
        return deal_id
    kind, doc_id = _automation_document(payload)
    return doc_id if kind == "DEAL" else None


def _extract_stage_id(payload: dict[str, Any]) -> str | None:
    fields = _fields(payload)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    stage_id = (
        fields.get("STAGE_ID")
        or fields.get("STATUS_ID")
        or data.get("STAGE_ID")
        or payload.get("stage_id")
    )
    return str(stage_id) if stage_id else None


async def _resolve_deal_stage(orchestrator: WorkflowOrchestrator, deal_id: int) -> tuple[str | None, dict[str, Any]]:
    """Bitrix rarely sends STAGE_ID on update, so read the current deal."""
    try:
        deal = await orchestrator.bitrix.get_deal(deal_id)
    except Exception:
        logger.exception("Failed to fetch Bitrix deal %s", deal_id)
        return None, {}
    _log_bitrix_entity("deal", deal_id, deal)
    stage_id = deal.get("STAGE_ID")
    return (str(stage_id) if stage_id else None), deal


async def _fetch_lead(orchestrator: WorkflowOrchestrator, lead_id: int) -> dict[str, Any]:
    """Fetch the complete current lead; webhook fields are not authoritative."""
    try:
        lead = await orchestrator.bitrix.get_lead(lead_id)
    except Exception as exc:
        logger.exception("Failed to fetch Bitrix lead %s", lead_id)
        raise HTTPException(status_code=502, detail="Could not fetch lead from Bitrix") from exc
    _log_bitrix_entity("lead", lead_id, lead)
    return lead


@router.post("/bitrix24/installment-due")
async def bitrix24_installment_due(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Bitrix BP Outbound webhook: wake on installment due (−1 day), issue Paymob link + email.

    Handler URL example (paste into Bitrix Outbound webhook activity)::

        {PUBLIC_BASE_URL}/webhooks/bitrix24/installment-due?deal_id={=Document:ID}&installment=2&token={BITRIX_WEBHOOK_SECRET}

    ``document_id`` from Bitrix BP/robot payloads is also accepted when ``deal_id`` is omitted.
    """
    from app.services.reminder_service import ReminderService

    request_id = uuid4().hex[:12]
    payload = await _read_payload(request)
    _authorize(request, payload)

    deal_id = None
    raw_deal = request.query_params.get("deal_id") or payload.get("deal_id")
    if raw_deal not in (None, ""):
        try:
            deal_id = int(raw_deal)
        except (TypeError, ValueError):
            deal_id = None
    if not deal_id:
        deal_id = _extract_deal_id(payload)

    installment_number = _extract_installment_number(request, payload)
    logger.info(
        "Bitrix installment-due webhook | request_id=%s deal_id=%s installment=%s",
        request_id,
        deal_id or "-",
        installment_number or "auto",
    )
    if not deal_id:
        return {"status": "ignored", "reason": "missing_deal_id", "request_id": request_id}

    try:
        db.commit()
        result = await ReminderService(db).process_bitrix_installment_due(
            deal_id,
            installment_number=installment_number,
        )
    except ValueError as exc:
        logger.warning(
            "Bitrix installment-due failed | request_id=%s deal_id=%s reason=%s",
            request_id,
            deal_id,
            exc,
        )
        return {
            "status": "error",
            "reason": str(exc),
            "deal_id": deal_id,
            "request_id": request_id,
        }
    except Exception:
        logger.exception(
            "Bitrix installment-due crashed | request_id=%s deal_id=%s",
            request_id,
            deal_id,
        )
        raise HTTPException(status_code=500, detail="Installment due processing failed")

    result["request_id"] = request_id
    result["deal_id"] = deal_id
    logger.info(
        "Bitrix installment-due result | request_id=%s deal_id=%s status=%s reason=%s "
        "installment=%s payment_url=%s",
        request_id,
        deal_id,
        result.get("status"),
        result.get("reason") or "-",
        result.get("installment_number") or installment_number or "-",
        (result.get("payment_url") or "-")[:80],
    )
    return result


@router.post("/bitrix24/finance-card")
async def bitrix24_finance_card(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Outbound webhook robot on the Finance pipeline's first stage: fill the new card.

        {PUBLIC_BASE_URL}/webhooks/bitrix24/finance-card?deal_id={{ID}}&token={BITRIX_WEBHOOK_SECRET}
    """
    from app.services.order_cards import finance_card_arrived

    payload = await _read_payload(request)
    _authorize(request, payload)
    raw = request.query_params.get("deal_id") or payload.get("deal_id")
    try:
        deal_id = int(raw)
    except (TypeError, ValueError):
        deal_id = _extract_deal_id(payload)
    if not deal_id:
        return {"status": "ignored", "reason": "missing_deal_id"}
    try:
        result = await finance_card_arrived(db, deal_id)
    except Exception:
        logger.exception("Bitrix finance-card webhook failed | deal=%s", deal_id)
        raise HTTPException(status_code=500, detail="Finance card processing failed")
    logger.info("Bitrix finance-card webhook | deal=%s result=%s", deal_id, result)
    return result


@router.post("/bitrix24")
async def bitrix24_webhook(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    request_id = uuid4().hex[:12]
    settings = get_settings()
    payload = await _read_payload(request)
    _authorize(request, payload)

    orchestrator = WorkflowOrchestrator(db)
    event = str(payload.get("event") or payload.get("EVENT") or "")
    action = str(payload.get("action") or payload.get("ACTION") or "")
    stage_id = _extract_stage_id(payload)
    # Every lead edit reaches us; stage-relevant lines are logged further down.
    logger.debug(
        "Bitrix webhook received request_id=%s event=%s action=%s content_type=%s",
        request_id,
        event or "-",
        action or "-",
        request.headers.get("content-type") or "-",
    )

    if action == "send_payment_link" or payload.get("send_payment_link"):
        deal_id = _extract_deal_id(payload)
        if not deal_id:
            logger.warning("Bitrix webhook ignored request_id=%s reason=missing_deal_id", request_id)
            return {"status": "ignored", "reason": "missing_deal_id"}
        try:
            db.commit()
            session = await orchestrator.initiate_payment_from_finance_deal(deal_id)
            logger.info(
                "Bitrix payment link processed request_id=%s source=button deal_id=%s session_id=%s",
                request_id,
                deal_id,
                session.id,
            )
            return {
                "status": "processed",
                "source": "finance_deal_button",
                "deal_id": deal_id,
                "payment_url": orchestrator.session_service.build_payment_url(session.token),
            }
        except CashCollectionQueued as exc:
            logger.info(
                "OK cash queued | request_id=%s deal_id=%s collection_id=%s",
                request_id,
                deal_id,
                exc.collection.id,
            )
            return {
                "status": "cash_queued",
                "deal_id": deal_id,
                "collection_id": exc.collection.id,
                "installment_number": exc.collection.installment_number,
                "due_amount": str(exc.collection.due_amount),
            }
        except ValueError as exc:
            logger.warning(
                "Bitrix payment link failed request_id=%s deal_id=%s reason=%s",
                request_id,
                deal_id,
                exc,
            )
            return {"status": "error", "reason": str(exc)}

    automation_kind, automation_id = _automation_document(payload)
    if automation_kind:
        logger.info(
            "Bitrix automation webhook | request_id=%s document=%s_%s",
            request_id,
            automation_kind,
            automation_id,
        )

    if (
        "lead" in event.lower()
        or payload.get("entity_type") == "lead"
        or automation_kind == "LEAD"
    ):
        lead_id = _extract_lead_id(payload)
        if not lead_id:
            logger.warning("Bitrix webhook ignored request_id=%s reason=missing_lead_id", request_id)
            return {"status": "ignored", "reason": "missing_lead_id"}

        lead = await _fetch_lead(orchestrator, lead_id)
        stage_id = str(lead.get("STATUS_ID") or "")
        summary = _lead_summary(lead)
        cross_sell_key = (settings.bitrix_field_lead_crosssell_key or "").strip()
        split_key = str(lead.get(cross_sell_key) or "").strip() if cross_sell_key else ""
        if split_key and await _drop_copied_split_key(
            db, orchestrator.bitrix, lead_id, cross_sell_key, split_key
        ):
            lead[cross_sell_key] = ""
        elif split_key:
            # A lead made by the cross-sell split is already paid for: it must never get
            # a payment link, whichever stage it lands in.
            logger.info("SKIP payment link | lead_id=%s reason=cross_sell_lead", lead_id)
            # The split's own leads are expected here: nothing to tell anyone.
            if db.scalar(select(LeadSplit.id).where(LeadSplit.split_key == split_key)) is None:
                await _explain_cross_sell_skip(
                    orchestrator.bitrix, lead_id, split_key,
                    at_payment_stage=stage_id == settings.bitrix_lead_payment_stage_id,
                )
            return {"status": "ignored", "reason": "cross_sell_lead", "lead_id": lead_id}
        if stage_id != settings.bitrix_lead_payment_stage_id:
            # Bitrix fires on every lead edit; only the payment stage is interesting.
            logger.debug(
                "SKIP payment link | lead_id=%s title=%s stage=%s (need %s) amount=%s %s | reason=wrong_stage",
                lead_id,
                summary["title"],
                stage_id or "-",
                settings.bitrix_lead_payment_stage_id,
                summary["opportunity"],
                summary["currency"],
            )
            # Remember the move away so a return to the payment stage counts as new.
            orchestrator.note_lead_stage(lead_id, stage_id)
            return {
                "status": "ignored",
                "reason": "not_payment_stage",
                "lead_id": lead_id,
                "stage_id": stage_id or None,
            }

        logger.info(
            "START generate-payment-link | lead_id=%s title=%s stage=%s amount=%s %s email=%s",
            lead_id,
            summary["title"],
            stage_id,
            summary["opportunity"],
            summary["currency"],
            summary["email"],
        )

        workflow = orchestrator.get_or_create_workflow(lead_id)
        # Re-announce only when the lead truly re-enters this stage (not on every edit/comment).
        previous_stage = workflow.bitrix_lead_stage_id or ""
        entered_stage = previous_stage != stage_id
        if _moved_into_stage_again(db, lead_id, lead):
            entered_stage = True
        if not settings.payment_readiness_block:
            await orchestrator.warn_before_payment_if_split_would_fail(workflow, lead)
        if entered_stage:
            # Open the admission-details popup now, so it is filled before the customer pays.
            try:
                from app.services.admission_service import AdmissionService

                await AdmissionService(db, settings, orchestrator.bitrix).prompt_at_payment_link(
                    lead_id, lead
                )
            except Exception:
                logger.exception("Admissions popup at Generate Payment Link failed | lead=%s", lead_id)
        active_session = orchestrator.session_service.get_active_session_for_workflow(workflow)
        if active_session and await _payment_mode_switched(
            orchestrator, db, workflow, active_session, lead, lead_id
        ):
            active_session = None  # the old link is cancelled: make one for the new mode
        if (
            active_session
            and entered_stage
            and int(getattr(active_session, "installment_number", None) or 1) > 1
            and not (workflow.amount_paid or 0)
        ):
            # Nothing is paid yet, so a link for a later instalment is wrong (it was built
            # from a plan that lost instalment 1). Drop it and rebuild from the lead.
            orchestrator.session_service.expire_active_sessions_for_workflow(workflow)
            logger.info(
                "Dropped link for instalment %s of an unpaid plan | lead=%s",
                active_session.installment_number,
                lead_id,
            )
            active_session = None
        if active_session:
            # Customer chooses payment mode on the link; do not replace the session
            # when Bitrix Payment Mode UF changes.
            await orchestrator.sync_workflow_from_lead(workflow, lead)
            payment_url = orchestrator.session_service.build_payment_url(
                active_session.token
            )
            # Our own timeline comments fire ONCRMLEADUPDATE. Without this
            # guard, force=True re-posts "Payment reminder" right after create.
            from datetime import datetime, timezone

            recently_commented = False
            if active_session.link_commented_at:
                commented_at = active_session.link_commented_at
                if commented_at.tzinfo is None:
                    commented_at = commented_at.replace(tzinfo=timezone.utc)
                recently_commented = (
                    datetime.now(timezone.utc) - commented_at
                ).total_seconds() < 600
            should_force = entered_stage and not recently_commented
            commented = await orchestrator.announce_payment_link(
                active_session,
                entity_type="LEAD",
                entity_id=lead_id,
                force=should_force,
            )
            orchestrator.note_lead_stage(lead_id, stage_id)
            logger.info(
                "SKIP new link | lead_id=%s title=%s | reason=link_already_active "
                "estimate_id=%s channel=%s commented=%s entered_stage=%s "
                "recently_commented=%s url=%s",
                lead_id,
                summary["title"],
                workflow.bitrix_estimate_id or "-",
                getattr(active_session, "channel", None) or "online",
                "yes" if commented else "already",
                entered_stage,
                recently_commented,
                payment_url,
            )
            return {
                "status": "ignored",
                "reason": "payment_link_already_active",
                "lead_id": lead_id,
                "payment_url": payment_url,
            }

        try:
            # Release the request DB connection before long Bitrix/Paymob work.
            db.commit()
            session = await orchestrator.initiate_payment_from_lead(lead_id, lead_data=lead)
        except PaymentNotReady as exc:
            orchestrator.note_lead_stage(lead_id, stage_id)
            return {
                "status": "not_ready",
                "lead_id": lead_id,
                "problems": exc.problems,
            }
        except PriceApprovalPending as exc:
            workflow = orchestrator.get_or_create_workflow(lead_id)
            orchestrator.note_lead_stage(lead_id, stage_id)
            logger.warning(
                "PENDING manager approval | lead_id=%s title=%s amount=%s estimate_id=%s "
                "approval_id=%s url=%s | %s",
                lead_id,
                summary["title"],
                summary["opportunity"],
                workflow.bitrix_estimate_id or "-",
                exc.approval_id,
                exc.approval_url,
                exc,
            )
            return {
                "status": "pending_approval",
                "reason": str(exc),
                "lead_id": lead_id,
                "estimate_id": workflow.bitrix_estimate_id,
                "approval_id": exc.approval_id,
                "approval_url": exc.approval_url,
            }
        except CashCollectionQueued as exc:
            logger.info(
                "OK cash queued | lead_id=%s title=%s collection_id=%s installment=%s amount=%s",
                lead_id,
                summary["title"],
                exc.collection.id,
                exc.collection.installment_number,
                exc.collection.due_amount,
            )
            return {
                "status": "cash_queued",
                "lead_id": lead_id,
                "collection_id": exc.collection.id,
                "installment_number": exc.collection.installment_number,
                "due_amount": str(exc.collection.due_amount),
            }
        except ValueError as exc:
            logger.warning(
                "FAIL payment link | lead_id=%s title=%s amount=%s | reason=%s",
                lead_id,
                summary["title"],
                summary["opportunity"],
                exc,
            )
            return {"status": "error", "reason": str(exc), "lead_id": lead_id}

        workflow = orchestrator.get_or_create_workflow(lead_id)
        orchestrator.note_lead_stage(lead_id, stage_id)
        payment_url = orchestrator.session_service.build_payment_url(session.token)
        logger.info(
            "OK payment link created | lead_id=%s title=%s stage=%s estimate_id=%s "
            "amount=%s %s email=%s url=%s",
            lead_id,
            summary["title"],
            stage_id,
            workflow.bitrix_estimate_id or "-",
            summary["opportunity"],
            summary["currency"],
            summary["email"],
            payment_url,
        )
        return {
            "status": "processed",
            "source": "lead_stage",
            "lead_id": lead_id,
            "stored_fields": len(lead),
            "payment_url": payment_url,
        }

    if (
        "deal" in event.lower()
        or payload.get("entity_type") == "deal"
        or automation_kind == "DEAL"
    ):
        deal_id = _extract_deal_id(payload)
        if not deal_id:
            logger.warning("Bitrix webhook ignored request_id=%s reason=missing_deal_id", request_id)
            return {"status": "ignored", "reason": "missing_deal_id"}

        # Always fetch the live deal so payment-link guard works even when
        # STAGE_ID arrived in the webhook payload (otherwise deal stays {}).
        payload_stage = stage_id
        fetched_stage, deal = await _resolve_deal_stage(orchestrator, deal_id)
        if not stage_id:
            stage_id = fetched_stage
        elif not deal:
            deal = {}

        # Bitrix-owned Lead→Sales: Sales pipeline outbound → create B2C Ops cards.
        sales_pipeline = str(settings.bitrix_sales_pipeline_id or "").strip()
        deal_category = str((deal or {}).get("CATEGORY_ID") or "").strip()
        if sales_pipeline and deal_category == sales_pipeline:
            # A new Sales card: give it and the order's money cards what the copy
            # robots do not (Invoice, a missing Payment Proof, a split order's totals).
            from app.services.order_cards import schedule_sales_card_fill

            schedule_sales_card_fill(deal_id)
        if (
            settings.bitrix_backend_b2c_ops_split
            and sales_pipeline
            and deal_category == sales_pipeline
        ):
            try:
                db.commit()
                result = await orchestrator.ensure_b2c_ops_from_sales_deal(deal_id)
            except Exception as exc:
                logger.exception(
                    "Sales→B2C Ops split failed | request_id=%s deal_id=%s",
                    request_id,
                    deal_id,
                )
                return {
                    "status": "error",
                    "reason": str(exc),
                    "deal_id": deal_id,
                    "request_id": request_id,
                }
            logger.info(
                "Sales→B2C Ops webhook | request_id=%s deal_id=%s status=%s reason=%s",
                request_id,
                deal_id,
                result.get("status"),
                result.get("reason") or "-",
            )
            result["request_id"] = request_id
            return result

        if stage_id != settings.bitrix_finance_generate_link_stage_id:
            logger.debug(
                "SKIP payment link | deal_id=%s stage=%s payload_stage=%s (need %s) | reason=wrong_stage",
                deal_id,
                stage_id or "-",
                payload_stage or "-",
                settings.bitrix_finance_generate_link_stage_id,
            )
            return {"status": "ignored", "reason": "not_generate_link_stage", "stage_id": stage_id}

        # ONCRMDEALUPDATE also fires for our own payment-link write; don't loop.
        # The link is written to the deal's own field (set_deal_payment_link).
        existing_link = deal.get(
            settings.bitrix_field_deal_payment_link or settings.bitrix_field_payment_link
        ) or deal.get(settings.bitrix_field_payment_link)
        if existing_link:
            try:
                workflow, _ = await orchestrator.resolve_workflow_for_bitrix_deal(deal_id)
            except ValueError:
                workflow = None
            active_session = (
                orchestrator.session_service.get_active_session_for_workflow(workflow)
                if workflow
                else None
            )
            if active_session:
                commented = await orchestrator.announce_payment_link(
                    active_session, entity_type="DEAL", entity_id=deal_id
                )
                logger.info(
                    "SKIP new link | deal_id=%s | reason=link_already_active commented=%s url=%s",
                    deal_id,
                    "yes" if commented else "already",
                    existing_link,
                )
                return {
                    "status": "ignored",
                    "reason": "payment_link_already_active",
                    "deal_id": deal_id,
                    "payment_url": existing_link,
                }

        try:
            # Release the request DB connection before long Bitrix/Paymob work.
            db.commit()
            session = await orchestrator.initiate_payment_from_finance_deal(deal_id)
            payment_url = orchestrator.session_service.build_payment_url(session.token)
            logger.info(
                "OK payment link created | deal_id=%s stage=%s url=%s",
                deal_id,
                stage_id,
                payment_url,
            )
            return {
                "status": "processed",
                "source": "finance_deal_stage",
                "deal_id": deal_id,
                "payment_url": payment_url,
            }
        except CashCollectionQueued as exc:
            logger.info(
                "OK cash queued | request_id=%s deal_id=%s collection_id=%s",
                request_id,
                deal_id,
                exc.collection.id,
            )
            return {
                "status": "cash_queued",
                "deal_id": deal_id,
                "collection_id": exc.collection.id,
                "installment_number": exc.collection.installment_number,
                "due_amount": str(exc.collection.due_amount),
            }
        except ValueError as exc:
            logger.warning(
                "Bitrix deal failed request_id=%s deal_id=%s reason=%s",
                request_id,
                deal_id,
                exc,
            )
            return {"status": "error", "reason": str(exc)}

    # Logged loudly: an unrecognised shape means a configured trigger is doing nothing.
    logger.warning(
        "Bitrix webhook ignored | request_id=%s reason=unhandled_event event=%s keys=%s",
        request_id,
        event or "-",
        sorted(payload.keys()),
    )
    return {"status": "ignored", "reason": "unhandled_event", "event": event}


@router.post("/paymob")
async def paymob_webhook(
    request: Request,
    db: Session = Depends(get_db),
    hmac: str | None = Header(default=None, alias="HMAC"),
) -> dict[str, Any]:
    request_id = uuid4().hex[:12]
    settings = get_settings()
    raw_body = await request.body()
    payload_format = "json"

    try:
        payload = json.loads(raw_body) if raw_body else {}
    except ValueError:
        payload_format = "form"
        form = await request.form()
        payload = _expand_bracket_keys(dict(form))

    if not isinstance(payload, dict) or not payload:
        logger.warning(
            "Paymob webhook ignored | request_id=%s reason=empty_or_invalid_body "
            "content_type=%s body_bytes=%s",
            request_id,
            request.headers.get("content-type") or "-",
            len(raw_body),
        )
        return {"status": "ignored", "reason": "empty_body"}

    # UAE Intention callbacks carry the HMAC in the JSON body; legacy uses header/query.
    if hmac:
        signature_source = "header"
        signature = hmac
    elif request.query_params.get("hmac"):
        signature_source = "query"
        signature = request.query_params["hmac"]
    elif payload.get("hmac"):
        signature_source = "body"
        signature = str(payload["hmac"])
    else:
        signature_source = "missing"
        signature = None

    obj = extract_transaction_obj(payload)
    intention = payload.get("intention") if isinstance(payload.get("intention"), dict) else {}
    ref = (
        ((obj.get("order") or {}).get("merchant_order_id") if isinstance(obj.get("order"), dict) else None)
        or intention.get("special_reference")
        or "-"
    )
    payload_shape = (
        "obj"
        if isinstance(payload.get("obj"), dict)
        else "transaction"
        if isinstance(payload.get("transaction"), dict)
        else "root"
    )
    logger.info(
        "Paymob webhook received | request_id=%s txn=%s ref=%s amount=%s %s "
        "success=%s pending=%s format=%s shape=%s signature=%s body_bytes=%s",
        request_id,
        obj.get("id") or "-",
        ref,
        obj.get("amount_cents") or "-",
        obj.get("currency") or "-",
        obj.get("success"),
        obj.get("pending"),
        payload_format,
        payload_shape,
        signature_source,
        len(raw_body),
    )

    if obj.get("id") is None:
        logger.warning(
            "Paymob webhook ignored | request_id=%s reason=not_a_transaction "
            "payload_keys=%s transaction_keys=%s",
            request_id,
            sorted(payload.keys()),
            sorted(obj.keys()),
        )
        return {"status": "ignored", "reason": "not_a_transaction"}

    if not signature:
        logger.warning(
            "Paymob webhook rejected | request_id=%s txn=%s reason=missing_hmac "
            "expected=header_query_or_body",
            request_id,
            obj.get("id"),
        )
        raise HTTPException(status_code=401, detail="Missing Paymob HMAC")

    orchestrator = WorkflowOrchestrator(db)
    try:
        workflow = await orchestrator.handle_paymob_payload(payload, signature)
    except ValueError as exc:
        logger.warning(
            "Paymob webhook rejected | request_id=%s txn=%s reason=%s",
            request_id,
            obj.get("id") or "-",
            exc,
        )
        if settings.log_paymob_payloads:
            # Opt-in: the raw body pins down which fields Paymob actually signed.
            logger.warning(
                "Paymob rejected raw body | request_id=%s body=%s",
                request_id,
                raw_body[:8000].decode("utf-8", "replace"),
            )
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except Exception:
        logger.exception(
            "Paymob webhook processing failed | request_id=%s txn=%s ref=%s",
            request_id,
            obj.get("id") or "-",
            ref,
        )
        raise

    if workflow is None:
        logger.info(
            "Paymob webhook ignored | request_id=%s txn=%s "
            "reason=failed_pending_or_duplicate success=%s pending=%s",
            request_id,
            obj.get("id") or "-",
            obj.get("success"),
            obj.get("pending"),
        )
        return {"status": "ignored", "reason": "no_successful_transaction_or_duplicate"}

    logger.info(
        "OK payment received | request_id=%s txn=%s lead_id=%s "
        "paid=%s remaining=%s status=%s",
        request_id,
        obj.get("id") or "-",
        workflow.bitrix_lead_id,
        workflow.amount_paid,
        workflow.remaining_balance,
        workflow.payment_status,
    )
    return {
        "status": "processed",
        "workflow_id": workflow.id,
        "amount_paid": str(workflow.amount_paid),
        "remaining_balance": str(workflow.remaining_balance),
        "zoho_invoice_id": workflow.zoho_invoice_id,
        "payment_status": workflow.payment_status,
    }


@router.get("/paymob")
async def paymob_webhook_get() -> dict[str, str]:
    return {"status": "ok", "message": "Paymob webhook endpoint is active"}


@router.post("/tabby")
async def tabby_webhook(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Tabby payment status webhooks (authorized → capture → Bitrix/Zoho)."""
    request_id = uuid4().hex[:12]
    settings = get_settings()
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body) if raw_body else {}
    except ValueError:
        logger.warning(
            "Tabby webhook ignored | request_id=%s reason=invalid_json",
            request_id,
        )
        return {"status": "ignored", "reason": "invalid_json"}

    if not isinstance(payload, dict) or not payload:
        return {"status": "ignored", "reason": "empty_body"}

    header_name = (settings.tabby_webhook_auth_header or "X-Tabby-Auth").strip()
    auth_header = request.headers.get(header_name) or request.headers.get(
        header_name.lower()
    )

    payment_id = str(payload.get("id") or "-")
    status = str(payload.get("status") or "-")
    order = payload.get("order") if isinstance(payload.get("order"), dict) else {}
    ref = str(order.get("reference_id") or "-")
    logger.info(
        "Tabby webhook received | request_id=%s payment=%s status=%s ref=%s",
        request_id,
        payment_id,
        status,
        ref,
    )

    orchestrator = WorkflowOrchestrator(db)
    try:
        workflow = await orchestrator.handle_tabby_webhook(
            payload, auth_header=auth_header
        )
    except ValueError as exc:
        logger.warning(
            "Tabby webhook rejected | request_id=%s payment=%s reason=%s",
            request_id,
            payment_id,
            exc,
        )
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except LookupError as exc:
        logger.warning(
            "Tabby webhook session missing | request_id=%s payment=%s reason=%s",
            request_id,
            payment_id,
            exc,
        )
        # Non-200 so Tabby retries until our session row is visible.
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception:
        logger.exception(
            "Tabby webhook processing failed | request_id=%s payment=%s ref=%s",
            request_id,
            payment_id,
            ref,
        )
        raise

    if workflow is None:
        return {"status": "ignored", "reason": "no_action_or_duplicate"}

    logger.info(
        "OK Tabby payment | request_id=%s payment=%s lead_id=%s paid=%s status=%s",
        request_id,
        payment_id,
        workflow.bitrix_lead_id,
        workflow.amount_paid,
        workflow.payment_status,
    )
    return {
        "status": "processed",
        "workflow_id": workflow.id,
        "amount_paid": str(workflow.amount_paid),
        "remaining_balance": str(workflow.remaining_balance),
        "payment_status": workflow.payment_status,
    }


@router.get("/tabby")
async def tabby_webhook_get() -> dict[str, str]:
    return {"status": "ok", "message": "Tabby webhook endpoint is active"}


@router.post("/tamara")
async def tamara_webhook(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Tamara order status webhooks (approved → authorise → capture → Bitrix/Zoho)."""
    request_id = uuid4().hex[:12]
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body) if raw_body else {}
    except ValueError:
        logger.warning(
            "Tamara webhook ignored | request_id=%s reason=invalid_json",
            request_id,
        )
        return {"status": "ignored", "reason": "invalid_json"}

    if not isinstance(payload, dict) or not payload:
        return {"status": "ignored", "reason": "empty_body"}

    # Tamara sends JWT as ?tamaraToken=… and Authorization: Bearer …
    auth_token = request.query_params.get("tamaraToken")
    if not auth_token:
        auth_header = request.headers.get("Authorization") or ""
        if auth_header.lower().startswith("bearer "):
            auth_token = auth_header[7:].strip()

    order_id = str(payload.get("order_id") or "-")
    event = str(payload.get("event_type") or "-")
    ref = str(payload.get("order_reference_id") or "-")
    logger.info(
        "Tamara webhook received | request_id=%s order=%s event=%s ref=%s",
        request_id,
        order_id,
        event,
        ref,
    )

    orchestrator = WorkflowOrchestrator(db)
    try:
        workflow = await orchestrator.handle_tamara_webhook(
            payload, auth_token=auth_token
        )
    except ValueError as exc:
        logger.warning(
            "Tamara webhook rejected | request_id=%s order=%s reason=%s",
            request_id,
            order_id,
            exc,
        )
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except LookupError as exc:
        logger.warning(
            "Tamara webhook session missing | request_id=%s order=%s reason=%s",
            request_id,
            order_id,
            exc,
        )
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception:
        logger.exception(
            "Tamara webhook processing failed | request_id=%s order=%s ref=%s",
            request_id,
            order_id,
            ref,
        )
        raise

    if workflow is None:
        return {"status": "ignored", "reason": "no_action_or_duplicate"}

    logger.info(
        "OK Tamara payment | request_id=%s order=%s lead_id=%s paid=%s status=%s",
        request_id,
        order_id,
        workflow.bitrix_lead_id,
        workflow.amount_paid,
        workflow.payment_status,
    )
    return {
        "status": "processed",
        "workflow_id": workflow.id,
        "amount_paid": str(workflow.amount_paid),
        "remaining_balance": str(workflow.remaining_balance),
        "payment_status": workflow.payment_status,
    }


@router.get("/tamara")
async def tamara_webhook_get() -> dict[str, str]:
    return {"status": "ok", "message": "Tamara webhook endpoint is active"}
