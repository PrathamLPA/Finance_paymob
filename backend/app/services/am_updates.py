"""Record a returning student's new purchase on their existing AM card.

bitrix-cleanup keeps one Account Management card per student and strips sale details
from it. What the account manager still needs to know is that the student bought again,
and what. After every paid sale that reaches Deal Won, if the student's contact already
had an AM card before this payment:

  * Timeline note (switch, default ON): "New purchase" with the courses, the amount paid
    of the total, and links to the lead and its Sales cards. bitrix-cleanup never clears
    timeline entries.
  * To-do for the AM (switch, default OFF): a follow-up task for the card's owner.

A brand-new student has no AM card yet (the win creates it), so nothing is written for
them. Each payment is recorded once.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.integrations.factory import get_bitrix_client
from app.models.app_setting import AppSetting
from app.models.customer_workflow import CustomerWorkflow

logger = logging.getLogger(__name__)

SETTING_NOTE = "am_purchase_note"  # default ON
SETTING_TODO = "am_purchase_todo"  # default OFF
AM_CATEGORY = "48"


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _bitrix_time(raw: Any) -> datetime | None:
    try:
        return _aware(datetime.fromisoformat(str(raw)))
    except (TypeError, ValueError):
        return None


class AmPurchaseUpdates:
    def __init__(self, db: Session, settings: Settings | None = None, bitrix: Any = None):
        self.db = db
        self.settings = settings or get_settings()
        self.bitrix = bitrix or get_bitrix_client(self.settings)

    def _flag(self, key: str, default: bool) -> bool:
        row = self.db.get(AppSetting, key)
        if row is None or row.value not in ("0", "1"):
            return default
        return row.value == "1"

    def switches(self) -> dict[str, bool]:
        return {
            "timeline_note": self._flag(SETTING_NOTE, True),
            "todo": self._flag(SETTING_TODO, False),
        }

    def set_switches(
        self, *, timeline_note: bool | None, todo: bool | None, staff_id: int | None
    ) -> dict[str, bool]:
        for key, value in ((SETTING_NOTE, timeline_note), (SETTING_TODO, todo)):
            if value is None:
                continue
            row = self.db.get(AppSetting, key)
            if row is None:
                row = AppSetting(key=key, value="")
                self.db.add(row)
            row.value = "1" if value else "0"
            row.updated_by_id = staff_id
        self.db.commit()
        return self.switches()

    async def record_purchase(
        self, workflow: CustomerWorkflow, *, paid_since: datetime | None = None
    ) -> dict[str, Any]:
        """Write the note / to-do on the student's existing AM card. Never raises."""
        switches = self.switches()
        if not (switches["timeline_note"] or switches["todo"]):
            return {"status": "off"}
        lead_id = int(workflow.bitrix_lead_id)
        try:
            lead = await self.bitrix.get_lead(lead_id)
            contact = str(lead.get("CONTACT_ID") or "")
            if contact in ("", "0"):
                return {"status": "no_contact"}
            cards = await self.bitrix.list_deals_in_category(
                category_id=AM_CATEGORY, contact_id=int(contact)
            )
            # Only a card that existed before this payment: a new student's card is
            # being made by the win itself right now.
            cutoff = _aware(paid_since or workflow.first_payment_at) or (
                datetime.now(timezone.utc) - timedelta(minutes=10)
            )
            older = [
                c for c in cards
                if (_bitrix_time(c.get("DATE_CREATE")) or cutoff) < cutoff
            ]
            if not older:
                return {"status": "new_student"}
            card = sorted(older, key=lambda c: int(c["ID"]))[0]

            from app.routers.b24_app import portal_host
            from app.services.admission_service import AdmissionService
            from app.services.course_cards import cards_for_lead

            from app.services import bought_courses

            # Everything on the order, including courses that moved to their own leads.
            courses = (
                bought_courses.names(self.db, lead_id)
                if bought_courses.active(self.settings) else []
            ) or [
                c["name"] for c in await AdmissionService(
                    self.db, self.settings, self.bitrix
                ).courses_on_lead(lead_id)
            ]
            portal = portal_host()
            sales_ids = [
                c.bitrix_deal_id for c in cards_for_lead(self.db, lead_id)
                if c.kind == "sales" and c.bitrix_deal_id
            ] or ([workflow.sales_deal_id] if workflow.sales_deal_id else [])
            currency = workflow.currency or "AED"
            student = str(lead.get("TITLE") or workflow.customer_name or f"Lead {lead_id}")
            lines = [
                f"Courses: {', '.join(courses) or 'see the lead'}",
                f"Paid: {workflow.amount_paid:,.2f} of {workflow.total_amount:,.2f} {currency}",
            ]
            if portal:
                lines.append(f"Lead: https://{portal}/crm/lead/details/{lead_id}/")
                for deal_id in sales_ids:
                    lines.append(f"Sales card: https://{portal}/crm/deal/details/{deal_id}/")
            text = "\n".join(lines)
            done: dict[str, Any] = {"status": "updated", "am_card": int(card["ID"])}
            if switches["timeline_note"]:
                await self.bitrix.add_timeline_note(
                    int(card["ID"]), title=f"New purchase: {student}", text=text
                )
                done["note"] = True
            if switches["todo"]:
                deadline = (datetime.now(timezone.utc) + timedelta(days=1)).strftime(
                    "%Y-%m-%dT%H:%M:%S+00:00"
                )
                await self.bitrix.add_deal_todo(
                    int(card["ID"]),
                    title=f"Follow up: {student} bought {', '.join(courses[:3]) or 'a new course'}",
                    description=text,
                    responsible_id=card.get("ASSIGNED_BY_ID"),
                    deadline=deadline,
                )
                done["todo"] = True
            logger.info("AM card updated for a repeat purchase | lead=%s %s", lead_id, done)
            return done
        except Exception:
            logger.exception("AM card not updated for repeat purchase | lead=%s", lead_id)
            return {"status": "failed"}
