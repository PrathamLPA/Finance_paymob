"""Tell the lead's responsible sales agent that the manager approved (Settings switch).

Off by default. When on, the agent gets a Bitrix notification and an email as soon as the
manager approves, so they can follow up on the payment. A failure here never stops the
payment link.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy.orm import Session

from app.models.app_setting import AppSetting

logger = logging.getLogger(__name__)

KEY = "approval_agent_notify"


def is_on(db: Session) -> bool:
    row = db.get(AppSetting, KEY)
    return bool(row and row.value == "1")


def set_on(db: Session, enabled: bool, staff_id: int | None) -> dict[str, Any]:
    row = db.get(AppSetting, KEY)
    if row is None:
        row = AppSetting(key=KEY, value="")
        db.add(row)
    row.value = "1" if enabled else "0"
    row.updated_by_id = staff_id
    db.commit()
    return {"enabled": enabled}


async def notify_approved(orchestrator: Any, approval: Any, lead: dict[str, Any]) -> dict[str, Any]:
    if not is_on(orchestrator.db):
        return {"status": "off"}
    lead_id = int(approval.bitrix_lead_id)
    try:
        agent_id = int(lead.get("ASSIGNED_BY_ID") or 0)
        if not agent_id:
            return {"status": "no_agent"}
        from app.routers.b24_app import portal_host

        title = str(lead.get("TITLE") or f"Lead {lead_id}").strip()
        kinds = " / ".join((approval.lines_payload or {}).get("approval_kinds") or ["price"])
        host = portal_host()
        link = f"https://{host}/crm/lead/details/{lead_id}/" if host else f"lead {lead_id}"
        text = (
            f"The manager approved {kinds} for {title} (lead {lead_id}).\n"
            f"Total {approval.total_payable} {approval.currency}.\n"
            f"The payment link is being generated now; it is on the lead's timeline.\n{link}"
        )
        agent = await orchestrator.bitrix.get_user(agent_id) or {}
        chat = await orchestrator.bitrix.notify_user(user_id=agent_id, message=text)
        emailed = False
        email = str(agent.get("EMAIL") or "").strip()
        if email:
            name = f"{agent.get('NAME') or ''} {agent.get('LAST_NAME') or ''}".strip() or None
            emailed = bool(await asyncio.to_thread(
                orchestrator.email.send_agent_payment_notice,
                to_email=email,
                agent_name=name,
                subject=f"Manager approved: {title} (lead {lead_id})",
                body=text,
            ))
        logger.info(
            "Approval notice to the agent | lead=%s agent=%s bitrix=%s email=%s",
            lead_id, agent_id, chat, emailed,
        )
        return {"status": "sent", "bitrix": bool(chat), "email": emailed}
    except Exception:
        logger.exception("Approval notice to the agent failed | lead=%s", lead_id)
        return {"status": "failed"}
