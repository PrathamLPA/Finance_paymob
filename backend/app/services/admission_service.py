"""Admission details per course on a lead: show, save, prompt, hold Deal Won, fill Ops cards.

How it fits together:
  * The Admissions tab and popup read `lead_view` and write through `save`.
  * Bitrix sends the app every lead change. After one save's burst of events settles,
    `products_changed` compares the lead's courses with the last list it saw. Only a
    real change, made by a person on the pilot list, prompts that person; a course
    already filled is never asked for again.
  * The payment follow-up calls `hold_if_incomplete` just before Deal Won. While a
    course still has missing details it stops there (payment, invoice and receipt are
    already done) and the agent is told. The agent's last save releases it.
  * `lead_fields` and `deal_fields_for_rows` turn the saved details into Bitrix field
    values for the lead (before Deal Won) and for each course's B2C Ops card.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.integrations.factory import get_bitrix_client
from app.models.app_setting import AppSetting
from app.models.lead_admission import LeadAdmission, LeadAdmissionState
from app.services import admission_fields as af
from app.services import admission_push

logger = logging.getLogger(__name__)

SETTING_POPUP = "admissions_popup_enabled"
SETTING_PILOT = "admissions_pilot_user_ids"
SETTING_APP_TOKEN = "b24_app_application_token"
# Won or lost: the lead is finished, so it never asks for details.
CLOSED_LEAD_STAGES = {"CONVERTED", "JUNK"}

# product id -> (checked at, is an add-on such as a lab or study material)
_ADDON_CACHE: dict[int, tuple[float, bool]] = {}
_ADDON_TTL = 6 * 3600


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ids(raw: str | None) -> set[int]:
    out: set[int] = set()
    for part in str(raw or "").replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out


def _row_product_id(row: dict[str, Any]) -> int:
    raw = row.get("productId", row.get("PRODUCT_ID"))
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def _row_name(row: dict[str, Any]) -> str:
    return str(row.get("productName") or row.get("PRODUCT_NAME") or "").strip()


def product_key(row: dict[str, Any]) -> str:
    pid = _row_product_id(row)
    if pid:
        return f"p:{pid}"
    return "n:" + " ".join(_row_name(row).lower().split())[:250]


class AdmissionService:
    def __init__(self, db: Session, settings: Settings | None = None, bitrix: Any = None):
        self.db = db
        self.settings = settings or get_settings()
        self.bitrix = bitrix or get_bitrix_client(self.settings)

    # ── switches ──────────────────────────────────────────────────────────────
    def _setting(self, key: str) -> str | None:
        row = self.db.get(AppSetting, key)
        return None if row is None else (row.value or "")

    def _put_setting(self, key: str, value: str, staff_id: int | None = None) -> None:
        row = self.db.get(AppSetting, key)
        if row is None:
            row = AppSetting(key=key, value="")
            self.db.add(row)
        row.value = value
        row.updated_by_id = staff_id
        row.updated_at = _now()
        self.db.commit()

    @property
    def enabled(self) -> bool:
        return bool(self.settings.admissions_enabled)

    def popup_enabled(self) -> bool:
        value = self._setting(SETTING_POPUP)
        return self.enabled and (value is None or value == "1")

    def pilot_user_ids(self) -> set[int]:
        """Empty means everyone."""
        return _ids(self._setting(SETTING_PILOT))

    def skip_user_ids(self) -> set[int]:
        return _ids(self.settings.admissions_skip_user_ids)

    def may_prompt(self, user_id: int | None) -> bool:
        if not user_id or not self.popup_enabled():
            return False
        if int(user_id) in self.skip_user_ids():
            return False
        pilot = self.pilot_user_ids()
        return not pilot or int(user_id) in pilot

    def switches(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "popup_enabled": self.popup_enabled(),
            "pilot_user_ids": sorted(self.pilot_user_ids()),
            "hold_deal_won": bool(self.settings.admissions_hold_deal_won),
            "status_field": self.settings.bitrix_field_admission_status or "",
            "app_token_known": bool(
                (self.settings.b24_app_application_token or "").strip()
                or self._setting(SETTING_APP_TOKEN)
            ),
            **admission_push.stats(),
        }

    def set_switches(
        self, *, popup_enabled: bool | None, pilot_user_ids: list[int] | None, staff_id: int | None
    ) -> dict[str, Any]:
        if popup_enabled is not None:
            self._put_setting(SETTING_POPUP, "1" if popup_enabled else "0", staff_id)
        if pilot_user_ids is not None:
            clean = sorted({int(i) for i in pilot_user_ids if int(i) > 0})
            self._put_setting(SETTING_PILOT, ",".join(str(i) for i in clean), staff_id)
        return self.switches()

    # ── event token (trust on first use unless set in the environment) ────────
    def check_app_token(self, token: str) -> bool:
        import hmac

        token = (token or "").strip()
        if not token:
            return False
        configured = (self.settings.b24_app_application_token or "").strip()
        if configured:
            return hmac.compare_digest(token, configured)
        stored = self._setting(SETTING_APP_TOKEN)
        if stored:
            return hmac.compare_digest(token, stored)
        self._put_setting(SETTING_APP_TOKEN, token)
        logger.warning(
            "Admissions: first Bitrix app event accepted; its application token is now "
            "required for every event (set B24_APP_APPLICATION_TOKEN to pin it)"
        )
        return True

    # ── reading ───────────────────────────────────────────────────────────────
    async def _addon_ids(self, rows: list[dict[str, Any]]) -> set[int]:
        """Catalog products that are labs or study material (not courses of their own)."""
        from app.integrations.bitrix import CATALOG_PRODUCT_KIND_KEY, is_catalog_addon_kind

        now = time.monotonic()
        unknown = [
            row
            for row in rows
            if _row_product_id(row)
            and (
                _row_product_id(row) not in _ADDON_CACHE
                or now - _ADDON_CACHE[_row_product_id(row)][0] > _ADDON_TTL
            )
        ]
        if unknown:
            try:
                enriched = await self.bitrix.enrich_product_rows_with_catalog(unknown)
            except Exception:
                logger.warning("Admissions: could not read product types; treating all as courses")
                enriched = []
            for row in enriched:
                kind = str(row.get(CATALOG_PRODUCT_KIND_KEY) or "")
                _ADDON_CACHE[_row_product_id(row)] = (now, is_catalog_addon_kind(kind))
        return {pid for pid, (_, addon) in _ADDON_CACHE.items() if addon}

    async def courses_on_lead(self, lead_id: int) -> list[dict[str, Any]]:
        """The lead's courses, one per product (a course on the lead twice counts once)."""
        rows = await self.bitrix.list_product_rows(owner_type="L", owner_id=int(lead_id))
        rows = [r for r in rows if isinstance(r, dict) and (_row_product_id(r) or _row_name(r))]
        addons = await self._addon_ids(rows)
        courses: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            pid = _row_product_id(row)
            if pid and pid in addons:
                continue
            key = product_key(row)
            if key in seen:
                continue
            seen.add(key)
            courses.append({"key": key, "product_id": pid or None, "name": _row_name(row) or "Course"})
        return courses

    def records(self, lead_id: int) -> dict[str, LeadAdmission]:
        rows = self.db.scalars(
            select(LeadAdmission).where(LeadAdmission.lead_id == int(lead_id))
        ).all()
        return {row.product_key: row for row in rows}

    def state(self, lead_id: int) -> LeadAdmissionState:
        row = self.db.get(LeadAdmissionState, int(lead_id))
        if row is None:
            row = LeadAdmissionState(lead_id=int(lead_id))
            self.db.add(row)
            self.db.flush()
        return row

    def _course_entry(self, course: dict[str, Any], record: LeadAdmission | None) -> dict[str, Any]:
        values = dict(record.values or {}) if record else {}
        missing = af.missing(values)
        return {
            "key": course["key"],
            "product_id": course.get("product_id"),
            "name": course["name"],
            "values": values,
            "missing": missing,
            "complete": not missing,
            "updated_by": record.updated_by_name if record else None,
            "updated_at": record.updated_at.isoformat() if record and record.updated_at else None,
        }

    async def lead_view(self, lead_id: int, courses: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if courses is None:
            courses = await self.courses_on_lead(lead_id)
        records = self.records(lead_id)
        entries = [self._course_entry(c, records.get(c["key"])) for c in courses]
        on_lead = {c["key"] for c in courses}
        removed = [
            {"key": r.product_key, "name": r.product_name, "values": dict(r.values or {})}
            for key, r in records.items()
            if key not in on_lead and any(str(v).strip() for v in (r.values or {}).values())
        ]
        state = self.db.get(LeadAdmissionState, int(lead_id))
        return {
            "lead_id": int(lead_id),
            "fields": af.definitions(),
            "courses": entries,
            "removed": removed,
            "all_complete": bool(entries) and all(e["complete"] for e in entries),
            "missing_count": sum(1 for e in entries if not e["complete"]),
            "held_for_details": bool(state and state.hold_status == "held"),
        }

    # ── writing ───────────────────────────────────────────────────────────────
    async def save(
        self,
        lead_id: int,
        entries: list[dict[str, Any]],
        *,
        user_id: int | None,
        user_name: str | None,
    ) -> dict[str, Any]:
        courses = await self.courses_on_lead(lead_id)
        by_key = {c["key"]: c for c in courses}
        records = self.records(lead_id)
        errors: dict[str, dict[str, str]] = {}
        for entry in entries or []:
            key = str(entry.get("key") or "")
            course = by_key.get(key)
            if course is None:
                continue  # a course no longer on the lead
            values, field_errors = af.clean_values(entry.get("values") or {})
            if field_errors:
                errors[key] = field_errors
            record = records.get(key)
            if record is None:
                record = LeadAdmission(lead_id=int(lead_id), product_key=key, values={})
                self.db.add(record)
                records[key] = record
            # Only the fields that were sent change; a field sent blank is cleared.
            merged = dict(record.values or {})
            for spec in af.FIELDS:
                if spec.key in (entry.get("values") or {}):
                    if spec.key in values:
                        merged[spec.key] = values[spec.key]
                    elif spec.key not in field_errors:
                        merged.pop(spec.key, None)
            record.values = merged
            record.product_id = course.get("product_id")
            record.product_name = course["name"][:500]
            record.complete = not af.missing(merged)
            record.removed = False
            record.updated_by_id = user_id
            record.updated_by_name = (user_name or "")[:255] or None
            record.updated_at = _now()
        self.db.commit()
        view = await self.lead_view(lead_id, courses)
        await self.write_status(lead_id, view)
        released = False
        if view["all_complete"]:
            released = self._release_if_held(lead_id)
        view = await self.lead_view(lead_id, courses)
        view["errors"] = errors
        view["released"] = released
        logger.info(
            "Admissions saved | lead=%s by=%s courses=%s complete=%s released=%s",
            lead_id,
            user_id,
            len(courses),
            view["all_complete"],
            released,
        )
        return view

    def _status_text(self, view: dict[str, Any]) -> str:
        courses = view["courses"]
        if not courses or not view["all_complete"]:
            return ""
        return f"Complete - {len(courses)} of {len(courses)} course{'s' if len(courses) != 1 else ''}"

    async def write_status(self, lead_id: int, view: dict[str, Any]) -> None:
        """Fill the lead's "Admission details" field when every course is complete, and
        clear it otherwise, so Bitrix can require it at Deal Won. Written only on change."""
        code = (self.settings.bitrix_field_admission_status or "").strip()
        if not self.enabled or not code:
            return
        state = self.state(lead_id)
        text = self._status_text(view)
        if text == (state.status_text or ""):
            self.db.commit()
            return
        try:
            await self.bitrix.update_lead_fields(int(lead_id), {code: text})
            state.status_text = text
            state.updated_at = _now()
            self.db.commit()
        except Exception:
            self.db.rollback()
            logger.exception("Admissions: could not write the status field | lead=%s", lead_id)

    # ── product changes (from Bitrix lead events) ─────────────────────────────
    async def products_changed(self, lead_id: int, actor_id: int | None) -> dict[str, Any]:
        """Called once a save's events have settled. Prompts the person who saved."""
        courses = await self.courses_on_lead(lead_id)
        sig = "|".join(sorted(c["key"] for c in courses))
        state = self.state(lead_id)
        changed = sig != (state.products_sig or "")
        state.products_sig = sig[:4000]
        records = self.records(lead_id)
        on_lead = {c["key"] for c in courses}
        for key, record in records.items():
            record.removed = key not in on_lead
        self.db.commit()
        if not changed:
            return {"status": "unchanged", "lead_id": lead_id}

        view = await self.lead_view(lead_id, courses)
        await self.write_status(lead_id, view)
        missing = [c for c in view["courses"] if not c["complete"]]
        if not missing:
            return {"status": "complete", "lead_id": lead_id}
        if not self.settings.admissions_popup_on_save:
            # The popup belongs to Generate Payment Link (prompt_at_payment_link).
            return {"status": "not_prompted", "lead_id": lead_id, "reason": "popup_at_payment_link_only"}
        if not self.may_prompt(actor_id):
            return {"status": "not_prompted", "lead_id": lead_id, "actor": actor_id}
        if state.last_prompt_sig == sig and state.last_prompt_user_id == actor_id:
            return {"status": "already_prompted", "lead_id": lead_id}
        try:
            lead = await self.bitrix.get_lead(int(lead_id))
            if str(lead.get("STATUS_ID") or "").upper() in CLOSED_LEAD_STAGES:
                # An old lead edited after the sale: nothing to fill any more.
                return {"status": "closed_lead", "lead_id": lead_id}
        except Exception:
            logger.warning("Admissions: could not read lead stage | lead=%s", lead_id)
        sent = await self.prompt(lead_id, int(actor_id), missing, reason="products")
        state = self.state(lead_id)
        state.last_prompt_sig = sig[:4000]
        state.last_prompt_user_id = int(actor_id)
        state.last_prompt_at = _now()
        self.db.commit()
        return {"status": "prompted", "lead_id": lead_id, "delivery": sent}

    async def prompt_at_payment_link(self, lead_id: int, lead: dict[str, Any]) -> dict[str, Any]:
        """The lead has just entered Generate Payment Link: open the popup for the person
        who moved it if any course still needs its admission details, so they are filled
        before the customer pays. A popup only; it never blocks the payment link."""
        if not self.enabled:
            return {"status": "off"}
        if str(lead.get("STATUS_ID") or "").upper() in CLOSED_LEAD_STAGES:
            return {"status": "closed_lead"}
        actor = 0
        for code in ("MOVED_BY_ID", "MODIFY_BY_ID", "ASSIGNED_BY_ID"):
            value = str(lead.get(code) or "").strip()
            if value.isdigit() and int(value) > 0 and self.may_prompt(int(value)):
                actor = int(value)
                break
        if not actor:
            return {"status": "not_prompted"}
        courses = await self.courses_on_lead(int(lead_id))
        view = await self.lead_view(int(lead_id), courses)
        missing = [c for c in view["courses"] if not c["complete"]]
        if not missing:
            return {"status": "complete"}
        sent = await self.prompt(int(lead_id), actor, missing, reason="payment_link")
        state = self.state(int(lead_id))
        state.last_prompt_sig = "|".join(sorted(c["key"] for c in courses))[:4000]
        state.last_prompt_user_id = actor
        state.last_prompt_at = _now()
        self.db.commit()
        return {"status": "prompted", "delivery": sent}

    async def prompt(
        self, lead_id: int, user_id: int, missing: list[dict[str, Any]], *, reason: str
    ) -> str:
        """Open the popup in the agent's browser. If no tab is listening, the Generate
        Payment Link popup is kept for a few minutes; other prompts are not."""
        import uuid

        message = {
            "id": uuid.uuid4().hex[:12],
            "type": "admission_prompt",
            "lead_id": int(lead_id),
            "reason": reason,
            "courses": [c["name"] for c in missing][:10],
        }
        admission_push.drop_held(lead_id)
        if admission_push.publish(user_id, message):
            logger.info("Admissions: popup sent | lead=%s user=%s", lead_id, user_id)
            return "popup"
        # Popup only, never a Bitrix notification; the Admissions tab shows what is missing.
        if reason == "payment_link":
            admission_push.hold(user_id, message)
            logger.info(
                "Admissions: no open Bitrix tab, popup kept for %ss | lead=%s user=%s",
                admission_push.HOLD_SECONDS, lead_id, user_id,
            )
            return "held"
        logger.info("Admissions: no open Bitrix tab, no popup | lead=%s user=%s", lead_id, user_id)
        return "no_listener"

    async def held_prompts(self, user_id: int) -> list[dict[str, Any]]:
        """Popups kept while this agent was not connected, if they are still needed: the
        lead is still at Generate Payment Link and a course still has missing details."""
        ready = []
        for message in admission_push.held(user_id):
            lead_id = int(message["lead_id"])
            try:
                lead = await self.bitrix.get_lead(lead_id)
                missing = []
                if str(lead.get("STATUS_ID") or "") == self.settings.bitrix_lead_payment_stage_id:
                    view = await self.lead_view(lead_id)
                    missing = [c for c in view["courses"] if not c["complete"]]
            except Exception:  # noqa: BLE001 - kept, and tried again at the next ping
                logger.warning("Admissions: could not check kept popup | lead=%s", lead_id, exc_info=True)
                continue
            if not admission_push.take_held(user_id, message):
                continue
            if not missing:
                logger.info("Admissions: kept popup no longer needed | lead=%s user=%s", lead_id, user_id)
                continue
            logger.info("Admissions: popup sent after reconnect | lead=%s user=%s", lead_id, user_id)
            ready.append({**message, "courses": [c["name"] for c in missing][:10]})
        return ready

    # ── Deal Won hold ─────────────────────────────────────────────────────────
    async def hold_if_incomplete(self, lead_id: int) -> bool:
        """True = stop before Deal Won: a course on the lead has missing details."""
        if not (self.enabled and self.settings.admissions_hold_deal_won):
            return False
        try:
            view = await self.lead_view(lead_id)
        except Exception:
            # Never block a paid customer because Bitrix could not be read.
            logger.exception("Admissions: could not check details; not holding | lead=%s", lead_id)
            return False
        if not view["courses"] or view["all_complete"]:
            return False
        state = self.state(lead_id)
        first_hold = state.hold_status != "held"
        state.hold_status = "held"
        state.held_at = state.held_at if not first_hold else _now()
        self.db.commit()
        await self.write_status(lead_id, view)
        if first_hold:
            agent = None
            try:
                lead = await self.bitrix.get_lead(int(lead_id))
                agent = int(lead.get("ASSIGNED_BY_ID") or 0) or None
            except Exception:
                logger.warning("Admissions: could not read lead owner | lead=%s", lead_id)
            # Only the lead's owner, and only when they are in the pilot (or no pilot is set).
            if agent and self.may_prompt(agent):
                missing = [c for c in view["courses"] if not c["complete"]]
                await self.prompt(lead_id, agent, missing, reason="payment")
        logger.info(
            "Admissions: Deal Won held until details are complete | lead=%s missing=%s",
            lead_id,
            view["missing_count"],
        )
        return True

    def _release_if_held(self, lead_id: int) -> bool:
        state = self.db.get(LeadAdmissionState, int(lead_id))
        if state is None or state.hold_status != "held":
            return False
        state.hold_status = "releasing"
        self.db.commit()
        from app.services.background_jobs import open_session, spawn

        async def runner() -> list[str]:
            db = open_session()
            try:
                from app.services.workflow_orchestrator import WorkflowOrchestrator

                orchestrator = WorkflowOrchestrator(db, self.settings)
                return await orchestrator.release_admission_hold(int(lead_id))
            finally:
                db.close()

        try:
            spawn(f"admission:{lead_id}", "Finish Deal Won after admission details", runner)
        except RuntimeError:
            # No running event loop (only in synchronous tests): leave it for a retry.
            state.hold_status = "held"
            self.db.commit()
            return False
        return True

    def mark_released(self, lead_id: int, ok: bool) -> None:
        state = self.state(lead_id)
        state.hold_status = "released" if ok else "held"
        if ok:
            state.released_at = _now()
        self.db.commit()

    # ── values for Bitrix ─────────────────────────────────────────────────────
    async def lead_fields(self, lead_id: int) -> dict[str, Any]:
        """Lead Deal Won field values built from the courses' details ({} if none)."""
        if not self.enabled:
            return {}
        view = await self.lead_view(lead_id)
        courses = [(c["name"], c["values"]) for c in view["courses"] if c["values"]]
        if not courses:
            return {}
        enum_ids = await self.bitrix.get_entity_enum_ids("lead")
        return af.to_bitrix_fields(af.merge_for_lead(courses), entity="lead", enum_ids=enum_ids)

    async def deal_fields_for_rows(
        self, lead_id: int, rows: list[dict[str, Any]], *, currency: str = "AED"
    ) -> dict[str, Any]:
        """Deal field values for the Ops card that holds these product rows."""
        if not self.enabled or not lead_id:
            return {}
        records = self.records(lead_id)
        for row in rows or []:
            record = records.get(product_key(row))
            if record is not None and record.values:
                enum_ids = await self.bitrix.get_entity_enum_ids("deal")
                return af.to_bitrix_fields(
                    record.values, entity="deal", enum_ids=enum_ids, currency=currency
                )
        return {}

