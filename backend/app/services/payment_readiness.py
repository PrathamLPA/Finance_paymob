"""What a lead must have before a payment link, the approval and the split can go well.

Checked when the lead enters Generate Payment Link, before the estimate, the manager's
approval and the link, so a missing instalment date, an amount that does not add up, a
split that would fail or admission details that are still empty are fixed first, and the
manager only ever sees the final numbers.
"""

from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Any

logger = logging.getLogger(__name__)

# The same list is not posted on the lead twice within this many seconds.
REPEAT_SECONDS = 60


class PaymentNotReady(ValueError):
    """The lead is missing things; the payment link waits until they are filled."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("Not ready for a payment link:\n- " + "\n- ".join(self.problems))


async def problems_for(orchestrator: Any, workflow: Any, lead: dict[str, Any]) -> list[str]:
    """Everything still missing on this lead, as sentences an agent can act on.

    Nothing is checked once money has been paid: the plan, the split and the admission
    details were settled with the first payment.
    """
    if Decimal(workflow.amount_paid or 0) > 0:
        return []
    settings = orchestrator.settings
    found: list[str] = []

    # 1. The instalment plan: count, every amount, every due date after the first, and
    # amounts that add up to what the customer owes.
    from app.services.estimate_price_gate import evaluate_price_gate
    from app.services.installment_plan import (
        _installment_count,
        validate_installment_plan,
    )

    from app.services import bought_courses

    lead_id = int(workflow.bitrix_lead_id)
    if bought_courses.holds_order(orchestrator.db, settings, lead_id):
        bought = bought_courses.entries(orchestrator.db, lead_id)
        if not bought:
            found.append(
                "No course added yet. Add what the customer bought, with its amount, in the "
                "popup or the lead's Admissions tab."
            )
        unpriced = [e.product_name for e in bought if Decimal(e.price or 0) <= 0]
        if unpriced:
            found.append(
                "Type the amount in the Admissions form for: " + ", ".join(unpriced) + "."
            )

    payable = Decimal(workflow.total_amount or 0)
    if settings.bitrix_price_gate_enabled:
        # The total the price check will use: the courses being sold.
        try:
            rows = await bought_courses.order_rows(
                orchestrator.db, settings, orchestrator.bitrix, lead_id
            )
            if rows:
                total = evaluate_price_gate(rows, {}).total_payable
                if total and total > 0:
                    payable = Decimal(total)
        except Exception:
            logger.exception("Readiness: products not read | lead=%s", workflow.bitrix_lead_id)
    validation = validate_installment_plan(lead, settings, payable_total=payable)
    if validation.indicated:
        found.extend(validation.errors)  # includes: the instalments must add up to the total
    else:
        count = _installment_count(lead, settings) or 0
        if count >= 2:
            found.append(
                f"Number of installments is {count}, but no installment amounts or due dates "
                "are filled. Fill Installment 1 to "
                f"{count} (amount, and a due date for every one after the first)."
            )

    # 2. The cross-sell split: contact details and company name, labs linked to a course.
    try:
        from app.services.crosssell_split import CrossSellSplit

        found.extend(
            await CrossSellSplit(orchestrator.db, settings, orchestrator.bitrix).problems(
                workflow, lead
            )
        )
    except Exception:
        logger.exception("Readiness: split check failed | lead=%s", workflow.bitrix_lead_id)

    # 3. Admission details for every course.
    try:
        from app.services.admission_service import AdmissionService

        admissions = AdmissionService(orchestrator.db, settings, orchestrator.bitrix)
        if admissions.enabled:
            courses = await admissions.courses_on_lead(int(workflow.bitrix_lead_id))
            view = await admissions.lead_view(int(workflow.bitrix_lead_id), courses)
            names = [c["name"] for c in view["courses"] if not c["complete"]]
            if names:
                found.append(
                    "Admission details are missing for: "
                    + ", ".join(names)
                    + ". Fill them in the popup or the lead's Admissions tab."
                )
    except Exception:
        logger.exception("Readiness: admissions check failed | lead=%s", workflow.bitrix_lead_id)

    return found


async def post_once(orchestrator: Any, workflow: Any, problems: list[str]) -> None:
    """Say it on the lead's timeline, but not again within a minute for the same list."""
    import hashlib

    from app.models.app_setting import AppSetting

    lead_id = int(workflow.bitrix_lead_id)
    key = f"payment_readiness:{lead_id}"
    digest = hashlib.sha256("|".join(problems).encode("utf-8")).hexdigest()[:16]
    now = int(time.time())
    row = orchestrator.db.get(AppSetting, key)
    if row and row.value.startswith(digest + "|"):
        try:
            if now - int(row.value.split("|", 1)[1]) < REPEAT_SECONDS:
                return
        except ValueError:
            pass
    try:
        await orchestrator.bitrix.add_timeline_comment(
            entity_type="LEAD",
            entity_id=lead_id,
            comment=(
                "The payment link is not generated yet. Fix these first:\n- "
                + "\n- ".join(problems)
                + "\nThen move the lead out of Generate Payment Link and back in. "
                "The manager's approval, the link and the split use what the lead holds "
                "at that moment."
            ),
        )
    except Exception:
        logger.exception("Readiness: note not posted | lead=%s", lead_id)
    value = f"{digest}|{now}"
    if row is None:
        orchestrator.db.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    orchestrator.db.commit()
