"""Payment threshold evaluation and Bitrix stage unlock."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.integrations.base import PaymentSummary, share_of
from app.integrations.factory import get_bitrix_client
from app.models.customer_workflow import (
    STATUS_PAID,
    STATUS_THRESHOLD_MET,
    CustomerWorkflow,
)

logger = logging.getLogger(__name__)


class PaymentThresholdService:
    def __init__(self, db: Session, settings: Settings | None = None):
        self.db = db
        self.settings = settings or get_settings()
        self.bitrix = get_bitrix_client(self.settings)

    def refresh_status(self, workflow: CustomerWorkflow) -> str:
        status = workflow.derive_payment_status(self.settings.payment_required_percent)
        workflow.payment_status = status
        if status in (STATUS_THRESHOLD_MET, STATUS_PAID) and workflow.threshold_met_at is None:
            workflow.threshold_met_at = datetime.now(timezone.utc)
        if status in (STATUS_THRESHOLD_MET, STATUS_PAID):
            workflow.reminders_enabled = False
        return status

    async def fire_trigger(self, workflow: CustomerWorkflow, code: str) -> bool:
        """Run a Finance stage's trigger on the order's card. Never fails the caller."""
        if not workflow.finance_deal_id or not (code or "").strip():
            return False
        try:
            ran = await self.bitrix.trigger_deal(int(workflow.finance_deal_id), code)
        except Exception:
            logger.warning(
                "Finance trigger failed | deal=%s", workflow.finance_deal_id, exc_info=True
            )
            return False
        logger.info("Finance trigger | deal=%s ran=%s", workflow.finance_deal_id, ran)
        return ran

    async def move_to_half_paid(self, workflow: CustomerWorkflow) -> bool:
        """Move a Finance card that has not started yet to "50% payment done" once the
        required share is paid. Only forward: a later stage is never pulled back, and a
        fully paid card is left to the fully paid rules."""
        deal_id = workflow.finance_deal_id
        target = (self.settings.bitrix_finance_partial_paid_stage_id or "").strip()
        if not deal_id or not target or (workflow.total_amount or 0) <= 0:
            return False
        if workflow.remaining_balance <= 0 or not workflow.meets_required_percent(
            self.settings.payment_required_percent
        ):
            return False
        earlier = {
            self.settings.bitrix_finance_invoice_stage_id,
            self.settings.bitrix_finance_generate_link_stage_id,
        }
        if ":" in target:
            earlier.add(f"{target.split(':')[0]}:NEW")
        try:
            deal = await self.bitrix.get_deal(deal_id)
            if str(deal.get("STAGE_ID") or "") not in earlier:
                return False
            # The trigger moves the card where the team put it; without one (or if
            # Bitrix did not run it) the app sets the stage itself.
            if await self.fire_trigger(
                workflow, self.settings.bitrix_finance_half_paid_trigger_code
            ):
                return True
            await self.bitrix.set_deal_stage(deal_id, target)
        except Exception:
            logger.exception("Finance card not moved to %s | deal=%s", target, deal_id)
            return False
        logger.info("Finance card moved to %s | deal=%s", target, deal_id)
        return True

    async def apply_after_payment(
        self,
        workflow: CustomerWorkflow,
        *,
        latest_transaction_id: str | None,
    ) -> PaymentSummary:
        status = self.refresh_status(workflow)
        percentage = workflow.payment_percentage()
        summary = PaymentSummary(
            total_amount=workflow.total_amount,
            amount_paid=workflow.amount_paid,
            remaining_balance=workflow.remaining_balance,
            currency=workflow.currency,
            latest_transaction_id=latest_transaction_id,
            payment_percentage=percentage,
            payment_status=status,
        )

        deal_ids = workflow.related_bitrix_deal_ids()
        for deal_id in deal_ids:
            if not deal_id:
                continue
            try:
                await self.bitrix.update_deal_payment_summary(
                    deal_id, share_of(summary, workflow.deal_share(deal_id))
                )
            except Exception:
                logger.exception("Failed to update payment summary on deal %s", deal_id)

        # "FINANCE_THRESHOLD_MET" is the unset placeholder, not a stage in Bitrix.
        configured = (self.settings.bitrix_finance_threshold_met_stage_id or "").strip()
        if configured == "FINANCE_THRESHOLD_MET":
            await self.move_to_half_paid(workflow)
        elif status in (STATUS_THRESHOLD_MET, STATUS_PAID) and configured:
            target_deal = workflow.finance_deal_id or workflow.sales_deal_id
            if target_deal:
                try:
                    await self.bitrix.set_deal_stage(
                        target_deal,
                        self.settings.bitrix_finance_threshold_met_stage_id,
                    )
                    logger.info(
                        "Deal %s moved to stage %s (paid %s%%) finance=%s sales=%s",
                        target_deal,
                        self.settings.bitrix_finance_threshold_met_stage_id,
                        percentage,
                        workflow.finance_deal_id,
                        workflow.sales_deal_id,
                    )
                except Exception:
                    logger.exception("Failed to unlock deal %s", target_deal)

        if (workflow.total_amount or 0) > 0 and workflow.remaining_balance <= 0:
            await self.fire_trigger(
                workflow, self.settings.bitrix_finance_fully_paid_trigger_code
            )

        self.db.commit()
        self.db.refresh(workflow)
        return summary
