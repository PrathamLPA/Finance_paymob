"""The once-a-day payment check: send what is due and was not sent, then the reminders.

Bitrix automation rules send each installment on time. This catches what they missed
(app restarting, rule not run, card moved) and replaces the five-minute reminder scan.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models.app_setting import AppSetting
from app.models.customer_workflow import CustomerWorkflow
from app.services.installment_notices import DUBAI_TZ
from app.services.reminder_service import ReminderService

logger = logging.getLogger(__name__)

LAST_RUN = "daily_check_last_run"


async def run_if_due(
    db: Session, settings: Settings, now: datetime | None = None
) -> dict[str, Any] | None:
    """Run once per Dubai day, at or after the set hour. A run missed while the app
    was down happens as soon as it is back."""
    now = now or datetime.now(DUBAI_TZ)
    today = now.date().isoformat()
    row = db.get(AppSetting, LAST_RUN)
    if now.hour < settings.reminder_daily_hour or (row is not None and row.value == today):
        return None
    result = await run(db, settings)
    row = db.get(AppSetting, LAST_RUN)
    if row is None:
        row = AppSetting(key=LAST_RUN, value=today)
        db.add(row)
    row.value = today
    db.commit()
    logger.info("Daily payment check: %s", result)
    return result


async def run(db: Session, settings: Settings) -> dict[str, Any]:
    service = ReminderService(db, settings)
    workflows = db.scalars(
        select(CustomerWorkflow).where(CustomerWorkflow.finance_deal_id.is_not(None))
    ).all()
    checked = sent = errors = 0
    lost: set[int] = set()
    for workflow in workflows:
        if (workflow.total_amount or 0) <= 0 or workflow.remaining_balance <= 0:
            continue
        # Reminders switched off by hand stay off; paying the required share also
        # switches them off, and those orders still have installments to collect.
        if not workflow.reminders_enabled and not workflow.meets_required_percent(
            settings.payment_required_percent
        ):
            continue
        checked += 1
        workflow_id, deal_id = workflow.id, int(workflow.finance_deal_id)
        try:
            result = await service.process_bitrix_installment_due(deal_id)
            sent += result.get("status") == "processed"
            if result.get("reason") == "card_lost":
                lost.add(workflow_id)
        except Exception:
            db.rollback()
            errors += 1
            logger.exception("Daily check failed | workflow=%s deal=%s", workflow_id, deal_id)
    # After the installments, so a link just sent is not sent again as a reminder.
    reminders = await service.process_due_reminders(skip=lost)
    return {"checked": checked, "sent": sent, "errors": errors,
            "reminders": reminders.get("sent", 0)}
