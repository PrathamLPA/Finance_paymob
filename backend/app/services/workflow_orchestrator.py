"""Central workflow orchestration."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.integrations.base import PaymentWebhookData
from app.integrations.factory import (
    get_bitrix_client,
    get_email_client,
    get_paymob_client,
    get_tabby_client,
    get_tamara_client,
)
from app.models.customer_workflow import CustomerWorkflow
from app.models.payment_session import (
    SESSION_COMPLETED,
    SOURCE_FINANCE_DEAL,
    SOURCE_LEAD,
    PaymentSession,
)
from app.models.payment_transaction import PaymentTransaction
from app.services.email_validation import invalid_email_comment, is_valid_email
from app.services.estimate_price_gate import (
    PriceGateResult,
    ProductLine,
    evaluate_price_gate,
    minimal_pricing_snapshot,
    pricing_snapshot_from_gate,
    product_rows_for_estimate,
    serialize_pricing_snapshot,
)
from app.services.installment_plan import (
    evaluate_installment_policy,
    installment_policy_payload,
    persist_installment_plan,
    resolve_first_charge_for_workflow,
    sync_installment_plan_from_lead,
    validate_installment_plan,
)
from app.services.invoice_service import InvoiceService
from app.services.paymob_mapper import apply_paymob_fields
from app.services.payment_session_service import PaymentSessionService
from app.services.payment_threshold_service import PaymentThresholdService
from app.services.price_approval_service import PriceApprovalPending, PriceApprovalService

logger = logging.getLogger(__name__)


def _bitrix_user_email_name(user: dict) -> tuple[str | None, str | None]:
    raw_email = user.get("EMAIL")
    email = None
    if isinstance(raw_email, str) and raw_email:
        email = raw_email
    elif isinstance(raw_email, list) and raw_email:
        first = raw_email[0]
        email = first.get("VALUE") if isinstance(first, dict) else str(first)
    name = " ".join(
        part for part in (user.get("NAME"), user.get("LAST_NAME")) if part
    ).strip() or None
    return (email or None, name)


def _format_price_lines(gate: PriceGateResult) -> str:
    if not gate.lines:
        return "none"
    parts = []
    for line in gate.lines:
        catalog = (
            f"{line.catalog_min_price:.2f}"
            if line.catalog_min_price is not None
            else "missing"
        )
        if line.catalog_min_price is None:
            status = "no_catalog"
        elif line.is_below_minimum:
            status = "below_min"
        else:
            status = "ok"
        parts.append(
            f"{line.product_name}[sell={line.compare_unit_price:.2f} min={catalog} qty={line.quantity:g} {status}]"
        )
    return "; ".join(parts)


class WorkflowOrchestrator:
    def __init__(self, db: Session, settings: Settings | None = None):
        self.db = db
        self.settings = settings or get_settings()
        self.bitrix = get_bitrix_client(self.settings)
        self.paymob = get_paymob_client(self.settings)
        self.tabby = get_tabby_client(self.settings)
        self.tamara = get_tamara_client(self.settings)
        self.email = get_email_client(self.settings)
        self.session_service = PaymentSessionService(db, self.settings)
        self.invoice_service = InvoiceService(db, self.settings)
        self.threshold_service = PaymentThresholdService(db, self.settings)
        self.approval_service = PriceApprovalService(db, self.settings)
        # Follow-up steps that failed during the last apply_recorded_payment call.
        self.last_problems: list[str] = []
        # Set when the slow steps were queued to run after the response.
        self.last_job_key: str | None = None

    def _problem(self, message: str) -> None:
        self.last_problems.append(message)

    def get_or_create_workflow(self, lead_id: int) -> CustomerWorkflow:
        from sqlalchemy.exc import IntegrityError

        workflow = self.db.scalar(
            select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == lead_id)
        )
        if workflow:
            return workflow

        workflow = CustomerWorkflow(bitrix_lead_id=lead_id)
        self.db.add(workflow)
        try:
            self.db.flush()
        except IntegrityError:
            self.db.rollback()
            workflow = self.db.scalar(
                select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == lead_id)
            )
            if not workflow:
                raise
        return workflow

    def note_lead_stage(self, lead_id: int, stage_id: str) -> None:
        """Track the lead's stage without creating a workflow for unrelated leads."""
        workflow = self.db.scalar(
            select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == lead_id)
        )
        if not workflow or workflow.bitrix_lead_stage_id == stage_id:
            return
        workflow.bitrix_lead_stage_id = stage_id
        self.db.commit()

    async def announce_payment_link(
        self,
        session: PaymentSession,
        *,
        entity_type: str,
        entity_id: int,
        force: bool = False,
    ) -> bool:
        """Comment the link on the CRM entity once per session, unless forced.

        Never posts a link that is already inactive. When a previous session was
        replaced, always force a fresh comment so Bitrix is not left with only a dead URL.
        """
        replaced = bool(getattr(session, "_replaced_previous_link", False))
        if replaced:
            force = True

        active = self.session_service.get_active_session_by_token(session.token)
        if not active:
            logger.warning(
                "SKIP Bitrix payment-link comment | token=%s... reason=session_not_active",
                session.token[:8],
            )
            return False

        if session.link_commented_at and not force:
            return False

        payment_url = self.session_service.build_payment_url(session.token)
        workflow = session.workflow
        minimum = workflow.minimum_due(self.settings.payment_required_percent)
        prefix = ""
        if replaced:
            prefix = (
                "Updated payment link (any earlier payment links for this record "
                "are no longer valid):\n"
            )
        elif force:
            prefix = "Payment reminder - current link:\n"
        comment = (
            f"{prefix}"
            f"Payment link: {payment_url}\n"
            f"Customer will choose payment method on the link "
            f"(Card, Tabby, Tamara, Website payment, Bank transfer, or Cash).\n"
            f"Outstanding: {workflow.remaining_balance:.2f} {workflow.currency}\n"
            f"Minimum payable now: {minimum:.2f} {workflow.currency}"
        )
        try:
            await self.bitrix.add_timeline_comment(
                entity_type=entity_type,
                entity_id=entity_id,
                comment=comment,
            )
        except Exception:
            logger.exception(
                "Failed to post payment link comment on Bitrix %s %s", entity_type, entity_id
            )
            return False

        session.link_commented_at = datetime.now(timezone.utc)
        self.db.commit()
        logger.info(
            "Payment link commented on Bitrix %s %s | token=%s... replaced=%s",
            entity_type.lower(),
            entity_id,
            session.token[:8],
            replaced,
        )
        return True

    async def queue_cash_with_intake_link(
        self,
        workflow: CustomerWorkflow,
        *,
        lead: dict[str, Any],
        due_amount: Decimal,
        installment_number: int,
        entity_type: str,
        entity_id: int,
        charge_source: str = "installment_1",
        amount_locked: bool = True,
        email_client: bool = True,
    ):
        """Enqueue Cash Desk item + email customer fill-details/terms link."""
        from app.models.payment_session import CHANNEL_CASH
        from app.services.cash_collection_service import (
            CashCollectionQueued,
            CashCollectionService,
        )

        expired = self.session_service.expire_active_sessions_for_workflow(
            workflow, exclude_channels={CHANNEL_CASH}
        )
        if expired:
            logger.info(
                "Expired %s payment session(s) before cash intake | lead_id=%s",
                expired,
                workflow.bitrix_lead_id,
            )

        cash = CashCollectionService(self.db, self.settings)
        collection = cash.enqueue_from_workflow(
            workflow,
            lead=lead,
            due_amount=due_amount,
            installment_number=installment_number,
        )

        session = await self.session_service.get_or_create_reusable_session(
            workflow,
            charge_amount=due_amount,
            charge_source=charge_source,
            amount_locked=amount_locked,
            installment_number=installment_number,
            channel=CHANNEL_CASH,
        )
        cash.link_payment_session(collection, session.id)
        # Re-check after session link (I2+ inherits form fill from first payment).
        details_ready = cash.inherit_details_from_prior_payment(collection, workflow) or (
            cash._collection_details_ready(collection)
        )
        payment_url = self.session_service.build_payment_url(session.token)

        if details_ready:
            comment = (
                f"Cash collection queued (Finance)\n"
                f"Installment {collection.installment_number}: "
                f"{collection.due_amount} {collection.currency}\n"
                f"Customer details already on file from the first payment "
                f"— no new form fill required.\n"
                f"Collect at the office desk and record it in Finance.\n"
                f"Reference link: {payment_url}"
            )
        else:
            comment = (
                f"Cash collection queued (Finance)\n"
                f"Installment {collection.installment_number}: "
                f"{collection.due_amount} {collection.currency}\n"
                f"Customer must fill name / email / phone and accept Terms first.\n"
                f"Fill-details link: {payment_url}\n"
                f"After that, pay at the office desk and record it in Finance."
            )
        try:
            await self.bitrix.add_timeline_comment(
                entity_type=entity_type,
                entity_id=entity_id,
                comment=comment,
            )
        except Exception:
            logger.exception(
                "Failed to comment cash intake on %s %s", entity_type, entity_id
            )

        # Link already posted in the cash comment above - avoid a second
        # "Payment reminder" comment that looks like an online Paymob link.
        session.link_commented_at = datetime.now(timezone.utc)
        self.db.commit()

        if email_client and workflow.customer_email:
            await asyncio.to_thread(
                self.email.send_cash_payment_notice,
                to_email=workflow.customer_email,
                customer_name=workflow.customer_name,
                payment_url=payment_url,
                installment_number=installment_number,
                amount=str(collection.due_amount),
                currency=collection.currency or workflow.currency or "AED",
                details_already_complete=details_ready,
            )
            workflow.last_reminder_at = datetime.now(timezone.utc)
            self.db.commit()

        logger.info(
            "Cash intake queued | lead_id=%s installment=%s collection_id=%s "
            "session=%s amount=%s emailed=%s details_ready=%s",
            workflow.bitrix_lead_id,
            installment_number,
            collection.id,
            session.id,
            collection.due_amount,
            bool(email_client and workflow.customer_email),
            details_ready,
        )
        raise CashCollectionQueued(collection)

    def get_workflow_by_finance_deal(self, finance_deal_id: int) -> CustomerWorkflow | None:
        return self.db.scalar(
            select(CustomerWorkflow).where(CustomerWorkflow.finance_deal_id == finance_deal_id)
        )

    def get_workflow_by_sales_deal(self, sales_deal_id: int) -> CustomerWorkflow | None:
        return self.db.scalar(
            select(CustomerWorkflow).where(CustomerWorkflow.sales_deal_id == sales_deal_id)
        )

    def get_workflow_by_lead(self, lead_id: int) -> CustomerWorkflow | None:
        return self.db.scalar(
            select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == lead_id)
        )

    async def resolve_workflow_for_bitrix_deal(
        self, deal_id: int
    ) -> tuple[CustomerWorkflow, dict]:
        """Find workflow for a Bitrix deal without requiring a pre-stored finance_deal_id.

        Order: DB finance/sales/b2c id → deal.LEAD_ID → Original Deal ID (Sales) →
        sibling/contact → live sync.
        Remembers ``finance_deal_id`` / ``sales_deal_id`` when discovered.
        """
        from app.integrations.bitrix import (
            lead_id_from_deal_fields,
            original_deal_id_from_deal_fields,
        )

        deal = await self.bitrix.get_deal(deal_id)
        if not isinstance(deal, dict):
            deal = {}

        # A cross-sell lead's card: the money is the parent order's, but the card must
        # never be remembered as the order's Sales or Finance card.
        parent_workflow = await self._parent_order_of_card(deal_id, deal)
        if parent_workflow is not None:
            return parent_workflow, deal

        workflow = (
            self.get_workflow_by_finance_deal(deal_id)
            or self.get_workflow_by_sales_deal(deal_id)
            or self.db.scalar(
                select(CustomerWorkflow).where(CustomerWorkflow.b2c_deal_id == deal_id)
            )
        )

        lead_id = lead_id_from_deal_fields(deal)
        if not workflow and lead_id:
            workflow = self.get_workflow_by_lead(lead_id)

        original_sales_id = original_deal_id_from_deal_fields(
            deal, self.settings.bitrix_field_original_deal_id
        )
        if not workflow and original_sales_id:
            workflow = self.get_workflow_by_sales_deal(original_sales_id)
            if not workflow:
                lead_id = await self._lead_id_from_sales_deal(original_sales_id)
                if lead_id:
                    workflow = self.get_workflow_by_lead(lead_id)

        if not workflow:
            lead_id = await self._resolve_lead_id_for_orphaned_deal(deal)
            if lead_id:
                workflow = self.get_workflow_by_lead(lead_id)

        if not workflow:
            raise ValueError(
                f"No workflow found for Bitrix deal {deal_id} "
                "(no matching finance/sales id, LEAD_ID, Original Deal ID, or Contact→lead link)"
            )

        dirty = False
        if original_sales_id and workflow.sales_deal_id != original_sales_id:
            workflow.sales_deal_id = original_sales_id
            dirty = True

        sales_pipeline = str(self.settings.bitrix_sales_pipeline_id or "").strip()
        category = str(deal.get("CATEGORY_ID") or "").strip()
        is_sales_pipeline = bool(sales_pipeline) and category == sales_pipeline
        if is_sales_pipeline:
            # Bitrix-created Sales deal — never stamp as finance_deal_id.
            if workflow.sales_deal_id != deal_id:
                workflow.sales_deal_id = deal_id
                dirty = True
            if workflow.finance_deal_id == deal_id:
                workflow.finance_deal_id = None
                dirty = True
        elif (
            workflow.finance_deal_id != deal_id
            and workflow.sales_deal_id != deal_id
            and workflow.b2c_deal_id != deal_id
        ):
            # Stamp finance only when this deal is not already known as sales/b2c.
            workflow.finance_deal_id = deal_id
            dirty = True
        elif (
            original_sales_id
            and workflow.finance_deal_id != deal_id
            and deal_id != original_sales_id
        ):
            workflow.finance_deal_id = deal_id
            dirty = True
        if dirty:
            self.db.commit()
            self.db.refresh(workflow)

        try:
            lead = await self.bitrix.get_lead(workflow.bitrix_lead_id)
            await self.sync_workflow_from_lead(workflow, lead)
            # Prefer deal PAYMENT INFO when the Finance card has been filled/copied.
            self._apply_deal_payment_overlay(workflow, deal)
        except Exception:
            logger.exception(
                "Live Bitrix sync failed for deal %s / lead %s — using stored workflow",
                deal_id,
                workflow.bitrix_lead_id,
            )

        return workflow, deal

    async def _parent_order_of_card(self, deal_id: int, deal: dict) -> CustomerWorkflow | None:
        """The parent's order when this deal belongs to a cross-sell lead, else None."""
        from app.integrations.bitrix import (
            lead_id_from_deal_fields,
            original_deal_id_from_deal_fields,
        )
        from app.models.lead_split import LeadSplit
        from app.services.split_amounts import parent_of

        if self.db.scalars(select(LeadSplit.id).limit(1)).first() is None:
            return None
        lead_id = lead_id_from_deal_fields(deal)
        if not lead_id:
            original = original_deal_id_from_deal_fields(
                deal, self.settings.bitrix_field_original_deal_id
            )
            if original and original != deal_id:
                lead_id = await self._lead_id_from_sales_deal(original)
        parent = parent_of(self.db, lead_id)
        return self.get_workflow_by_lead(parent) if parent else None

    async def _lead_id_from_sales_deal(self, sales_deal_id: int) -> int:
        from app.integrations.bitrix import lead_id_from_deal_fields

        try:
            sales = await self.bitrix.get_deal(sales_deal_id)
        except Exception:
            logger.exception(
                "Could not load Sales deal %s for Original Deal ID bridge",
                sales_deal_id,
            )
            return 0
        if not isinstance(sales, dict):
            return 0
        lead_id = lead_id_from_deal_fields(sales)
        if lead_id:
            logger.info(
                "Resolved Finance→Sales %s → lead %s via Original Deal ID",
                sales_deal_id,
                lead_id,
            )
        return lead_id

    async def _link_sales_deal_if_present(self, workflow: CustomerWorkflow) -> None:
        """Best-effort: crm.deal.list by LEAD_ID (no convert). Sales may not exist yet."""
        if workflow.sales_deal_id:
            return
        try:
            sales_id = await self.bitrix.find_sales_deal_id_for_lead(
                workflow.bitrix_lead_id
            )
        except Exception:
            logger.exception(
                "Sales deal lookup failed for lead %s",
                workflow.bitrix_lead_id,
            )
            return
        if not sales_id:
            return
        workflow.sales_deal_id = sales_id
        self.db.commit()
        self.db.refresh(workflow)
        logger.info(
            "Linked Sales deal %s to workflow for lead %s (lookup only)",
            sales_id,
            workflow.bitrix_lead_id,
        )

    async def _resolve_lead_id_for_orphaned_deal(self, deal: dict) -> int:
        """Bitrix tunnels often drop LEAD_ID — recover via Contact sibling Sales deal / leads."""
        from app.integrations.bitrix import lead_id_from_deal_fields

        contact_raw = deal.get("CONTACT_ID") or deal.get("contactId")
        try:
            contact_id = int(contact_raw) if contact_raw not in (None, "", "0", 0) else 0
        except (TypeError, ValueError):
            contact_id = 0
        if contact_id <= 0:
            return 0

        try:
            siblings = await self.bitrix.list_deals_by_contact(contact_id)
        except Exception:
            logger.exception(
                "Could not list deals for contact %s while resolving orphan deal",
                contact_id,
            )
            siblings = []
        for sibling in siblings:
            lead_id = lead_id_from_deal_fields(sibling)
            if lead_id and self.get_workflow_by_lead(lead_id):
                logger.info(
                    "Resolved orphan Bitrix deal via sibling deal %s → lead %s",
                    sibling.get("ID"),
                    lead_id,
                )
                return lead_id

        try:
            leads = await self.bitrix.list_leads_by_contact(contact_id)
        except Exception:
            logger.exception(
                "Could not list leads for contact %s while resolving orphan deal",
                contact_id,
            )
            leads = []
        # Prefer converted / most recent lead that already has a workflow.
        ranked = sorted(
            leads,
            key=lambda row: (
                0 if str(row.get("STATUS_ID") or "").upper() == "CONVERTED" else 1,
                -int(row.get("ID") or 0),
            ),
        )
        for lead in ranked:
            try:
                lead_id = int(lead.get("ID") or 0)
            except (TypeError, ValueError):
                lead_id = 0
            if lead_id and self.get_workflow_by_lead(lead_id):
                logger.info(
                    "Resolved orphan Bitrix deal via contact %s → lead %s",
                    contact_id,
                    lead_id,
                )
                return lead_id
        return 0

    def _apply_deal_payment_overlay(
        self, workflow: CustomerWorkflow, deal: dict
    ) -> None:
        """Refresh totals from the live Finance deal card when those UFs are set.

        Never lower ``amount_paid`` from Bitrix — a stale/empty UF would wipe
        payments already recorded from Paymob/Tabby/Tamara/cash/bank webhooks.
        """
        from app.integrations.bitrix import extract_amount

        from app.services.split_amounts import is_split_order

        # A split order's Sales cards hold one course's share each, so the app's own
        # figures are the order's and nothing is taken back from a card.
        split = is_split_order(self.db, workflow)
        from app.services import bought_courses

        typed = bought_courses.active(self.settings) and bool(
            bought_courses.entries(self.db, workflow.bitrix_lead_id or 0)
        )
        total = extract_amount(
            deal,
            fallback_field=self.settings.bitrix_field_lead_total_amount
            or self.settings.bitrix_field_total_amount,
        )
        if total > 0 and not split and not typed:
            workflow.total_amount = total

        paid_raw = deal.get(self.settings.bitrix_field_amount_paid) or deal.get(
            self.settings.bitrix_field_complete_paid_amount
        )
        if paid_raw not in (None, "", [], {}) and not split:
            try:
                from decimal import Decimal

                paid = Decimal(str(paid_raw).replace(",", "").split("|")[0].strip())
                if paid > workflow.amount_paid:
                    workflow.amount_paid = paid
                elif paid < workflow.amount_paid:
                    logger.warning(
                        "Ignoring Bitrix amount_paid overlay (%s) below DB paid (%s) "
                        "| workflow=%s deal=%s",
                        paid,
                        workflow.amount_paid,
                        workflow.id,
                        deal.get("ID") or deal.get("id") or "-",
                    )
            except Exception:
                pass

        email, name = self.bitrix.extract_customer_details(deal)
        if email:
            workflow.customer_email = email
        if name:
            workflow.customer_name = name
        self.db.commit()
        self.db.refresh(workflow)

    async def sync_workflow_from_lead(
        self,
        workflow: CustomerWorkflow,
        lead: dict | None = None,
    ) -> CustomerWorkflow:
        from app.services.split_amounts import is_split_order, order_view

        lead = lead or await self.bitrix.get_lead(workflow.bitrix_lead_id)
        # After a split the parent lead holds only its own course: the order's total
        # stays the stored one.
        if not is_split_order(self.db, workflow):
            from app.services import bought_courses

            if bought_courses.holds_order(
                self.db, self.settings, workflow.bitrix_lead_id
            ) and bought_courses.entries(self.db, workflow.bitrix_lead_id):
                # The lead's Amount belongs to the enquiry Products, not to the order.
                workflow.total_amount = bought_courses.total(self.db, workflow.bitrix_lead_id)
            else:
                workflow.total_amount = self.bitrix.extract_lead_amount(lead)
        email, name = await self.bitrix.resolve_customer_details(lead)
        previous_email = (workflow.customer_email or "").strip().lower()
        invalid_email_noted = False
        if email and not is_valid_email(email):
            await self._comment_invalid_customer_email(workflow, email)
            email = None
            invalid_email_noted = True
        new_email = (email or "").strip().lower()
        if new_email != previous_email and not invalid_email_noted:
            had_paymob_block = bool(workflow.last_paymob_failure_hash)
            workflow.last_paymob_failure_hash = None
            # Email changed after a Paymob block - retry on the next reminder scan.
            if had_paymob_block:
                interval_hours = max(int(self.settings.reminder_interval_hours or 24), 1)
                workflow.last_reminder_at = datetime.now(timezone.utc) - timedelta(
                    hours=interval_hours
                )
        workflow.customer_email = email
        workflow.customer_name = name
        phones = lead.get("PHONE") or []
        if isinstance(phones, list) and phones:
            workflow.customer_phone = phones[0].get("VALUE")
        elif isinstance(phones, str):
            workflow.customer_phone = phones
        # Prefer phone from linked Contact when lead PHONE is empty.
        if not workflow.customer_phone:
            contact_id = lead.get("CONTACT_ID") or lead.get("contactId")
            try:
                cid = int(contact_id) if contact_id not in (None, "", "0") else None
            except (TypeError, ValueError):
                cid = None
            if cid:
                try:
                    contact = await self.bitrix.get_contact(cid)
                    cphones = (contact or {}).get("PHONE") or []
                    if isinstance(cphones, list) and cphones:
                        workflow.customer_phone = cphones[0].get("VALUE")
                    elif isinstance(cphones, str):
                        workflow.customer_phone = cphones
                except Exception:
                    logger.exception(
                        "Could not load contact phone for lead %s contact %s",
                        workflow.bitrix_lead_id,
                        cid,
                    )
        workflow.currency = lead.get("CURRENCY_ID") or self.settings.default_currency
        workflow.bitrix_lead_stage_id = lead.get("STATUS_ID")
        workflow.bitrix_lead_payload = order_view(self.db, self.settings, workflow, lead)
        workflow.lead_synced_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(workflow)
        return workflow

    async def _enforce_price_gate_and_create_estimate(
        self,
        workflow: CustomerWorkflow,
        *,
        lead: dict | None = None,
    ) -> None:
        """On payment stage: compare catalog prices, create Estimate, then allow payment link."""
        lead_id = workflow.bitrix_lead_id
        if not self.settings.bitrix_price_gate_enabled:
            logger.info(
                "SKIP price gate + estimate | lead_id=%s reason=BITRIX_PRICE_GATE_ENABLED_false",
                lead_id,
            )
            return

        lead = lead or await self.bitrix.get_lead(lead_id)
        title = str(lead.get("TITLE") or lead.get("title") or f"Lead {lead_id}")
        currency = workflow.currency or self.settings.default_currency

        logger.info(
            "START payment-stage checks | lead_id=%s title=%s amount=%s %s gate=on",
            lead_id,
            title,
            workflow.total_amount,
            currency,
        )

        from app.services import bought_courses

        rows = await bought_courses.order_rows(self.db, self.settings, self.bitrix, lead_id)
        logger.info(
            "Products loaded | lead_id=%s count=%s",
            lead_id,
            len(rows),
        )

        catalog_prices: dict[int, Decimal] = {}
        for row in rows:
            raw_id = row.get("productId") if "productId" in row else row.get("PRODUCT_ID")
            try:
                product_id = int(raw_id or 0)
            except (TypeError, ValueError):
                product_id = 0
            if product_id <= 0 or product_id in catalog_prices:
                continue
            price = await self.bitrix.get_catalog_min_price(product_id)
            name = (
                row.get("productName")
                or row.get("PRODUCT_NAME")
                or f"product:{product_id}"
            )
            if price is not None:
                catalog_prices[product_id] = price
                logger.info(
                    "Catalog MIN_PRICE | lead_id=%s product_id=%s name=%s min=%s %s",
                    lead_id,
                    product_id,
                    name,
                    f"{price:.2f}",
                    currency,
                )
            else:
                logger.warning(
                    "Catalog MIN_PRICE missing | lead_id=%s product_id=%s name=%s",
                    lead_id,
                    product_id,
                    name,
                )

        gate = evaluate_price_gate(rows, catalog_prices)
        from app.services.enrollment_type import (
            apply_enrollment_type_to_gate,
            is_one_on_one_enrollment,
        )

        enrollment_one_one = is_one_on_one_enrollment(lead, self.settings)
        gate = apply_enrollment_type_to_gate(gate, lead, self.settings)
        if not rows and bought_courses.holds_order(self.db, self.settings, lead_id):
            gate.reason = (
                "No course added yet. Add what the customer bought in the Admissions form "
                "before generating a payment link."
            )
        comment = gate.summary_comment(currency=currency, amount_paid=workflow.amount_paid)
        logger.info(
            "Price comparison | lead_id=%s result=%s enrollment=%s total=%s "
            "catalog_min_total=%s lines=%s",
            lead_id,
            "PASS" if gate.ok else "FAIL",
            "one_one" if enrollment_one_one else "batch_or_unset",
            f"{gate.total_payable:.2f}",
            f"{gate.catalog_minimum_total:.2f}",
            _format_price_lines(gate),
        )
        if gate.reason and not gate.ok:
            logger.info(
                "Price comparison detail | lead_id=%s reason=%s",
                lead_id,
                gate.reason,
            )

        # A course row that is missing from the inventory/catalog is a business
        # approval case, not a hard failure. A completely empty product list
        # remains blocked because there is no course or sold amount to approve.
        if not gate.ok and not gate.lines:
            await self._post_gate_comment(
                workflow, comment, state_key=f"blocked|{comment}"
            )
            logger.warning(
                "FAIL payment-stage | lead_id=%s step=products_or_catalog reason=%s",
                lead_id,
                gate.reason,
            )
            raise ValueError(gate.reason)

        # Prefer product-derived total whenever we have product lines.
        if gate.total_payable > 0:
            workflow.total_amount = gate.total_payable
            if not workflow.pricing_snapshot or Decimal(workflow.amount_paid or 0) <= 0:
                # Frozen with the first payment; until then it follows the lead, so a
                # corrected amount is not overridden by an earlier attempt.
                workflow.pricing_snapshot = pricing_snapshot_from_gate(
                    gate, currency=currency
                )
            self.db.commit()
            self.db.refresh(workflow)

        # Always create/reuse Estimate once products are present (pass or below-min).
        await self._ensure_estimate_for_gate(
            workflow,
            lead=lead,
            gate_total=gate.total_payable,
            gate_tax=gate.tax_total,
            product_rows=product_rows_for_estimate(gate.lines),
            comment=comment,
            awaiting_approval=not gate.ok,
        )

        if not gate.ok:
            logger.info(
                "Estimate ready - awaiting discount approval | lead_id=%s estimate_id=%s",
                lead_id,
                workflow.bitrix_estimate_id,
            )
            policy = evaluate_installment_policy(
                lead,
                self.settings,
                payable_total=gate.total_payable or Decimal(workflow.total_amount or 0),
            )
            policy_payload = (
                installment_policy_payload(policy) if policy.needs_approval else None
            )
            already = self.approval_service.find_approved_match(
                workflow, gate, policy_payload
            )
            if already is not None:
                logger.info(
                    "OK payment-stage checks | lead_id=%s reuse approval_id=%s "
                    "(same courses and price already approved) next=send_payment_link",
                    lead_id,
                    already.id,
                )
                return
            approval = await self.approval_service.request_manager_approval(
                workflow,
                gate,
                lead=lead,
                installment_policy=policy_payload,
            )
            approval_url = self.approval_service.build_approval_url(approval.token)
            logger.warning(
                "PENDING manager approval | lead_id=%s estimate_id=%s approval_id=%s "
                "manager=%s selling=%s catalog_min=%s url=%s",
                lead_id,
                workflow.bitrix_estimate_id,
                approval.id,
                approval.manager_email,
                approval.total_payable,
                approval.catalog_minimum_total,
                approval_url,
            )
            if gate.missing_catalog:
                pending_prefix = "Course is not in the inventory/catalog. "
            elif gate.blocked_lines:
                pending_prefix = "Selling price is below the catalog minimum. "
            elif enrollment_one_one:
                pending_prefix = "Enrollment type is One-One. "
            else:
                pending_prefix = "Selling price is below the catalog minimum. "
            raise PriceApprovalPending(
                pending_prefix
                + f"Manager approval requested ({approval.manager_email}).",
                approval_url=approval_url,
                approval_id=approval.id,
            )

        logger.info(
            "OK payment-stage checks | lead_id=%s estimate_id=%s total=%s %s next=send_payment_link",
            lead_id,
            workflow.bitrix_estimate_id,
            gate.total_payable,
            currency,
        )

    async def _capture_first_payment_snapshots(
        self,
        workflow: CustomerWorkflow,
        *,
        lead: dict,
        skip_installment_policy: bool = False,
    ) -> None:
        """Freeze pricing once; refresh installment plan from Bitrix while unpaid."""
        currency = workflow.currency or self.settings.default_currency
        if not workflow.pricing_snapshot:
            workflow.pricing_snapshot = minimal_pricing_snapshot(
                currency=currency,
                total_payable=Decimal(workflow.total_amount or 0),
            )
            self.db.commit()
            self.db.refresh(workflow)

        validation = validate_installment_plan(
            lead,
            self.settings,
            payable_total=Decimal(workflow.total_amount or 0),
        )
        if validation.indicated and not validation.ok:
            # Already frozen unpaid plan: keep charging from it even if Bitrix was edited badly.
            if workflow.installments and Decimal(workflow.amount_paid or 0) <= 0:
                logger.warning(
                    "Bitrix installment plan invalid after freeze | lead_id=%s errors=%s",
                    workflow.bitrix_lead_id,
                    validation.errors,
                )
            else:
                message = (
                    "Installment plan is incomplete or invalid. Fix Bitrix installment "
                    "amounts and due dates before generating a payment link.\n"
                    + "\n".join(f"- {err}" for err in validation.errors)
                )
                try:
                    await self.bitrix.add_timeline_comment(
                        entity_type="LEAD",
                        entity_id=workflow.bitrix_lead_id,
                        comment=message,
                    )
                except Exception:
                    logger.exception(
                        "Failed to post installment validation comment on lead %s",
                        workflow.bitrix_lead_id,
                    )
                raise ValueError(message)

        sync_result = sync_installment_plan_from_lead(
            self.db,
            workflow,
            lead,
            self.settings,
            payable_total=Decimal(workflow.total_amount or 0),
        )
        if sync_result in ("created", "replaced", "cleared"):
            expired = self.session_service.expire_active_sessions_for_workflow(workflow)
            logger.info(
                "Installment plan %s from Bitrix | lead_id=%s expired_sessions=%s",
                sync_result,
                workflow.bitrix_lead_id,
                expired,
            )

        if skip_installment_policy:
            return

        policy = evaluate_installment_policy(
            lead,
            self.settings,
            payable_total=Decimal(workflow.total_amount or 0),
        )
        if not policy.needs_approval:
            return

        approval = await self.approval_service.request_manager_approval(
            workflow,
            gate=None,
            lead=lead,
            installment_policy=installment_policy_payload(policy),
        )
        approval_url = self.approval_service.build_approval_url(approval.token)
        logger.warning(
            "PENDING installment policy approval | lead_id=%s approval_id=%s "
            "manager=%s reasons=%s url=%s",
            workflow.bitrix_lead_id,
            approval.id,
            approval.manager_email,
            "; ".join(policy.reasons),
            approval_url,
        )
        raise PriceApprovalPending(
            (
                "Installment plan needs manager approval. "
                f"Manager approval requested ({approval.manager_email})."
            ),
            approval_url=approval_url,
            approval_id=approval.id,
        )

    async def _post_gate_comment(
        self, workflow: CustomerWorkflow, body: str, *, state_key: str
    ) -> bool:
        """Post a price-gate comment unless the same gate outcome was already posted.

        Each comment updates the lead, which fires ONCRMLEADUPDATE and re-runs this
        stage, so re-posting an unchanged outcome loops forever. The key describes the
        outcome rather than the wording, so the "created" and "already exists" variants
        of one estimate count as the same comment.
        """
        lead_id = workflow.bitrix_lead_id
        digest = hashlib.sha256(state_key.encode("utf-8")).hexdigest()
        if workflow.last_gate_comment_hash == digest:
            logger.info(
                "SKIP gate comment | lead_id=%s reason=unchanged_since_last_run",
                lead_id,
            )
            return False

        try:
            await self.bitrix.add_timeline_comment(
                entity_type="LEAD",
                entity_id=lead_id,
                comment=body,
            )
        except Exception:
            logger.exception("Failed to post price-gate comment on lead %s", lead_id)
            return False

        workflow.last_gate_comment_hash = digest
        self.db.commit()
        self.db.refresh(workflow)
        return True

    async def _ensure_estimate_for_gate(
        self,
        workflow: CustomerWorkflow,
        *,
        lead: dict,
        gate_total: Decimal,
        gate_tax: Decimal,
        product_rows: list[dict],
        comment: str,
        awaiting_approval: bool = False,
        post_timeline_comment: bool = True,
    ) -> None:
        lead_id = workflow.bitrix_lead_id
        currency = workflow.currency or self.settings.default_currency
        next_step = (
            "awaiting manager approval"
            if awaiting_approval
            else "payment link will be sent"
        )

        if workflow.bitrix_estimate_id:
            logger.info(
                "SKIP new estimate | lead_id=%s estimate_id=%s reason=already_exists next=%s",
                lead_id,
                workflow.bitrix_estimate_id,
                next_step,
            )
            if Decimal(workflow.amount_paid or 0) <= 0:
                # The agent may have corrected an amount since the estimate was made.
                try:
                    await self.bitrix.update_estimate(
                        workflow.bitrix_estimate_id,
                        currency=currency,
                        opportunity=gate_total,
                        tax_value=gate_tax,
                        product_rows=product_rows,
                        comments=comment,
                    )
                except Exception:
                    logger.exception(
                        "Estimate %s not refreshed | lead=%s", workflow.bitrix_estimate_id, lead_id
                    )
            # When awaiting approval, request_manager_approval posts the pending note.
            # Manager-approve path also skips (APPROVED comment is enough).
            if post_timeline_comment and not awaiting_approval:
                await self._post_gate_comment(
                    workflow,
                    (
                        f"{comment}\n\n"
                        f"Estimate already exists: #{workflow.bitrix_estimate_id}. "
                        f"{next_step.capitalize()}."
                    ),
                    state_key=f"{workflow.bitrix_estimate_id}|{next_step}|{comment}",
                )
            return

        contact_raw = lead.get("CONTACT_ID") or lead.get("contactId")
        try:
            contact_id = int(contact_raw) if contact_raw not in (None, "", "0") else None
        except (TypeError, ValueError):
            contact_id = None

        title = str(lead.get("TITLE") or lead.get("title") or f"Estimate for lead {lead_id}")
        logger.info(
            "Creating Bitrix estimate | lead_id=%s title=%s total=%s tax=%s products=%s",
            lead_id,
            title,
            f"{gate_total:.2f}",
            f"{gate_tax:.2f}",
            len(product_rows),
        )
        estimate_id = await self.bitrix.create_estimate(
            lead_id=lead_id,
            title=f"Estimate - {title}",
            currency=currency,
            opportunity=gate_total,
            tax_value=gate_tax,
            contact_id=contact_id,
            product_rows=product_rows,
            comments=comment,
        )
        workflow.bitrix_estimate_id = estimate_id
        self.db.commit()
        self.db.refresh(workflow)

        if post_timeline_comment:
            await self._post_gate_comment(
                workflow,
                f"{comment}\n\nEstimate #{estimate_id} created. {next_step.capitalize()}.",
                state_key=f"{estimate_id}|{next_step}|{comment}",
            )
        logger.info(
            "OK estimate created | lead_id=%s estimate_id=%s total=%s %s next=%s",
            lead_id,
            estimate_id,
            f"{gate_total:.2f}",
            currency,
            next_step,
        )

    async def initiate_payment_from_lead(
        self,
        lead_id: int,
        *,
        customer_email: str | None = None,
        customer_name: str | None = None,
        total_amount: Decimal | None = None,
        lead_data: dict | None = None,
        skip_price_gate: bool = False,
        skip_installment_policy: bool = False,
    ) -> PaymentSession:
        workflow = self.get_or_create_workflow(lead_id)
        explicit_override = (
            customer_email is not None
            and customer_name is not None
            and total_amount is not None
        )
        if explicit_override:
            workflow.customer_email = customer_email
            workflow.customer_name = customer_name
            workflow.total_amount = total_amount
            workflow.currency = self.settings.default_currency
            # Still pull phone from Bitrix when missing.
            if not workflow.customer_phone:
                try:
                    lead_for_phone = lead_data or await self.bitrix.get_lead(lead_id)
                    phones = (lead_for_phone or {}).get("PHONE") or []
                    if isinstance(phones, list) and phones:
                        workflow.customer_phone = phones[0].get("VALUE")
                    elif isinstance(phones, str):
                        workflow.customer_phone = phones
                except Exception:
                    logger.exception(
                        "Could not load phone for lead %s during payment init", lead_id
                    )
            self.db.commit()
            self.db.refresh(workflow)
        else:
            await self.sync_workflow_from_lead(workflow, lead_data)
            if not skip_price_gate:
                await self.ensure_ready_for_payment(workflow, lead_data)
                await self._enforce_price_gate_and_create_estimate(
                    workflow, lead=lead_data
                )

        if workflow.total_amount <= 0:
            raise ValueError(
                f"Lead {lead_id} has no payment amount - set OPPORTUNITY "
                f"(or BITRIX_FIELD_LEAD_AMOUNT) in Bitrix before requesting payment"
            )

        # Refresh from Bitrix before cash/online branching so Payment Mode is current.
        # Stale lead payloads caused Paymob emails when mode was Cash.
        try:
            fresh_lead = await self.bitrix.get_lead(lead_id)
            if fresh_lead:
                lead_data = fresh_lead
                workflow.bitrix_lead_payload = fresh_lead
                self.db.commit()
        except Exception:
            logger.exception(
                "Could not refresh Bitrix lead %s before payment-mode check", lead_id
            )

        lead = lead_data or workflow.bitrix_lead_payload or {}
        await self._capture_first_payment_snapshots(
            workflow,
            lead=lead,
            skip_installment_policy=skip_installment_policy,
        )

        plan = resolve_first_charge_for_workflow(
            workflow, lead=lead, settings=self.settings
        )
        if plan.amount <= 0:
            raise ValueError(
                f"Lead {lead_id} has no chargeable amount after installment resolution"
            )

        logger.info(
            "Charge plan | lead_id=%s source=%s amount=%s %s installment_1=%s "
            "installments=%s locked=%s",
            lead_id,
            plan.source,
            f"{plan.amount:.2f}",
            workflow.currency,
            f"{plan.installment_1:.2f}" if plan.installment_1 is not None else "-",
            plan.installment_count if plan.installment_count is not None else "-",
            plan.locked,
        )

        from app.services.installment_plan import charge_installment_number_for_workflow

        installment_number = charge_installment_number_for_workflow(workflow)
        if installment_number is None and plan.source == "installment_1":
            installment_number = 1
        return await self._open_session_from_bitrix_payment_mode(
            workflow,
            lead=lead,
            plan=plan,
            installment_number=installment_number,
            entity_type="LEAD",
            entity_id=lead_id,
            email_client=True,
        )

    async def _comment_missing_payment_mode(
        self,
        *,
        installment_number: int,
        entity_type: str,
        entity_id: int,
        payment_url: str | None = None,
    ) -> None:
        """Tell agents the installment Payment Mode UF is blank."""
        lines = [
            f"Payment Mode is not set for Installment {installment_number}.",
            "An online payment link was sent (Card / default Paymob methods).",
            "Set the Bitrix Payment Mode for this installment if Cash or Bank Transfer is required.",
        ]
        if payment_url:
            lines.append(f"Payment link: {payment_url}")
        try:
            await self.bitrix.add_timeline_comment(
                entity_type=entity_type,
                entity_id=entity_id,
                comment="\n".join(lines),
            )
        except Exception:
            logger.exception(
                "Failed to comment missing payment mode on %s %s",
                entity_type,
                entity_id,
            )

    async def _open_session_from_bitrix_payment_mode(
        self,
        workflow: CustomerWorkflow,
        *,
        lead: dict[str, Any],
        plan: Any,
        installment_number: int | None,
        entity_type: str,
        entity_id: int,
        email_client: bool = True,
        allow_cross_installment_fallback: bool = True,
        announce: bool = True,
        set_deal_payment_link: bool = False,
    ):
        """Create the payment session using Bitrix Payment Mode (not customer choice)."""
        from app.models.payment_session import CHANNEL_CASH
        from app.services.payment_mode import (
            is_payment_mode_blank,
            resolve_session_channel_from_bitrix,
        )

        number = installment_number or 1
        mode_blank = is_payment_mode_blank(
            lead, installment_number=number, settings=self.settings
        )
        channel = await resolve_session_channel_from_bitrix(
            lead,
            installment_number=number,
            settings=self.settings,
            bitrix=self.bitrix,
            allow_cross_installment_fallback=allow_cross_installment_fallback,
        )

        if channel == CHANNEL_CASH:
            await self.queue_cash_with_intake_link(
                workflow,
                lead=lead,
                due_amount=plan.amount,
                installment_number=number,
                entity_type=entity_type,
                entity_id=entity_id,
                charge_source=plan.source,
                amount_locked=plan.locked,
                email_client=email_client,
            )
            # queue_cash_with_intake_link always raises CashCollectionQueued
            raise AssertionError("cash intake should raise CashCollectionQueued")

        session = await self.session_service.get_or_create_reusable_session(
            workflow,
            charge_amount=plan.amount,
            charge_source=plan.source,
            amount_locked=plan.locked,
            installment_number=installment_number,
            channel=channel,
        )
        payment_url = self.session_service.build_payment_url(session.token)

        if mode_blank and session.link_commented_at is None:
            await self._comment_missing_payment_mode(
                installment_number=number,
                entity_type=entity_type,
                entity_id=entity_id,
                payment_url=payment_url,
            )

        if set_deal_payment_link and workflow.finance_deal_id:
            await self.bitrix.set_deal_payment_link(workflow.finance_deal_id, payment_url)

        if announce:
            await self.announce_payment_link(
                session, entity_type=entity_type, entity_id=entity_id
            )

        if email_client and workflow.customer_email:
            await asyncio.to_thread(
                self.email.send_payment_request,
                to_email=workflow.customer_email,
                customer_name=workflow.customer_name,
                payment_url=payment_url,
            )
            workflow.last_reminder_at = datetime.now(timezone.utc)
            self.db.commit()

        logger.info(
            "Payment link created | entity=%s %s channel=%s installment=%s "
            "mode_blank=%s token %s...",
            entity_type,
            entity_id,
            channel,
            number,
            mode_blank,
            session.token[:8],
        )
        return session

    async def complete_approved_payment(
        self,
        token: str,
        *,
        note: str | None = None,
        product_prices: list[dict] | None = None,
        installment_overrides: list[dict] | None = None,
    ) -> PaymentSession:
        """Manager approved - apply optional overrides, then send payment link."""
        logger.info("START manager approve | token=%s...", token[:8])
        approval = await self.approval_service.decide(token, approve=True, note=note)
        workflow = self.get_or_create_workflow(approval.bitrix_lead_id)
        lead = await self.bitrix.get_lead(approval.bitrix_lead_id)
        await self.sync_workflow_from_lead(workflow, lead)
        from app.services import approval_notice

        await approval_notice.notify_approved(self, approval, lead)

        payload = dict(approval.lines_payload or {})
        lines_raw = list(payload.get("lines") or [])
        price_map = {
            int(row.get("product_id") or 0): Decimal(str(row.get("selling_price") or "0"))
            for row in (product_prices or [])
            if int(row.get("product_id") or 0) > 0
        }
        line_price_map = {
            int(row.get("line_index") or 0): Decimal(
                str(row.get("selling_price") or "0")
            )
            for row in (product_prices or [])
            if int(row.get("line_index") or 0) > 0
        }
        if price_map or line_price_map:
            updated_lines = []
            for fallback_index, row in enumerate(lines_raw, start=1):
                product_id = int(row.get("product_id") or 0)
                line_index = int(row.get("line_index") or fallback_index)
                new_price = line_price_map.get(line_index) or price_map.get(product_id)
                if new_price is not None:
                    row = dict(row)
                    new_price = new_price.quantize(Decimal("0.01"))
                    row["selling_price"] = str(new_price)
                    catalog = row.get("catalog_min_price")
                    if catalog is not None:
                        catalog_dec = Decimal(str(catalog))
                        below = new_price < catalog_dec
                        row["below_minimum"] = below
                        row["discount_amount"] = (
                            str((catalog_dec - new_price).quantize(Decimal("0.01")))
                            if below
                            else None
                        )
                        row["status"] = "BELOW MIN" if below else "OK"
                    else:
                        row["below_minimum"] = False
                        row["status"] = "OK"
                updated_lines.append(row)
            lines_raw = updated_lines
            payload["lines"] = lines_raw
            payload["below_minimum_count"] = sum(
                1 for row in lines_raw if row.get("below_minimum")
            )
            payload["ok_count"] = len(lines_raw) - payload["below_minimum_count"]
            approval.lines_payload = payload

        product_lines: list[ProductLine] = []
        for row in lines_raw:
            catalog = row.get("catalog_min_price")
            # selling_price on the approval payload is Bitrix final/gross (compare price).
            gross = Decimal(str(row.get("selling_price") or "0"))
            ex_vat = row.get("selling_price_ex_vat")
            product_lines.append(
                ProductLine(
                    product_id=int(row.get("product_id") or 0),
                    product_name=str(row.get("product_name") or "Course"),
                    quantity=Decimal(str(row.get("quantity") or "1")),
                    selling_price=Decimal(str(ex_vat if ex_vat not in (None, "") else gross)),
                    tax_rate=Decimal(str(row.get("tax_rate") or "0")),
                    tax_included=True,
                    catalog_min_price=Decimal(str(catalog)) if catalog is not None else None,
                    unit_gross=gross if gross > 0 else None,
                )
            )

        if product_lines:
            snapshot = serialize_pricing_snapshot(
                product_lines,
                currency=approval.currency or self.settings.default_currency,
            )
            workflow.total_amount = Decimal(snapshot["total_payable"])
            workflow.pricing_snapshot = snapshot
            approval.total_payable = snapshot["total_payable"]
        else:
            workflow.total_amount = Decimal(approval.total_payable)
        workflow.currency = approval.currency or self.settings.default_currency
        self.db.commit()
        self.db.refresh(workflow)
        self.db.refresh(approval)

        override_slots = self._merge_installment_overrides(
            lead=lead,
            workflow=workflow,
            installment_overrides=installment_overrides or [],
        )
        if override_slots:
            persist_installment_plan(self.db, workflow, override_slots, replace=True)
            # Keep lead payload in sync for any later reads before freeze path.
            for slot in override_slots:
                amount_field, date_field = self._installment_field_codes(slot.number)
                if amount_field and slot.amount is not None:
                    lead[amount_field] = str(slot.amount)
                if date_field and slot.due_date is not None:
                    lead[date_field] = slot.due_date.isoformat()
            workflow.bitrix_lead_payload = lead
            self.db.commit()
            self.db.refresh(workflow)

        changed = await self._apply_manager_changes_to_bitrix(
            workflow=workflow,
            approval=approval,
            lead=lead,
            product_prices=product_prices or [],
            installment_overrides=installment_overrides or [],
            product_lines=product_lines,
        )
        if changed:
            await self._notify_owner_of_manager_changes(
                workflow,
                approval,
                changed=changed,
                approved=True,
            )

        # Prices on approval lines are already VAT-inclusive (Bitrix price/brutto).
        # Do not send taxValue on top or the estimate/invoice becomes 4.20 → 4.41.
        tax_total = Decimal("0.00")

        comment = (
            f"Manager-approved payment\n"
            f"Total payable: {workflow.total_amount:.2f} {workflow.currency}\n"
            f"Catalog minimum total: {approval.catalog_minimum_total} {workflow.currency}"
        )
        if product_lines or workflow.bitrix_estimate_id:
            await self._ensure_estimate_for_gate(
                workflow,
                lead=lead,
                gate_total=workflow.total_amount,
                gate_tax=tax_total,
                product_rows=product_rows_for_estimate(product_lines),
                comment=comment,
                awaiting_approval=False,
                # APPROVED comment already posted; avoid a second "Manager-approved" block.
                post_timeline_comment=False,
            )
        logger.info(
            "OK manager approve | lead_id=%s estimate_id=%s approval_id=%s next=send_payment_link",
            approval.bitrix_lead_id,
            workflow.bitrix_estimate_id,
            approval.id,
        )
        try:
            lead = await self.bitrix.get_lead(approval.bitrix_lead_id) or lead
        except Exception:
            logger.exception(
                "Could not refresh lead %s after manager approve",
                approval.bitrix_lead_id,
            )
        return await self.initiate_payment_from_lead(
            approval.bitrix_lead_id,
            lead_data=lead,
            skip_price_gate=True,
            skip_installment_policy=True,
        )

    def _installment_field_codes(self, number: int) -> tuple[str, str]:
        mapping = {
            1: (
                self.settings.bitrix_field_installment_1,
                self.settings.bitrix_field_installment_1_date,
            ),
            2: (
                self.settings.bitrix_field_installment_2,
                self.settings.bitrix_field_installment_2_due_date,
            ),
            3: (
                self.settings.bitrix_field_installment_3,
                self.settings.bitrix_field_installment_3_due_date,
            ),
            4: (
                self.settings.bitrix_field_installment_4,
                self.settings.bitrix_field_installment_4_due_date,
            ),
        }
        return mapping.get(number, ("", ""))

    def _merge_installment_overrides(
        self,
        *,
        lead: dict,
        workflow: CustomerWorkflow,
        installment_overrides: list[dict],
    ) -> list:
        from app.services.installment_notices import parse_bitrix_date
        from app.services.installment_plan import ParsedInstallment, parse_installment_candidates

        base = {
            s.number: s
            for s in parse_installment_candidates(lead, self.settings)
        }
        for row in workflow.installments or []:
            base[row.installment_number] = ParsedInstallment(
                number=row.installment_number,
                amount=Decimal(row.amount),
                due_date=row.due_date,
            )
        for raw in installment_overrides:
            number = int(raw.get("number") or 0)
            if number < 1 or number > 4:
                continue
            current = base.get(number)
            amount = current.amount if current else None
            due = current.due_date if current else None
            if raw.get("amount") not in (None, ""):
                amount = Decimal(str(raw["amount"])).quantize(Decimal("0.01"))
            if raw.get("due_date"):
                due = parse_bitrix_date(raw["due_date"])
            # Instalment 1's date is stamped when it is paid, so it is blank until then.
            if amount is None or (due is None and number != 1):
                continue
            base[number] = ParsedInstallment(number=number, amount=amount, due_date=due)
        return [
            base[n]
            for n in sorted(base)
            if base[n].amount is not None and (base[n].due_date or n == 1)
        ]

    def _product_lines_from_approval(
        self,
        approval,
        *,
        product_prices: list[dict] | None = None,
    ) -> list[ProductLine]:
        payload = approval.lines_payload or {}
        price_map = {
            int(row.get("product_id") or 0): Decimal(str(row.get("selling_price") or "0"))
            for row in (product_prices or [])
            if int(row.get("product_id") or 0) > 0
        }
        line_price_map = {
            int(row.get("line_index") or 0): Decimal(
                str(row.get("selling_price") or "0")
            )
            for row in (product_prices or [])
            if int(row.get("line_index") or 0) > 0
        }
        for row in payload.get("manager_suggested_prices") or []:
            try:
                pid = int(row.get("product_id") or 0)
                line_index = int(row.get("line_index") or 0)
            except (TypeError, ValueError):
                continue
            if line_index > 0 and row.get("selling_price") not in (None, ""):
                line_price_map.setdefault(
                    line_index, Decimal(str(row["selling_price"]))
                )
            if pid > 0 and row.get("selling_price") not in (None, ""):
                price_map.setdefault(pid, Decimal(str(row["selling_price"])))

        lines: list[ProductLine] = []
        for fallback_index, row in enumerate(payload.get("lines") or [], start=1):
            product_id = int(row.get("product_id") or 0)
            line_index = int(row.get("line_index") or fallback_index)
            catalog = row.get("catalog_min_price")
            selling = line_price_map.get(line_index) or price_map.get(product_id)
            if selling is None:
                selling = Decimal(str(row.get("selling_price") or "0"))
            selling = selling.quantize(Decimal("0.01"))
            ex_vat = row.get("selling_price_ex_vat")
            lines.append(
                ProductLine(
                    product_id=product_id,
                    product_name=str(row.get("product_name") or "Course"),
                    quantity=Decimal(str(row.get("quantity") or "1")),
                    selling_price=Decimal(str(ex_vat if ex_vat not in (None, "") else selling)),
                    tax_rate=Decimal(str(row.get("tax_rate") or "0")),
                    tax_included=True,
                    catalog_min_price=Decimal(str(catalog)) if catalog is not None else None,
                    unit_gross=selling if selling > 0 else None,
                )
            )
        return lines

    def _money_field_value(self, amount: Decimal, currency: str) -> str:
        return f"{amount.quantize(Decimal('0.01'))}|{currency or self.settings.default_currency}"

    async def _apply_manager_changes_to_bitrix(
        self,
        *,
        workflow: CustomerWorkflow,
        approval,
        lead: dict,
        product_prices: list[dict],
        installment_overrides: list[dict],
        product_lines: list[ProductLine] | None,
    ) -> dict[str, Any]:
        """Write manager amount/date/price changes to Estimate + lead Payment Section."""
        changed: dict[str, Any] = {
            "prices": [],
            "amounts": [],
            "dates": [],
            "estimate_id": None,
        }
        currency = approval.currency or workflow.currency or self.settings.default_currency
        payload = approval.lines_payload or {}
        suggested_prices = list(product_prices or []) or list(
            payload.get("manager_suggested_prices") or []
        )

        lines = product_lines or self._product_lines_from_approval(
            approval, product_prices=suggested_prices
        )
        if suggested_prices and lines:
            rows = product_rows_for_estimate(lines)
            snapshot = serialize_pricing_snapshot(lines, currency=currency)
            tax_total = Decimal(snapshot.get("vat_total") or "0")
            opportunity = Decimal(snapshot["total_payable"])
            estimate_id = workflow.bitrix_estimate_id
            try:
                if estimate_id:
                    await self.bitrix.update_estimate(
                        estimate_id,
                        currency=currency,
                        opportunity=opportunity,
                        tax_value=tax_total,
                        product_rows=rows,
                        comments=(
                            f"Updated from manager approval recommendation "
                            f"({approval.manager_email or 'manager'})."
                        ),
                    )
                else:
                    contact_raw = lead.get("CONTACT_ID") or lead.get("contactId")
                    try:
                        contact_id = (
                            int(contact_raw)
                            if contact_raw not in (None, "", 0, "0")
                            else None
                        )
                    except (TypeError, ValueError):
                        contact_id = None
                    estimate_id = await self.bitrix.create_estimate(
                        lead_id=approval.bitrix_lead_id,
                        title=f"Estimate - {approval.lead_title or approval.bitrix_lead_id}",
                        currency=currency,
                        opportunity=opportunity,
                        tax_value=tax_total,
                        contact_id=contact_id,
                        product_rows=rows,
                        comments="Created from manager approval recommendation.",
                    )
                    workflow.bitrix_estimate_id = estimate_id
                    self.db.commit()
                try:
                    from app.services import bought_courses

                    if bought_courses.holds_order(
                        self.db, self.settings, approval.bitrix_lead_id
                    ):
                        # The lead's Products are the enquiry; the form holds the prices.
                        from app.services.admission_service import AdmissionService

                        await AdmissionService(
                            self.db, self.settings, self.bitrix
                        ).apply_prices(approval.bitrix_lead_id, rows)
                    else:
                        await self.bitrix.set_lead_product_rows(approval.bitrix_lead_id, rows)
                except Exception:
                    logger.exception(
                        "Failed to sync lead product rows after manager price change | lead_id=%s",
                        approval.bitrix_lead_id,
                    )
                changed["estimate_id"] = estimate_id
                changed_ids = {
                    int(p.get("product_id") or 0)
                    for p in suggested_prices
                    if int(p.get("product_id") or 0) > 0
                }
                changed_line_indexes = {
                    int(p.get("line_index") or 0)
                    for p in suggested_prices
                    if int(p.get("line_index") or 0) > 0
                }
                changed["prices"] = [
                    {
                        "product_id": line.product_id,
                        "product_name": line.product_name,
                        "selling_price": str(line.selling_price),
                    }
                    for line_index, line in enumerate(lines, start=1)
                    if line.product_id in changed_ids
                    or line_index in changed_line_indexes
                ]
            except Exception:
                logger.exception(
                    "Failed to update Bitrix estimate after manager price change | lead_id=%s",
                    approval.bitrix_lead_id,
                )

        overrides = list(installment_overrides or [])
        for row in payload.get("manager_suggested_amounts") or []:
            overrides.append({"number": row.get("number"), "amount": row.get("amount")})
        for row in payload.get("manager_suggested_dates") or []:
            overrides.append({"number": row.get("number"), "due_date": row.get("due_date")})

        lead_fields: dict[str, Any] = {}
        seen_amount: set[int] = set()
        seen_date: set[int] = set()
        for raw in overrides:
            try:
                number = int(raw.get("number") or 0)
            except (TypeError, ValueError):
                continue
            if number < 1 or number > 4:
                continue
            amount_field, date_field = self._installment_field_codes(number)
            if raw.get("amount") not in (None, "") and amount_field and number not in seen_amount:
                amount = Decimal(str(raw["amount"])).quantize(Decimal("0.01"))
                lead_fields[amount_field] = self._money_field_value(amount, currency)
                lead[amount_field] = lead_fields[amount_field]
                changed["amounts"].append({"number": number, "amount": str(amount)})
                seen_amount.add(number)
            if raw.get("due_date") and date_field and number not in seen_date:
                due = str(raw["due_date"]).strip()
                lead_fields[date_field] = due
                lead[date_field] = due
                changed["dates"].append({"number": number, "due_date": due})
                seen_date.add(number)

        if lead_fields:
            try:
                await self.bitrix.update_lead_fields(approval.bitrix_lead_id, lead_fields)
                workflow.bitrix_lead_payload = lead
                self.db.commit()
            except Exception:
                logger.exception(
                    "Failed to write manager installment changes to lead %s",
                    approval.bitrix_lead_id,
                )

        if not (changed["prices"] or changed["amounts"] or changed["dates"]):
            return {}
        return changed

    async def _notify_lead_owner(
        self,
        workflow: CustomerWorkflow,
        approval,
        *,
        subject: str,
        body: str,
    ) -> None:
        try:
            lead = await self.bitrix.get_lead(workflow.bitrix_lead_id)
        except Exception:
            logger.exception(
                "Could not load lead %s to notify owner",
                workflow.bitrix_lead_id,
            )
            lead = None

        owner_id = 0
        if lead:
            owner_raw = lead.get("ASSIGNED_BY_ID") or lead.get("assignedById")
            try:
                owner_id = int(owner_raw or 0)
            except (TypeError, ValueError):
                owner_id = 0
        if owner_id <= 0 and approval.owner_user_id:
            try:
                owner_id = int(approval.owner_user_id)
            except (TypeError, ValueError):
                owner_id = 0

        if owner_id <= 0:
            logger.info(
                "No responsible person on lead %s - skip owner chat/email",
                workflow.bitrix_lead_id,
            )
            return

        chat_text = f"{subject}\n\n{body}"
        try:
            await self.bitrix.notify_user(user_id=owner_id, message=chat_text)
        except Exception:
            logger.exception(
                "Failed Bitrix owner chat to user %s for lead %s",
                owner_id,
                workflow.bitrix_lead_id,
            )

        agent_email = None
        agent_name = None
        try:
            user = await self.bitrix.get_user(owner_id)
        except Exception:
            logger.exception("Failed to load Bitrix user %s for owner email", owner_id)
            user = None
        if user:
            agent_email, agent_name = _bitrix_user_email_name(user)
        if not agent_email:
            logger.info(
                "Responsible person %s has no email - chat only | lead_id=%s",
                owner_id,
                workflow.bitrix_lead_id,
            )
            return
        try:
            sent = await asyncio.to_thread(
                self.email.send_agent_payment_notice,
                to_email=agent_email,
                agent_name=agent_name,
                subject=subject,
                body=body,
            )
            if sent:
                logger.info(
                    "Owner notice emailed | to=%s lead_id=%s subject=%s",
                    agent_email,
                    workflow.bitrix_lead_id,
                    subject[:60],
                )
        except Exception:
            logger.exception(
                "Failed SendGrid owner notice | to=%s lead_id=%s",
                agent_email,
                workflow.bitrix_lead_id,
            )

    async def _notify_owner_of_manager_changes(
        self,
        workflow: CustomerWorkflow,
        approval,
        *,
        changed: dict[str, Any],
        approved: bool,
    ) -> None:
        preferred = self._format_suggested_prices(approval)
        if not preferred and changed:
            parts = []
            for row in changed.get("prices") or []:
                parts.append(
                    f"  • {row.get('product_name')}: {row.get('selling_price')} {approval.currency}"
                )
            for row in changed.get("amounts") or []:
                parts.append(
                    f"  • Installment {row.get('number')}: amount {row.get('amount')} "
                    f"{approval.currency}"
                )
            for row in changed.get("dates") or []:
                parts.append(
                    f"  • Installment {row.get('number')}: due date {row.get('due_date')}"
                )
            preferred = "Manager changes:\n" + "\n".join(parts) if parts else ""
        if not preferred:
            return

        action = "approved with updates" if approved else "updated values"
        subject = (
            f"Manager {action} - {approval.lead_title or f'Lead {approval.bitrix_lead_id}'}"
        )
        body = "\n".join(
            [
                f"The manager ({approval.manager_email or 'unknown'}) changed payment details "
                f"on lead #{approval.bitrix_lead_id}.",
                "",
                preferred,
                "",
                "Bitrix Estimate / Payment Section were updated to match.",
                "Please discuss these values with the client.",
            ]
        )
        await self._notify_lead_owner(workflow, approval, subject=subject, body=body)

    async def reject_price_approval(
        self,
        token: str,
        *,
        note: str | None = None,
        product_prices: list[dict] | None = None,
        installment_overrides: list[dict] | None = None,
        rejected_case: str | None = None,
    ) -> None:
        logger.info("START manager reject | token=%s...", token[:8])
        suggested_dates = []
        suggested_amounts = []
        for row in installment_overrides or []:
            entry: dict = {"number": row.get("number")}
            if row.get("due_date"):
                suggested_dates.append({**entry, "due_date": row.get("due_date")})
            if row.get("amount") is not None and str(row.get("amount")).strip() != "":
                suggested_amounts.append({**entry, "amount": row.get("amount")})
        approval = await self.approval_service.decide(
            token,
            approve=False,
            note=note,
            suggested_prices=product_prices or [],
            suggested_dates=suggested_dates,
            suggested_amounts=suggested_amounts,
            rejected_case=rejected_case,
        )
        workflow = self.get_or_create_workflow(approval.bitrix_lead_id)
        lead: dict = {}
        try:
            lead = await self.bitrix.get_lead(approval.bitrix_lead_id)
            await self.sync_workflow_from_lead(workflow, lead)
        except Exception:
            logger.exception(
                "Could not reload lead %s before applying manager reject changes",
                approval.bitrix_lead_id,
            )
            lead = workflow.bitrix_lead_payload or {}

        changed = await self._apply_manager_changes_to_bitrix(
            workflow=workflow,
            approval=approval,
            lead=lead,
            product_prices=product_prices or [],
            installment_overrides=installment_overrides or [],
            product_lines=None,
        )
        logger.warning(
            "OK manager reject | lead_id=%s approval_id=%s estimate_id=%s note=%s case=%s "
            "bitrix_updated=%s",
            approval.bitrix_lead_id,
            approval.id,
            workflow.bitrix_estimate_id or "-",
            (note or "")[:80],
            rejected_case or "-",
            bool(changed),
        )
        await self._notify_owner_of_rejection(
            workflow, approval, bitrix_updated=bool(changed)
        )

    @staticmethod
    def _format_suggested_prices(approval) -> str:
        """Preferred values the manager set on reject (guidance for the lead owner)."""
        return PriceApprovalService._rejection_preferred_block(approval).rstrip()

    async def _notify_owner_of_rejection(
        self,
        workflow: CustomerWorkflow,
        approval,
        *,
        bitrix_updated: bool = False,
    ) -> None:
        """Tell the lead responsible person the manager rejected approval."""
        kinds = (approval.lines_payload or {}).get("approval_kinds") or ["price"]
        label = (approval.lines_payload or {}).get("rejected_case") or " / ".join(kinds)
        note = approval.decision_note or "-"
        preferred = self._format_suggested_prices(approval)
        subject = f"Payment approval rejected - {approval.lead_title or f'Lead {approval.bitrix_lead_id}'}"
        body_parts = [
            f"Your payment approval request was rejected by the manager "
            f"({approval.manager_email or 'unknown'}).",
            "",
            f"Lead: {approval.lead_title or '-'} (#{approval.bitrix_lead_id})",
            f"Rejected case: {label}",
            f"Proposed total: {approval.total_payable} {approval.currency}",
            f"Manager note: {note}",
        ]
        if preferred:
            body_parts.extend(["", preferred])
        body_parts.append("")
        body_parts.append("No payment link was sent.")
        if bitrix_updated:
            body_parts.append(
                "Bitrix Estimate / Payment Section were updated with the manager's preferred values."
            )
            body_parts.append(
                "Please discuss these values with the client, then move the lead to the "
                "payment stage again when ready."
            )
        else:
            body_parts.append(
                "Please update the lead to match the preferred values above "
                "(and/or the installment plan), then move it to the payment stage again."
            )
        body = "\n".join(body_parts)
        await self._notify_lead_owner(workflow, approval, subject=subject, body=body)

    async def initiate_payment_from_finance_deal(self, finance_deal_id: int) -> PaymentSession:
        workflow, _deal = await self.resolve_workflow_for_bitrix_deal(finance_deal_id)

        if workflow.remaining_balance <= 0 and workflow.amount_paid >= workflow.total_amount:
            raise ValueError(f"Finance deal {finance_deal_id} has no remaining balance")

        lead = workflow.bitrix_lead_payload if isinstance(workflow.bitrix_lead_payload, dict) else {}
        plan = resolve_first_charge_for_workflow(
            workflow, lead=lead, settings=self.settings
        )
        from app.services.installment_plan import charge_installment_number_for_workflow

        installment_number = charge_installment_number_for_workflow(workflow)
        if installment_number is None and plan.source == "installment_1":
            installment_number = 1
        # Prefer live lead from Bitrix when available.
        if workflow.bitrix_lead_id:
            try:
                fresh = await self.bitrix.get_lead(workflow.bitrix_lead_id)
                if fresh:
                    from app.services.split_amounts import order_view

                    lead = order_view(self.db, self.settings, workflow, fresh)
                    workflow.bitrix_lead_payload = lead
                    self.db.commit()
            except Exception:
                logger.exception(
                    "Could not refresh Bitrix lead %s before finance-deal payment mode",
                    workflow.bitrix_lead_id,
                )
        return await self._open_session_from_bitrix_payment_mode(
            workflow,
            lead=lead,
            plan=plan,
            installment_number=installment_number,
            entity_type="DEAL",
            entity_id=finance_deal_id,
            email_client=False,
            allow_cross_installment_fallback=False,
            announce=True,
            set_deal_payment_link=True,
        )

    async def _create_dev_simulated_deals(self, workflow: CustomerWorkflow) -> None:
        """Assign mock Bitrix deal IDs for local dev webhook simulation."""
        lead_id = workflow.bitrix_lead_id
        workflow.sales_deal_id = 900001 + lead_id
        # Finance is tunneled from Sales in production; for mock, reuse sales id.
        workflow.finance_deal_id = workflow.sales_deal_id
        workflow.b2c_deal_id = None
        workflow.b2c_deal_ids = None
        workflow.first_payment_at = datetime.now(timezone.utc)
        logger.info(
            "Dev simulate - mock Sales deal for lead %s: sales=%s (finance via tunnel later)",
            lead_id,
            workflow.sales_deal_id,
        )

    async def _stamp_installment_1_paid_date(
        self,
        workflow: CustomerWorkflow,
        transaction: PaymentTransaction,
    ) -> str | None:
        """Set Payment Installment 1 Date on the lead to the day the first payment cleared."""
        field = (self.settings.bitrix_field_installment_1_date or "").strip()
        if not field:
            return None
        paid_at = transaction.paid_at or datetime.now(timezone.utc)
        if paid_at.tzinfo is None:
            paid_at = paid_at.replace(tzinfo=timezone.utc)
        date_str = paid_at.astimezone(timezone.utc).date().isoformat()
        try:
            await self.bitrix.update_lead_fields(
                workflow.bitrix_lead_id, {field: date_str}
            )
            logger.info(
                "Set Payment Installment 1 Date on lead %s to %s (paid)",
                workflow.bitrix_lead_id,
                date_str,
            )
        except Exception:
            logger.exception(
                "Failed to set Installment 1 Date on lead %s",
                workflow.bitrix_lead_id,
            )
            return None
        return date_str

    async def _on_first_payment_without_convert(
        self,
        workflow: CustomerWorkflow,
        *,
        installment_1_date: str | None = None,
    ) -> None:
        """First payment: autofill Complete-lead fields only — Bitrix automation converts."""
        context = self._student_context_from_workflow(workflow)
        if installment_1_date:
            context["installment_1_date"] = installment_1_date

        try:
            await self.bitrix.prepare_lead_for_complete_conversion(
                workflow.bitrix_lead_id, context
            )
        except Exception:
            logger.exception(
                "Complete-lead autofill failed for lead %s (convert left to Bitrix automation)",
                workflow.bitrix_lead_id,
            )

        # Deals are created by Bitrix automation / tunnel — do not convert here.
        # If Sales already exists (LEAD_ID filter), store it for fast Finance mapping later.
        workflow.finance_deal_id = None
        workflow.b2c_deal_id = None
        workflow.b2c_deal_ids = None
        workflow.first_payment_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(workflow)
        await self._link_sales_deal_if_present(workflow)
        logger.info(
            "First payment recorded for lead %s — Sales convert left to Bitrix automation "
            "(sales_deal_id=%s)",
            workflow.bitrix_lead_id,
            workflow.sales_deal_id or "-",
        )

    async def _sync_lead_paid_status(self, workflow: CustomerWorkflow) -> None:
        """Keep the lead's Paid Status (Fully Paid / Partially paid) current on every payment.

        The Complete-lead autofill only fills this field when it is empty, on the first
        payment, so a later installment never moved it from Partially paid to Fully paid.
        """
        field = (self.settings.bitrix_field_complete_paid_status or "").strip()
        if not field or workflow.amount_paid <= 0:
            return
        enum_id = (
            self.settings.bitrix_complete_paid_status_fully_paid_enum
            if workflow.remaining_balance <= 0
            else self.settings.bitrix_complete_paid_status_partially_paid_enum
        )
        if not enum_id:
            return
        try:
            await self.bitrix.update_lead_fields(workflow.bitrix_lead_id, {field: enum_id})
            logger.info(
                "Lead paid status set | lead=%s field=%s value=%s remaining=%s",
                workflow.bitrix_lead_id,
                field,
                enum_id,
                workflow.remaining_balance,
            )
        except Exception:
            self._problem("Bitrix paid status was not updated")
            logger.exception(
                "Could not update the lead paid status (field=%s value=%s) | lead=%s",
                field,
                enum_id,
                workflow.bitrix_lead_id,
            )

    async def apply_recorded_payment_deferred(
        self,
        workflow: CustomerWorkflow,
        transaction: PaymentTransaction,
        *,
        amount: Decimal,
        currency: str,
        comment_prefix: str = "Payment successful",
        skip_zoho: bool = False,
        skip_deals: bool = False,
        finance_release: bool = False,
    ) -> str | None:
        """Same as apply_recorded_payment, but the slow part runs after the response.

        The payment and the finance-check hold are settled right here (database only).
        If the payment is not held, the Zoho / Bitrix / email steps run in the
        background and this returns a job key the screen can poll. Returns None when
        everything already ran inline (background mode off, or the payment is held).
        """
        from app.services import background_jobs
        from app.services.finance_verification_service import FinanceVerificationService

        if not getattr(self.settings, "post_payment_background", True):
            await self.apply_recorded_payment(
                workflow,
                transaction,
                amount=amount,
                currency=currency,
                comment_prefix=comment_prefix,
                skip_zoho=skip_zoho,
                skip_deals=skip_deals,
                finance_release=finance_release,
            )
            return None

        self.db.commit()
        if FinanceVerificationService(self.db, self.settings).hold_if_required(
            workflow,
            transaction,
            amount=amount,
            currency=currency,
            comment_prefix=comment_prefix,
            skip_zoho=skip_zoho,
            skip_deals=skip_deals,
            finance_release=finance_release,
            dev_simulate=False,
        ):
            logger.info(
                "Payment recorded, waiting for finance manager | lead=%s txn=%s",
                workflow.bitrix_lead_id,
                transaction.transaction_id,
            )
            return None

        from app.services.payment_followup import (
            Checkpoints,
            mark_running,
            record_outcome,
        )

        # Saved before the hand-off, so a restart right now still leaves a trail to resume.
        Checkpoints(self.db, transaction).set_meta(
            first_payment=workflow.is_first_payment_pending,
            amount=str(amount),
            currency=currency,
            comment_prefix=comment_prefix,
            skip_zoho=skip_zoho,
            skip_deals=skip_deals,
        )
        mark_running(self.db, transaction)
        workflow_id = workflow.id
        transaction_id = transaction.id
        settings = self.settings
        lead_id = workflow.bitrix_lead_id

        async def _run() -> list[str]:
            with background_jobs.open_session() as db:
                wf = db.get(CustomerWorkflow, workflow_id)
                txn = db.get(PaymentTransaction, transaction_id)
                if wf is None or txn is None:
                    return ["The payment record could not be found"]
                orchestrator = WorkflowOrchestrator(db, settings)
                try:
                    await orchestrator.apply_recorded_payment(
                        wf,
                        txn,
                        amount=amount,
                        currency=currency,
                        comment_prefix=comment_prefix,
                        skip_zoho=skip_zoho,
                        skip_deals=skip_deals,
                        finance_release=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    # Leave a visible, resumable trail instead of a silent gap.
                    db.rollback()
                    record_outcome(db, txn, [f"{type(exc).__name__}: {exc}"[:200]])
                    raise
                return orchestrator.last_problems

        key = f"payment:{transaction_id}"
        background_jobs.spawn(key, f"Invoice and Bitrix updates for lead {lead_id}", _run)
        logger.info("Queued post-payment steps | lead=%s job=%s", lead_id, key)
        return key

    async def apply_recorded_payment(
        self,
        workflow: CustomerWorkflow,
        transaction: PaymentTransaction,
        *,
        amount: Decimal,
        currency: str,
        comment_prefix: str = "Payment successful",
        skip_zoho: bool = False,
        skip_deals: bool = False,
        dev_simulate: bool = False,
        finance_release: bool = False,
    ) -> CustomerWorkflow:
        """Shared post-payment side effects for Paymob and Cash Desk collections.

        When finance-manager verification is on, the money stays recorded and
        Bitrix/invoice work waits until a manager releases this payment.
        """
        from app.services.finance_verification_service import FinanceVerificationService

        if FinanceVerificationService(self.db, self.settings).hold_if_required(
            workflow,
            transaction,
            amount=amount,
            currency=currency,
            comment_prefix=comment_prefix,
            skip_zoho=skip_zoho,
            skip_deals=skip_deals,
            finance_release=finance_release,
            dev_simulate=dev_simulate,
        ):
            logger.info(
                "Payment recorded, waiting for finance manager | lead=%s txn=%s",
                workflow.bitrix_lead_id,
                transaction.transaction_id,
            )
            return workflow

        from app.services.payment_followup import Checkpoints, record_outcome

        self.last_problems = []
        cp = Checkpoints(self.db, transaction, enabled=not dev_simulate)
        saved_first = cp.meta.get("first_payment")
        # On a resume the first payment has usually been recorded already, so the
        # answer saved the first time is used instead of asking again.
        first_payment = (
            bool(saved_first) if saved_first is not None else workflow.is_first_payment_pending
        )
        cp.set_meta(
            first_payment=first_payment,
            amount=str(amount),
            currency=currency,
            comment_prefix=comment_prefix,
            skip_zoho=skip_zoho,
            skip_deals=skip_deals,
        )
        logger.info(
            "Applying payment side effects | lead=%s txn=%s first_payment=%s "
            "finance_release=%s skip_zoho=%s skip_deals=%s dev_simulate=%s "
            "paid=%s total=%s remaining=%s",
            workflow.bitrix_lead_id,
            transaction.transaction_id,
            first_payment,
            finance_release,
            skip_zoho,
            skip_deals,
            dev_simulate,
            workflow.amount_paid,
            workflow.total_amount,
            workflow.remaining_balance,
        )
        self.threshold_service.refresh_status(workflow)
        self.db.commit()

        if not dev_simulate:
            await self._sync_lead_paid_status(workflow)

        installment_1_paid_date: str | None = None
        if first_payment and not dev_simulate:
            installment_1_paid_date = await self._stamp_installment_1_paid_date(
                workflow, transaction
            )

        if first_payment and not skip_deals and not cp.done("first_payment"):
            try:
                if dev_simulate:
                    await self._create_dev_simulated_deals(workflow)
                else:
                    await self._on_first_payment_without_convert(
                        workflow,
                        installment_1_date=installment_1_paid_date,
                    )
                cp.mark("first_payment")
            except Exception:
                self._problem("Bitrix lead was not updated for the first payment")
                logger.exception(
                    "Failed first-payment Bitrix lead update for lead %s",
                    workflow.bitrix_lead_id,
                )

        comment = self._payment_success_message(
            workflow, amount, currency, prefix=comment_prefix
        )
        if not cp.done("comment"):
            try:
                await self._comment_on_workflow_entities(workflow, comment)
                cp.mark("comment")
            except Exception:
                self._problem("The payment comment was not posted in Bitrix")
                logger.exception(
                    "Payment comment failed for lead %s", workflow.bitrix_lead_id
                )
        if not cp.done("notify"):
            try:
                await self._notify_assigned_agent(
                    workflow,
                    subject=f"{comment_prefix} - Lead {workflow.bitrix_lead_id}",
                    body=comment,
                )
                cp.mark("notify")
            except Exception:
                self._problem("The sales agent was not notified")
                logger.exception(
                    "Agent notice failed for lead %s", workflow.bitrix_lead_id
                )

        invoice_synced = False
        if skip_zoho or dev_simulate:
            if dev_simulate:
                logger.info("Dev simulate - skipping Zoho invoice sync")
        elif cp.done("invoice"):
            invoice_synced = True
        else:
            try:
                if cp.done("zoho"):
                    # Zoho already has this payment; only deliver the invoice again.
                    outcome = await self.invoice_service.retrigger_invoice_delivery(
                        workflow, transaction
                    )
                    if not outcome.get("ok"):
                        raise RuntimeError(outcome.get("detail") or "Invoice delivery failed")
                else:
                    await self.invoice_service.sync_invoice_after_payment(
                        workflow,
                        transaction,
                        on_zoho_applied=lambda: cp.mark("zoho"),
                    )
                invoice_synced = True
                cp.mark("invoice")
                logger.info(
                    "Invoice synced after payment | lead=%s zoho_invoice=%s",
                    workflow.bitrix_lead_id,
                    workflow.zoho_invoice_id,
                )
            except Exception:
                self._problem("The Zoho invoice was not created or sent")
                logger.exception(
                    "Failed to sync invoice after payment for lead %s",
                    workflow.bitrix_lead_id,
                )

        await self._deal_won_steps(
            workflow,
            cp,
            first_payment=first_payment,
            invoice_synced=invoice_synced,
            skip_deals=skip_deals,
            dev_simulate=dev_simulate,
        )

        try:
            if not cp.done("threshold"):
                await self.threshold_service.apply_after_payment(
                    workflow,
                    latest_transaction_id=transaction.transaction_id,
                )
                cp.mark("threshold")
        except Exception:
            self._problem("The payment stage move in Bitrix failed")
            logger.exception(
                "Failed to apply payment threshold for lead %s",
                workflow.bitrix_lead_id,
            )

        # A split order: every course's lead and Sales card shows its share of this payment.
        if not dev_simulate:
            from app.services.split_amounts import is_split_order, write_course_shares

            if is_split_order(self.db, workflow):
                try:
                    await write_course_shares(self.db, self.settings, self.bitrix, workflow)
                except Exception:
                    self._problem("Each course's share was not updated in Bitrix")
                    logger.exception(
                        "Course shares not written | lead=%s", workflow.bitrix_lead_id
                    )

        self.db.commit()
        if not dev_simulate:
            record_outcome(self.db, transaction, self.last_problems)
        self.db.refresh(workflow)
        return workflow

    async def _deal_won_steps(
        self,
        workflow: CustomerWorkflow,
        cp: Any,
        *,
        first_payment: bool,
        invoice_synced: bool,
        skip_deals: bool,
        dev_simulate: bool,
    ) -> None:
        """Fill the lead's Deal Won fields, convert (when the backend owns it) and fire the
        trigger that moves the lead on to Deal Won.

        While a course on the lead still has missing admission details this stops before
        any of it (payment, invoice and receipt are already done) and the agent is told.
        The agent's last save in the Admissions tab runs it again.
        """
        from app.services import bought_courses

        lead_id = workflow.bitrix_lead_id
        # None of the enquired course was bought: the order lives on the new leads, and this
        # one is neither converted nor moved to Deal Won.
        not_bought = bought_courses.parent_not_bought(self.db, lead_id)
        if first_payment and not skip_deals and not dev_simulate and not cp.done("trigger"):
            from app.services.admission_service import AdmissionService

            admissions = AdmissionService(self.db, self.settings, self.bitrix)
            if await admissions.hold_if_incomplete(workflow.bitrix_lead_id):
                cp.set_meta(admission_hold=True, invoice_synced=invoice_synced)
                logger.info(
                    "Deal Won waits for admission details | lead=%s", workflow.bitrix_lead_id
                )
                return
            if await self._crosssell_step(workflow, fire_trigger=invoice_synced) == "failed":
                # Some cross-sell leads are missing or not triggered: stop before Deal Won;
                # the follow-up retry carries on without making any lead twice.
                return
            not_bought = bought_courses.parent_not_bought(self.db, lead_id)
            try:
                if not not_bought:
                    await self._mark_bought_lead(workflow)
            except Exception:
                self._problem("The lead's Amount was not set to what was bought")
                logger.exception("Bought amount not written to lead %s", lead_id)
            try:
                fields = {} if not_bought else await admissions.lead_fields(lead_id)
                if fields:
                    await self.bitrix.update_lead_fields(workflow.bitrix_lead_id, fields)
                    logger.info(
                        "Admission details written to the lead | lead=%s fields=%s",
                        workflow.bitrix_lead_id,
                        len(fields),
                    )
            except Exception:
                self._problem("Admission details were not copied to the Bitrix lead")
                logger.exception(
                    "Admission details not written to lead %s", workflow.bitrix_lead_id
                )

        # After invoice PDF attach, refill empty Complete-lead fields.
        # Lead→Sales convert: backend when flag is true; otherwise Bitrix automation.
        if first_payment and not skip_deals and not dev_simulate and not not_bought:
            try:
                await self._autofill_complete_lead_after_invoice(workflow)
            except Exception:
                self._problem("Bitrix lead fields were not filled")
                logger.exception(
                    "Complete-lead autofill after invoice failed for lead %s",
                    workflow.bitrix_lead_id,
                )
            cards = await self._course_cards_step(workflow)
            if cards == "failed":
                # Some cards may be missing: stop before Deal Won; the follow-up is
                # retried and the builder carries on without making any card twice.
                return
            if cards == "built":
                logger.info(
                    "Cards made by the app for each course; lead moved to Deal Won | lead=%s",
                    workflow.bitrix_lead_id,
                )
            elif self.settings.bitrix_backend_convert_lead_to_sales:
                try:
                    await self._convert_lead_to_sales_after_first_payment(workflow)
                except Exception:
                    logger.exception(
                        "Lead→Sales convert failed for lead %s (payment/invoice already saved)",
                        workflow.bitrix_lead_id,
                    )
            else:
                logger.info(
                    "Backend Lead→Sales convert disabled "
                    "(BITRIX_BACKEND_CONVERT_LEAD_TO_SALES=false) — "
                    "leaving convert to Bitrix automation | lead=%s",
                    workflow.bitrix_lead_id,
                )
                try:
                    await self._link_sales_deal_if_present(workflow)
                except Exception:
                    logger.exception(
                        "Sales deal lookup failed after Bitrix-owned convert path | lead=%s",
                        workflow.bitrix_lead_id,
                    )
        elif (
            not skip_deals
            and not dev_simulate
            and not not_bought
            and self.settings.bitrix_backend_convert_lead_to_sales
            and not workflow.sales_deal_id
            and workflow.first_payment_at is not None
        ):
            # Webhook retry: money + first_payment_at landed, but Sales convert failed earlier.
            try:
                await self._convert_lead_to_sales_after_first_payment(workflow)
            except Exception:
                logger.exception(
                    "Lead→Sales convert retry failed for lead %s",
                    workflow.bitrix_lead_id,
                )

        # Optional Bitrix stage trigger (Deal Won robots / Finance tunnel). Safe if
        # the lead is already CONVERTED — Bitrix may no-op; payment is already done.
        if not (first_payment and invoice_synced and not skip_deals and not dev_simulate):
            logger.info(
                "Invoice-sent stage trigger NOT run | lead=%s first_payment=%s "
                "invoice_synced=%s skip_deals=%s dev_simulate=%s "
                "(it only fires on the first payment, after the invoice synced)",
                workflow.bitrix_lead_id,
                first_payment,
                invoice_synced,
                skip_deals,
                dev_simulate,
            )
        if (
            first_payment
            and invoice_synced
            and not skip_deals
            and not dev_simulate
            and cp.done("trigger")
        ):
            logger.info("Invoice-sent stage trigger already ran | lead=%s", workflow.bitrix_lead_id)
        elif first_payment and invoice_synced and not skip_deals and not dev_simulate and not_bought:
            try:
                await self.bitrix.update_lead_fields(lead_id, {"STATUS_ID": "JUNK"})
                cp.mark("trigger")
                logger.info("Enquiry lead closed as Deal Lost | lead=%s", lead_id)
            except Exception:
                self._problem("The enquiry lead was not moved to Deal Lost")
                logger.exception("Enquiry lead not moved to Deal Lost | lead=%s", lead_id)
        elif first_payment and invoice_synced and not skip_deals and not dev_simulate:
            logger.info(
                "Firing invoice-sent stage trigger | lead=%s", workflow.bitrix_lead_id
            )
            try:
                triggered = await self.bitrix.trigger_invoice_sent(
                    workflow.bitrix_lead_id
                )
                if triggered:
                    cp.mark("trigger")
                    logger.info(
                        "Invoice-sent stage trigger done | lead=%s", workflow.bitrix_lead_id
                    )
                else:
                    self._problem("The Bitrix next-stage trigger did not activate")
                    logger.error(
                        "Invoice-sent stage trigger did not activate | lead=%s. "
                        "See the preceding Bitrix trigger diagnostic log.",
                        workflow.bitrix_lead_id,
                    )
            except Exception:
                # Payment and invoice are already committed. Do not make Paymob
                # retry the transaction when only Bitrix automation is unavailable.
                self._problem("The Bitrix next-stage trigger failed")
                logger.exception(
                    "Failed to trigger Bitrix invoice-sent automation | lead=%s",
                    workflow.bitrix_lead_id,
                )

        # A returning student's AM card: note the new purchase (Settings switches).
        if first_payment and not skip_deals and not dev_simulate and not cp.done("am_note"):
            from app.services.am_updates import AmPurchaseUpdates

            outcome = await AmPurchaseUpdates(
                self.db, self.settings, self.bitrix
            ).record_purchase(workflow)
            if outcome.get("status") != "failed":
                cp.mark("am_note")

        # A split order: once the parent is triggered, the robots make its one Finance,
        # Balance Due, Current Revenue and General card; complete them for the whole order.
        split_lead = getattr(self, "_split_lead", None)
        if split_lead and cp.done("trigger"):
            from app.services.order_cards import schedule_completion

            schedule_completion(split_lead)
            self._split_lead = None

    async def _mark_bought_lead(self, workflow: CustomerWorkflow) -> None:
        """An order held by the Admissions form and not split: before Bitrix converts the
        lead, its Amount becomes what was bought and it is the one to make the Finance card."""
        from app.services import bought_courses
        from app.services.split_amounts import is_split_order

        lead_id = workflow.bitrix_lead_id
        if is_split_order(self.db, workflow) or not (
            bought_courses.holds_order(self.db, self.settings, lead_id)
            and bought_courses.entries(self.db, lead_id)
        ):
            return
        fields: dict[str, Any] = {
            "OPPORTUNITY": str(bought_courses.total(self.db, lead_id)),
            "IS_MANUAL_OPPORTUNITY": "Y",
        }
        source_field = (self.settings.bitrix_field_lead_source_crosssell or "").strip()
        if source_field:
            fields[source_field] = self.settings.bitrix_lead_source_crosssell_yes_enum
        await self.bitrix.update_lead_fields(lead_id, fields)

    async def ensure_ready_for_payment(
        self, workflow: CustomerWorkflow, lead: dict | None = None
    ) -> None:
        """Before the estimate, the manager's approval and the link: the lead must hold its
        instalment plan, what the split needs and every course's admission details.
        Raises PaymentNotReady (after saying what is missing on the lead) when not."""
        if not self.settings.payment_readiness_block:
            return
        from app.services import payment_readiness

        lead = lead or await self.bitrix.get_lead(workflow.bitrix_lead_id)
        problems = await payment_readiness.problems_for(self, workflow, lead)
        if not problems:
            return
        await payment_readiness.post_once(self, workflow, problems)
        logger.warning(
            "Payment link held: lead not ready | lead=%s problems=%s",
            workflow.bitrix_lead_id,
            problems,
        )
        raise payment_readiness.PaymentNotReady(problems)

    async def warn_before_payment_if_split_would_fail(
        self, workflow: CustomerWorkflow, lead: dict | None = None
    ) -> list[str]:
        """On Generate Payment Link: tell the agent, on the lead, what would make the
        cross-sell split come out wrong (missing phone / email / name, a lab linked to no
        course, a course with no price), so it is corrected before the customer pays.

        Best effort: it never blocks the payment link. The same note is not posted twice.
        """
        from app.models.app_setting import AppSetting
        from app.services.crosssell_split import CrossSellSplit

        lead_id = int(workflow.bitrix_lead_id)
        key = f"crosssell_preflight:{lead_id}"
        try:
            splitter = CrossSellSplit(self.db, self.settings, self.bitrix)
            problems = await splitter.problems(workflow, lead)
            row = self.db.get(AppSetting, key)
            digest = hashlib.sha256("|".join(problems).encode("utf-8")).hexdigest() if problems else ""
            if (row.value if row else "") == digest:
                return problems
            if problems:
                await self.bitrix.add_timeline_comment(
                    entity_type="LEAD",
                    entity_id=lead_id,
                    comment=(
                        "This lead has more than one course, so after payment it is split into "
                        "one lead per course. The split would not come out right:\n- "
                        + "\n- ".join(problems)
                        + "\nCorrect this before the customer pays."
                    ),
                )
            if row is None:
                row = AppSetting(key=key, value=digest)
                self.db.add(row)
            else:
                row.value = digest
            self.db.commit()
            return problems
        except Exception:
            logger.exception("Cross-sell pre-payment check failed | lead=%s", lead_id)
            return []

    async def _crosssell_step(self, workflow: CustomerWorkflow, *, fire_trigger: bool) -> str:
        """With the Settings switch on and 2+ courses: the lead keeps its first course and
        every other course becomes a Cross-sell lead. Returns "split", "failed" or another
        status when the lead is left as it is."""
        from app.services.crosssell_split import CrossSellSplit

        splitter = CrossSellSplit(self.db, self.settings, self.bitrix)
        if not splitter.active():
            return "off"
        try:
            result = await splitter.split(workflow, fire_trigger=fire_trigger)
        except Exception:
            self._problem("The cross-sell leads were not all made or triggered")
            logger.exception("Cross-sell split failed | lead=%s", workflow.bitrix_lead_id)
            return "failed"
        if result.get("status") == "split":
            self._split_lead = int(workflow.bitrix_lead_id)
        return str(result.get("status"))

    async def _course_cards_step(self, workflow: CustomerWorkflow) -> str:
        """With the Settings option on and 2+ courses on the lead: make one Sales and one
        Ops card per course plus the money cards, then move the lead to Deal Won.

        Returns "built", "failed", or anything else to leave the lead to the robots.
        """
        from app.services.course_cards import CourseCardBuilder

        builder = CourseCardBuilder(self.db, self.settings, self.bitrix)
        if not builder.active():
            return "off"
        try:
            result = await builder.build(
                workflow, context=self._student_context_from_workflow(workflow)
            )
        except Exception:
            self._problem("The Bitrix cards for each course were not all made")
            logger.exception("Course cards failed | lead=%s", workflow.bitrix_lead_id)
            return "failed"
        if result.get("status") != "built":
            logger.info(
                "Course cards not used (%s) | lead=%s", result.get("status"), workflow.bitrix_lead_id
            )
            return str(result.get("status"))
        try:
            converted = await self.bitrix.ensure_lead_converted(
                workflow.bitrix_lead_id, self._student_context_from_workflow(workflow)
            )
        except Exception:
            converted = False
            logger.exception("Lead not moved to Deal Won | lead=%s", workflow.bitrix_lead_id)
        if not converted:
            self._problem("The lead was not moved to Deal Won after its cards were made")
            return "failed"
        return "built"

    async def release_admission_hold(self, lead_id: int) -> list[str]:
        """Every course now has its details: finish the Deal Won steps a payment left waiting."""
        from app.models.payment_transaction import PaymentTransaction
        from app.services.admission_service import AdmissionService
        from app.services.payment_followup import Checkpoints

        admissions = AdmissionService(self.db, self.settings, self.bitrix)
        self.last_problems = []
        workflow = self.get_workflow_by_lead(int(lead_id))
        target = None
        if workflow is not None:
            transactions = self.db.scalars(
                select(PaymentTransaction)
                .where(PaymentTransaction.workflow_id == workflow.id)
                .order_by(PaymentTransaction.id.desc())
            ).all()
            for txn in transactions:
                cp = Checkpoints(self.db, txn)
                if cp.meta.get("admission_hold") and not cp.done("trigger"):
                    target = txn
                    break
        if workflow is None or target is None:
            logger.info("Admission hold released with nothing waiting | lead=%s", lead_id)
            admissions.mark_released(int(lead_id), True)
            return []

        cp = Checkpoints(self.db, target)
        meta = cp.meta
        cp.set_meta(admission_hold=False)
        logger.info(
            "Admission details complete; finishing Deal Won | lead=%s txn=%s",
            lead_id,
            target.transaction_id,
        )
        await self._deal_won_steps(
            workflow,
            cp,
            first_payment=True,
            invoice_synced=bool(meta.get("invoice_synced")) or cp.done("invoice"),
            skip_deals=bool(meta.get("skip_deals")),
            dev_simulate=False,
        )
        held_again = bool(cp.meta.get("admission_hold"))
        admissions.mark_released(int(lead_id), not held_again and not self.last_problems)
        if not held_again:
            # A step that failed here (trigger, cards) is retried by the follow-up recovery.
            from app.services.payment_followup import record_outcome

            record_outcome(self.db, target, self.last_problems)
        self.db.commit()
        return list(self.last_problems)

    def _student_context_from_workflow(self, workflow: CustomerWorkflow) -> dict[str, Any]:
        """Build Complete-lead context with student identity from terms acceptance."""
        from app.models.terms_acceptance import TermsAcceptance
        from app.services.terms_service import TermsService

        context: dict[str, Any] = {
            "customer_email": workflow.customer_email,
            "customer_name": workflow.customer_name,
            "customer_phone": workflow.customer_phone,
            "total_amount": str(workflow.total_amount),
            "amount_paid": str(workflow.amount_paid),
            "payment_amount": str(workflow.amount_paid),
            "remaining_balance": str(workflow.remaining_balance),
            "currency": workflow.currency,
        }
        prior = self.db.scalar(
            select(TermsAcceptance)
            .join(PaymentSession)
            .where(PaymentSession.workflow_id == workflow.id)
            .order_by(TermsAcceptance.accepted_at.desc())
        )
        if prior:
            student_name, student_email, student_phone = TermsService._resolve_student_identity(
                course_for=prior.course_for,
                registrant_name=prior.registrant_name or workflow.customer_name,
                registrant_email=prior.registrant_email or workflow.customer_email,
                registrant_phone=prior.registrant_phone or workflow.customer_phone,
                participants=prior.participants_json,
            )
            if student_name:
                context["customer_name"] = student_name
            context["student_email"] = student_email
            context["student_phone"] = student_phone
        return context

    async def _autofill_complete_lead_after_invoice(self, workflow: CustomerWorkflow) -> None:
        """Fill empty Complete-lead fields once Payment Proof exists; convert is separate."""
        lead = await self.bitrix.get_lead(workflow.bitrix_lead_id)
        status = str(lead.get("STATUS_ID") or "").upper()
        if status == "CONVERTED":
            return

        context = self._student_context_from_workflow(workflow)
        i1_date_field = (self.settings.bitrix_field_installment_1_date or "").strip()
        if i1_date_field:
            stamped = lead.get(i1_date_field)
            if stamped:
                context["installment_1_date"] = stamped
            elif workflow.first_payment_at:
                context["installment_1_date"] = workflow.first_payment_at.date().isoformat()
        from app.services import bought_courses

        lead_id = workflow.bitrix_lead_id
        if bought_courses.holds_order(self.db, self.settings, lead_id):
            rows = await bought_courses.order_rows(self.db, self.settings, self.bitrix, lead_id)
            if rows and bought_courses.entries(self.db, lead_id):
                amount = str(sum((Decimal(str(r["price"])) for r in rows), Decimal("0")))
                context["product_names"] = ", ".join(r["productName"] for r in rows[:5])
                context["course_title"] = rows[0]["productName"]
                context["product_total"] = context["total_amount"] = amount
        await self.bitrix.prepare_lead_for_complete_conversion(lead_id, context)
        logger.info(
            "Complete-lead autofill after invoice for lead %s",
            workflow.bitrix_lead_id,
        )

    async def _convert_lead_to_sales_after_first_payment(
        self, workflow: CustomerWorkflow
    ) -> None:
        """Convert Lead → Sales pipeline deal after first payment (backend-owned)."""
        context = self._student_context_from_workflow(workflow)
        if workflow.first_payment_at:
            context["installment_1_date"] = workflow.first_payment_at.date().isoformat()

        if workflow.sales_deal_id:
            logger.info(
                "Skip Lead→Sales convert | lead=%s already has sales_deal_id=%s",
                workflow.bitrix_lead_id,
                workflow.sales_deal_id,
            )
            sales_id = workflow.sales_deal_id
        else:
            sales_id = await self.bitrix.convert_lead_to_sales_deal(
                workflow.bitrix_lead_id, context
            )
            workflow.sales_deal_id = sales_id
            self.db.commit()
            self.db.refresh(workflow)
            logger.info(
                "OK Lead→Sales convert | lead_id=%s sales_deal_id=%s pipeline=%s",
                workflow.bitrix_lead_id,
                sales_id,
                self.settings.bitrix_sales_pipeline_id or "16",
            )

        await self._split_b2c_ops_for_sales(workflow, sales_id, context=context)

    async def _b2c_ids_for_sales_deal(self, sales_deal_id: int) -> list[int] | None:
        """Cards already created for this Sales deal. None means the lookup failed."""
        try:
            found = await self.bitrix.list_b2c_ops_deal_ids_for_sales(sales_deal_id)
        except Exception:
            logger.exception(
                "Could not list B2C Ops cards for sales deal %s", sales_deal_id
            )
            return None
        return [int(deal_id) for deal_id in found if int(deal_id) > 0]

    def _remember_b2c_deal_ids(
        self, workflow: CustomerWorkflow, new_ids: list[int]
    ) -> None:
        """Keep every B2C card for this lead, including cards from earlier Sales deals."""
        ordered: list[int] = []
        seen: set[int] = set()
        raw_existing = list(workflow.b2c_deal_ids or [])
        if workflow.b2c_deal_id:
            raw_existing.insert(0, workflow.b2c_deal_id)
        for raw in [*raw_existing, *new_ids]:
            try:
                deal_id = int(raw)
            except (TypeError, ValueError):
                continue
            if deal_id <= 0 or deal_id in seen:
                continue
            seen.add(deal_id)
            ordered.append(deal_id)
        if not ordered:
            return
        workflow.b2c_deal_ids = ordered
        if not workflow.b2c_deal_id:
            workflow.b2c_deal_id = ordered[0]
        self.db.commit()
        self.db.refresh(workflow)

    async def ensure_b2c_ops_from_sales_deal(self, sales_deal_id: int) -> dict[str, Any]:
        """Bitrix-owned Lead→Sales: Sales outbound webhook creates B2C Ops cards.

        Called when a deal in BITRIX_SALES_PIPELINE_ID hits /webhooks/bitrix24
        (typically first Sales stage). Does not convert the lead.
        """
        if not self.settings.bitrix_backend_b2c_ops_split:
            return {
                "status": "ignored",
                "reason": "b2c_ops_split_disabled",
                "sales_deal_id": sales_deal_id,
            }

        sales = await self.bitrix.get_deal(sales_deal_id)
        sales_pipeline = str(self.settings.bitrix_sales_pipeline_id or "16").strip()
        category = str(sales.get("CATEGORY_ID") or "").strip()
        if sales_pipeline and category != sales_pipeline:
            return {
                "status": "ignored",
                "reason": "not_sales_pipeline",
                "sales_deal_id": sales_deal_id,
                "category_id": category,
                "expected_category_id": sales_pipeline,
            }

        required_stage = (self.settings.bitrix_sales_b2c_split_stage_id or "").strip()
        stage = str(sales.get("STAGE_ID") or "").strip()
        if required_stage and stage != required_stage:
            return {
                "status": "ignored",
                "reason": "not_sales_b2c_split_stage",
                "sales_deal_id": sales_deal_id,
                "stage_id": stage,
                "expected_stage_id": required_stage,
            }

        workflow, _ = await self.resolve_workflow_for_bitrix_deal(sales_deal_id)
        # A cross-sell Sales card: its Ops card is made from its own lead.
        from app.integrations.bitrix import lead_id_from_deal_fields
        from app.services.split_amounts import parent_of

        card_lead = lead_id_from_deal_fields(sales)
        if not parent_of(self.db, card_lead):
            card_lead = None
        if card_lead is None and workflow.sales_deal_id != sales_deal_id:
            workflow.sales_deal_id = sales_deal_id
            self.db.commit()
            self.db.refresh(workflow)

        if workflow.amount_paid <= 0 and workflow.first_payment_at is None:
            logger.warning(
                "B2C Ops split deferred — no payment on workflow yet | "
                "sales=%s lead=%s",
                sales_deal_id,
                workflow.bitrix_lead_id,
            )
            return {
                "status": "ignored",
                "reason": "no_payment_yet",
                "sales_deal_id": sales_deal_id,
                "lead_id": workflow.bitrix_lead_id,
            }

        existing_for_sales = await self._b2c_ids_for_sales_deal(sales_deal_id)
        if existing_for_sales is None:
            return {
                "status": "ignored",
                "reason": "b2c_lookup_failed",
                "sales_deal_id": sales_deal_id,
                "lead_id": workflow.bitrix_lead_id,
            }
        if existing_for_sales:
            self._remember_b2c_deal_ids(workflow, existing_for_sales)
            return {
                "status": "ignored",
                "reason": "b2c_already_split",
                "sales_deal_id": sales_deal_id,
                "b2c_deal_ids": existing_for_sales,
            }

        context = self._student_context_from_workflow(workflow)
        if workflow.first_payment_at:
            context["installment_1_date"] = workflow.first_payment_at.date().isoformat()

        from app.services.order_cards import show_bought_on_card

        await show_bought_on_card(
            self.db, self.settings, self.bitrix,
            lead_id_from_deal_fields(sales) or workflow.bitrix_lead_id, sales_deal_id,
        )
        await self._split_b2c_ops_for_sales(
            workflow, sales_deal_id, context=context, card_lead=card_lead
        )
        self.db.refresh(workflow)
        if not (workflow.b2c_deal_ids or workflow.b2c_deal_id):
            return {
                "status": "error",
                "reason": "b2c_split_produced_no_deals",
                "sales_deal_id": sales_deal_id,
                "lead_id": workflow.bitrix_lead_id,
            }
        return {
            "status": "processed",
            "source": "sales_b2c_ops_split",
            "sales_deal_id": sales_deal_id,
            "lead_id": workflow.bitrix_lead_id,
            "b2c_deal_ids": workflow.b2c_deal_ids or [workflow.b2c_deal_id],
        }

    async def _split_b2c_ops_for_sales(
        self,
        workflow: CustomerWorkflow,
        sales_id: int,
        *,
        context: dict[str, Any] | None = None,
        card_lead: int | None = None,
    ) -> None:
        """One B2C Ops card per Sales course unit (qty expands). Fail-soft."""
        if not self.settings.bitrix_backend_b2c_ops_split:
            logger.info(
                "Backend B2C Ops split disabled "
                "(BITRIX_BACKEND_B2C_OPS_SPLIT=false) | lead=%s sales=%s",
                workflow.bitrix_lead_id,
                sales_id,
            )
            return
        existing_for_sales = await self._b2c_ids_for_sales_deal(sales_id)
        if existing_for_sales:
            logger.info(
                "Skip B2C Ops split | lead=%s sales=%s already has cards=%s",
                workflow.bitrix_lead_id,
                sales_id,
                existing_for_sales,
            )
            self._remember_b2c_deal_ids(workflow, existing_for_sales)
            return
        if existing_for_sales is None:
            logger.warning(
                "Skip B2C Ops split | could not check existing cards for sales=%s lead=%s",
                sales_id,
                workflow.bitrix_lead_id,
            )
            return

        from app.services import bought_courses

        context = context or self._student_context_from_workflow(workflow)
        source_lead = card_lead or workflow.bitrix_lead_id
        try:
            assignee_user_ids: list[int] | None = None
            # Prefer course → Handiling Department among B2C - Student Support users.
            if self.settings.bitrix_b2c_ops_assign_by_course_handling_dept:
                try:
                    rows = await self.bitrix.list_product_rows(
                        owner_type="D", owner_id=sales_id
                    )
                except Exception:
                    rows = []
                if not rows:
                    try:
                        rows = await bought_courses.order_rows(
                            self.db, self.settings, self.bitrix, source_lead
                        )
                    except Exception:
                        rows = []
                from app.integrations.bitrix import (
                    _bundle_display_name,
                    expand_course_bundle_units,
                )
                from app.services.b2c_ops_course_assignment import (
                    assignees_for_course_units,
                )

                rows = await self.bitrix.enrich_product_rows_with_catalog(rows)
                units = expand_course_bundle_units(rows) or [[]]
                course_names = [_bundle_display_name(u) for u in units]
                resolved = await assignees_for_course_units(
                    self.bitrix, course_names, db=self.db
                )
                # Fill gaps with Sales assignee so cards still get an owner.
                sales_deal = await self.bitrix.get_deal(sales_id)
                fallback = sales_deal.get("ASSIGNED_BY_ID")
                try:
                    fallback_id = int(fallback) if fallback not in (None, "", "0") else None
                except (TypeError, ValueError):
                    fallback_id = None
                assignee_user_ids = [
                    int(uid) if uid is not None else fallback_id for uid in resolved
                ]
                logger.info(
                    "B2C Ops assignees from B2C - Student Support × Handiling Department | "
                    "lead=%s courses=%s assigned=%s",
                    workflow.bitrix_lead_id,
                    course_names,
                    assignee_user_ids,
                )
                if not any(a not in (None, 0) for a in assignee_user_ids):
                    assignee_user_ids = None
                    logger.warning(
                        "B2C Ops course Handiling Department mapping empty — "
                        "falling back | lead=%s",
                        workflow.bitrix_lead_id,
                    )

            if (
                assignee_user_ids is None
                and self.settings.bitrix_b2c_ops_assign_from_department
            ):
                from app.models.assignment_cursor import (
                    B2C_OPS_CURSOR_KEY,
                    claim_round_robin_ids,
                )

                employees = await self.bitrix.list_b2c_ops_employees()
                pool = [int(e["id"]) for e in employees if e.get("id")]
                if pool:
                    try:
                        rows = await self.bitrix.list_product_rows(
                            owner_type="D", owner_id=sales_id
                        )
                    except Exception:
                        rows = []
                    if not rows:
                        try:
                            rows = await bought_courses.order_rows(
                                self.db, self.settings, self.bitrix, source_lead
                            )
                        except Exception:
                            rows = []
                    from app.integrations.bitrix import expand_course_bundle_units

                    rows = await self.bitrix.enrich_product_rows_with_catalog(rows)
                    unit_count = max(1, len(expand_course_bundle_units(rows)))
                    assignee_user_ids = claim_round_robin_ids(
                        self.db,
                        key=B2C_OPS_CURSOR_KEY,
                        pool=pool,
                        count=unit_count,
                    )
                    logger.info(
                        "B2C Ops assignees from department | lead=%s pool=%s assigned=%s",
                        workflow.bitrix_lead_id,
                        pool,
                        assignee_user_ids,
                    )
                else:
                    logger.warning(
                        "B2C Ops department has no employees — "
                        "cards keep Sales assignee | lead=%s",
                        workflow.bitrix_lead_id,
                    )

            from app.services.admission_service import AdmissionService

            admissions = AdmissionService(self.db, self.settings, self.bitrix)
            lead_for_ops = source_lead
            currency_for_ops = workflow.currency or self.settings.default_currency or "AED"

            async def admission_fields_for(products: list[dict[str, Any]]) -> dict[str, Any]:
                return await admissions.deal_fields_for_rows(
                    lead_for_ops, products, currency=currency_for_ops
                )

            b2c_ids = await self.bitrix.create_b2c_ops_deals_from_sales(
                sales_deal_id=sales_id,
                lead_id=source_lead,
                context=context,
                assignee_user_ids=assignee_user_ids,
                extra_fields_for=admission_fields_for,
            )
            if b2c_ids:
                self._remember_b2c_deal_ids(workflow, b2c_ids)
                logger.info(
                    "OK B2C Ops split | lead_id=%s sales_deal_id=%s b2c_deal_ids=%s",
                    workflow.bitrix_lead_id,
                    sales_id,
                    b2c_ids,
                )
        except Exception:
            logger.exception(
                "B2C Ops split failed for lead %s sales %s (payment/Sales already saved)",
                workflow.bitrix_lead_id,
                sales_id,
            )

    async def collect_cash(
        self,
        collection_id: int,
        *,
        staff_id: int,
        amount: Decimal | None = None,
        collect_method: str = "cash",
    ) -> CustomerWorkflow:
        from sqlalchemy.exc import IntegrityError

        from app.models.cash_collection import (
            COLLECT_METHOD_CASH,
            COLLECT_METHOD_POS,
            STATUS_CLAIMED,
            STATUS_COLLECTED,
            STATUS_OPEN,
            CashCollection,
        )
        from app.models.staff_user import StaffUser
        from app.services.cash_collection_service import (
            CashCollectionService,
            course_title_from_workflow,
        )

        method = (collect_method or COLLECT_METHOD_CASH).strip().lower()
        if method not in {COLLECT_METHOD_CASH, COLLECT_METHOD_POS}:
            raise ValueError("collect_method must be 'cash' or 'pos'")

        # Lock the collection row so concurrent Collect clicks serialize.
        row = self.db.scalar(
            select(CashCollection).where(CashCollection.id == collection_id).with_for_update()
        )
        if not row:
            raise ValueError("Cash collection not found")
        if row.status == STATUS_COLLECTED:
            raise ValueError("Already collected")
        if row.status == STATUS_OPEN:
            raise ValueError("Claim this collection before recording payment")
        if row.status != STATUS_CLAIMED or row.claimed_by_id != staff_id:
            raise ValueError("Only the claiming employee can collect this payment")
        if not row.proof_path:
            raise ValueError(
                "Upload a payment photo before confirming"
                if method == COLLECT_METHOD_POS
                else "Upload a cash collection photo before confirming"
            )
        if not CashCollectionService(self.db, self.settings)._collection_details_ready(row):
            raise ValueError(
                "Customer must complete the details form and accept terms before payment can be collected"
            )

        staff = self.db.get(StaffUser, staff_id)
        if not staff or not staff.is_active:
            raise ValueError("Staff user not found")

        collect_amount = Decimal(amount if amount is not None else row.due_amount).quantize(
            Decimal("0.01")
        )
        if collect_amount <= 0:
            raise ValueError("Collect amount must be positive")
        if collect_amount > row.due_amount:
            raise ValueError(f"Cannot collect more than due amount {row.due_amount}")

        workflow = self.db.scalar(
            select(CustomerWorkflow)
            .where(CustomerWorkflow.id == row.workflow_id)
            .with_for_update()
        )
        if not workflow:
            raise ValueError("Workflow not found")

        if method == COLLECT_METHOD_POS:
            txn_id = CashCollectionService.new_pos_transaction_id(row.id)
            source_type = COLLECT_METHOD_POS
        else:
            txn_id = CashCollectionService.new_cash_transaction_id(row.id)
            source_type = COLLECT_METHOD_CASH

        existing = self.db.scalar(
            select(PaymentTransaction).where(PaymentTransaction.transaction_id == txn_id)
        )
        if existing:
            raise ValueError("Already collected")

        workflow.amount_paid += collect_amount
        remaining = workflow.remaining_balance
        transaction = PaymentTransaction(
            workflow_id=workflow.id,
            payment_session_id=None,
            transaction_id=txn_id,
            order_id=None,
            amount=collect_amount,
            currency=row.currency or workflow.currency,
            remaining_balance=remaining,
            raw_payload=None,
            source_type=source_type,
            success=True,
            pending=False,
        )
        self.db.add(transaction)

        row.collected_amount = collect_amount
        row.collect_method = method
        row.status = STATUS_COLLECTED
        row.collected_by_id = staff_id
        row.collected_at = datetime.now(timezone.utc)
        try:
            self.db.flush()
        except IntegrityError as exc:
            self.db.rollback()
            raise ValueError("Already collected") from exc

        course = row.course_title or course_title_from_workflow(workflow)
        proof_note = (
            f"Proof on file: {row.proof_original_name}"
            if row.proof_original_name
            else "Proof photo uploaded"
        )
        if method == COLLECT_METHOD_POS:
            comment_prefix = (
                f"POS / card machine payment confirmed via Finance\n"
                f"Collected by: {staff.name} ({staff.email})\n"
                f"Course: {course}\n"
                f"Installment {row.installment_number}\n"
                f"Method: POS (not added to employee cash on hand)\n"
                f"{proof_note}"
            )
            logger.info(
                "POS collected | lead_id=%s installment=%s amount=%s employee=%s",
                workflow.bitrix_lead_id,
                row.installment_number,
                collect_amount,
                staff.email,
            )
        else:
            comment_prefix = (
                f"Cash payment confirmed via Finance\n"
                f"Collected by: {staff.name} ({staff.email})\n"
                f"Course: {course}\n"
                f"Installment {row.installment_number}\n"
                f"Method: Cash (added to employee cash on hand)\n"
                f"{proof_note}"
            )
            logger.info(
                "Cash collected | lead_id=%s installment=%s amount=%s employee=%s",
                workflow.bitrix_lead_id,
                row.installment_number,
                collect_amount,
                staff.email,
            )

        self.last_job_key = await self.apply_recorded_payment_deferred(
            workflow,
            transaction,
            amount=collect_amount,
            currency=row.currency or workflow.currency,
            comment_prefix=comment_prefix,
        )
        self.db.refresh(workflow)
        return workflow

    async def _promote_failed_paymob_to_success(
        self,
        existing: PaymentTransaction,
        data: PaymentWebhookData,
        *,
        dev_simulate: bool = False,
    ) -> CustomerWorkflow | None:
        """Upgrade a prior failed Paymob txn (same transaction_id) to a real credit.

        Fail webhooks persist the Paymob id with status=failed. A later success
        must not be treated as a duplicate — otherwise the customer never pays.
        """
        workflow = existing.workflow
        if workflow is None:
            return None
        session = None
        if existing.payment_session_id:
            session = self.db.get(PaymentSession, existing.payment_session_id)
        if session is None and data.merchant_reference:
            session = self.db.scalar(
                select(PaymentSession).where(
                    PaymentSession.merchant_reference == data.merchant_reference
                )
            )

        logger.warning(
            "Promoting failed Paymob txn %s to success | workflow=%s",
            data.transaction_id,
            workflow.id,
        )
        # Failed path never increments amount_paid — safe to credit once here.
        workflow.amount_paid += data.amount
        existing.status = "success"
        existing.success = True
        existing.pending = False
        existing.error_occured = False
        existing.amount = data.amount
        existing.currency = data.currency
        existing.order_id = data.order_id
        existing.remaining_balance = workflow.remaining_balance
        existing.raw_payload = data.raw_payload
        if session and existing.payment_session_id != session.id:
            existing.payment_session_id = session.id
        apply_paymob_fields(existing, data)
        if session and session.status != SESSION_COMPLETED:
            session.status = SESSION_COMPLETED
            session.completed_at = datetime.now(timezone.utc)
        self.db.flush()
        return await self.apply_recorded_payment(
            workflow,
            existing,
            amount=data.amount,
            currency=data.currency,
            comment_prefix="Payment successful",
            skip_zoho=False,
            skip_deals=False,
            dev_simulate=dev_simulate,
        )

    async def handle_paymob_webhook(
        self, data: PaymentWebhookData, *, dev_simulate: bool = False
    ) -> CustomerWorkflow | None:
        from sqlalchemy.exc import IntegrityError

        existing = self.db.scalar(
            select(PaymentTransaction).where(PaymentTransaction.transaction_id == data.transaction_id)
        )
        if existing:
            logger.info("Duplicate transaction seen: %s status=%s", data.transaction_id, existing.status)
            if (existing.status or "").lower() == "failed" or existing.success is False:
                return await self._promote_failed_paymob_to_success(
                    existing, data, dev_simulate=dev_simulate
                )
            # Money already recorded; re-run CRM/Zoho if that step failed earlier.
            if existing.status == "success" and self._payment_side_effects_incomplete(
                existing.workflow
            ):
                logger.warning(
                    "Retrying post-payment side effects for txn %s workflow %s",
                    data.transaction_id,
                    existing.workflow_id,
                )
                return await self.apply_recorded_payment(
                    existing.workflow,
                    existing,
                    amount=existing.amount,
                    currency=existing.currency or data.currency,
                    comment_prefix="Payment successful",
                    skip_zoho=False,
                    skip_deals=False,
                    dev_simulate=dev_simulate,
                )
            return None

        session = self.db.scalar(
            select(PaymentSession).where(PaymentSession.merchant_reference == data.merchant_reference)
        )
        if not session:
            logger.warning("No payment session for merchant reference %s", data.merchant_reference)
            return None

        workflow = session.workflow
        workflow.amount_paid += data.amount
        remaining = workflow.remaining_balance

        transaction = PaymentTransaction(
            workflow_id=workflow.id,
            payment_session_id=session.id,
            transaction_id=data.transaction_id,
            order_id=data.order_id,
            amount=data.amount,
            currency=data.currency,
            remaining_balance=remaining,
            raw_payload=data.raw_payload,
        )
        apply_paymob_fields(transaction, data)
        self.db.add(transaction)
        # Do not commit here — flush only so a unique-constraint race can roll back
        # before CRM/Zoho side effects. apply_recorded_payment commits once.
        session.status = SESSION_COMPLETED
        session.completed_at = datetime.now(timezone.utc)
        try:
            self.db.flush()
        except IntegrityError:
            self.db.rollback()
            logger.info(
                "Duplicate transaction ignored after race: %s", data.transaction_id
            )
            raced = self.db.scalar(
                select(PaymentTransaction).where(
                    PaymentTransaction.transaction_id == data.transaction_id
                )
            )
            if raced is None:
                return None
            if (raced.status or "").lower() == "failed" or raced.success is False:
                return await self._promote_failed_paymob_to_success(
                    raced, data, dev_simulate=dev_simulate
                )
            if raced.status == "success" and self._payment_side_effects_incomplete(
                raced.workflow
            ):
                return await self.apply_recorded_payment(
                    raced.workflow,
                    raced,
                    amount=raced.amount,
                    currency=raced.currency or data.currency,
                    comment_prefix="Payment successful",
                    skip_zoho=False,
                    skip_deals=False,
                    dev_simulate=dev_simulate,
                )
            return None

        return await self.apply_recorded_payment(
            workflow,
            transaction,
            amount=data.amount,
            currency=data.currency,
            comment_prefix="Payment successful",
            skip_zoho=False,
            skip_deals=False,
            dev_simulate=dev_simulate,
        )

    def _payment_side_effects_incomplete(self, workflow: CustomerWorkflow | None) -> bool:
        """True when money is in DB but Bitrix/Zoho first-payment work may still be missing."""
        if workflow is None:
            return False
        if workflow.amount_paid <= 0:
            return False
        # First payment recorded in DB but first-payment Bitrix path never finished.
        if workflow.first_payment_at is None:
            return True
        if (
            self.settings.bitrix_backend_convert_lead_to_sales
            and not workflow.sales_deal_id
        ):
            return True
        zoho_live = (
            not self.settings.use_mock_integrations
            and bool((self.settings.zoho_refresh_token or "").strip())
            and bool((self.settings.zoho_organization_id or "").strip())
        )
        if zoho_live and not (workflow.zoho_invoice_id or "").strip():
            return True
        return False

    def _payment_success_message(
        self,
        workflow: CustomerWorkflow,
        amount: Decimal,
        currency: str,
        *,
        prefix: str = "Payment successful",
    ) -> str:
        pct = workflow.payment_percentage()
        return (
            f"{prefix}\n"
            f"Amount: {amount} {currency}\n"
            f"Paid: {workflow.amount_paid} / {workflow.total_amount} {workflow.currency} "
            f"({pct:.0f}%)\n"
            f"Remaining: {workflow.remaining_balance} {workflow.currency}\n"
            f"Status: {workflow.payment_status}"
        )

    @staticmethod
    def _paymob_failure_summary(reason: str) -> str:
        lower = reason.lower()
        if "valid email" in lower or ('billing_data' in lower and '"email"' in lower):
            return "Invalid customer email - Paymob rejected the billing email."
        return reason

    @staticmethod
    def _paymob_failure_state_key(reason: str, email: str) -> str:
        """Stable key for deduping Paymob failure alerts (same issue + same email)."""
        normalized_email = (email or "").strip().lower() or "(missing)"
        lower = reason.lower()
        if "valid email" in lower or ('billing_data' in lower and '"email"' in lower):
            kind = "invalid_email"
        else:
            kind = "paymob_error"
        return f"{kind}:{normalized_email}:v2"

    @staticmethod
    def _is_invalid_email_paymob_reason(reason: str) -> bool:
        lower = (reason or "").lower()
        return "valid email" in lower or ('billing_data' in lower and '"email"' in lower)

    @classmethod
    def invalid_email_failure_digest(cls, email: str) -> str:
        state_key = cls._paymob_failure_state_key(
            'billing_data":{"email":["Enter a valid email address."]}',
            email,
        )
        return hashlib.sha256(state_key.encode("utf-8")).hexdigest()

    def is_known_invalid_paymob_email(self, workflow: CustomerWorkflow) -> bool:
        """True when Paymob already rejected this exact billing email (alert was sent)."""
        if not workflow.last_paymob_failure_hash:
            return False
        return workflow.last_paymob_failure_hash == self.invalid_email_failure_digest(
            workflow.customer_email or ""
        )

    async def notify_paymob_link_failure(
        self,
        workflow: CustomerWorkflow,
        *,
        reason: str,
        trigger: str = "payment link",
    ) -> None:
        """Alert the lead owner in Bitrix when Paymob refuses to create a checkout session."""
        email_on_file = (workflow.customer_email or "").strip() or "(missing or blank)"
        state_key = self._paymob_failure_state_key(reason, workflow.customer_email or "")
        digest = hashlib.sha256(state_key.encode("utf-8")).hexdigest()
        if workflow.last_paymob_failure_hash == digest:
            logger.info(
                "SKIP paymob failure notify | lead_id=%s email=%s reason=already_notified",
                workflow.bitrix_lead_id,
                email_on_file,
            )
            return

        summary = self._paymob_failure_summary(reason)
        if self._is_invalid_email_paymob_reason(reason):
            comment = invalid_email_comment(email_on_file)
        else:
            comment = (
                f"Payment link could not be created\n"
                f"Trigger: {trigger}\n"
                f"Issue: {summary}\n"
                f"Email on file: {email_on_file}\n"
                f"Action: Fix the issue on the lead, then re-open the payment stage "
                f"or use Send payment link."
            )
        logger.warning(
            "Paymob link failure | lead_id=%s trigger=%s email=%s reason=%s",
            workflow.bitrix_lead_id,
            trigger,
            email_on_file,
            summary,
        )
        await self._comment_on_workflow_entities(workflow, comment)
        await self._notify_assigned_agent(
            workflow,
            subject=f"Payment link failed - Lead {workflow.bitrix_lead_id}",
            body=comment,
        )
        workflow.last_paymob_failure_hash = digest
        self.db.commit()

    async def _comment_invalid_customer_email(
        self,
        workflow: CustomerWorkflow,
        email: str | None,
    ) -> None:
        """Post once on Bitrix when Contact/lead email fails format checks."""
        comment = invalid_email_comment(email)
        digest = self.invalid_email_failure_digest(email or "")
        if workflow.last_paymob_failure_hash == digest:
            return
        logger.warning(
            "Invalid customer email on lead %s | email=%s",
            workflow.bitrix_lead_id,
            (email or "").strip() or "(empty)",
        )
        await self._comment_on_workflow_entities(workflow, comment)
        workflow.last_paymob_failure_hash = digest
        self.db.commit()

    async def _comment_on_workflow_entities(
        self,
        workflow: CustomerWorkflow,
        comment: str,
        *,
        files: list[tuple[str, bytes]] | None = None,
    ) -> int:
        """Post a timeline comment on lead, estimate (quote), and deals. Returns success count."""
        targets: list[tuple[str, int]] = [("LEAD", workflow.bitrix_lead_id)]
        if workflow.bitrix_estimate_id:
            targets.append(("quote", int(workflow.bitrix_estimate_id)))
        for deal_id in workflow.related_bitrix_deal_ids():
            if deal_id:
                targets.append(("DEAL", deal_id))

        posted = 0
        seen: set[tuple[str, int]] = set()
        for entity_type, entity_id in targets:
            key = (entity_type.upper(), entity_id)
            if key in seen:
                continue
            seen.add(key)
            try:
                await self.bitrix.add_timeline_comment(
                    entity_type=entity_type,
                    entity_id=entity_id,
                    comment=comment,
                    files=files,
                )
                posted += 1
                logger.info(
                    "Payment comment posted on Bitrix %s %s",
                    entity_type.lower(),
                    entity_id,
                )
            except Exception:
                logger.exception(
                    "Failed to post payment comment on Bitrix %s %s",
                    entity_type,
                    entity_id,
                )
        return posted

    async def _notify_assigned_agent(
        self,
        workflow: CustomerWorkflow,
        *,
        subject: str,
        body: str,
    ) -> None:
        try:
            lead = await self.bitrix.get_lead(workflow.bitrix_lead_id)
        except Exception:
            logger.exception(
                "Could not load lead %s to notify assigned agent",
                workflow.bitrix_lead_id,
            )
            return

        owner_raw = lead.get("ASSIGNED_BY_ID") or lead.get("assignedById")
        try:
            owner_id = int(owner_raw or 0)
        except (TypeError, ValueError):
            owner_id = 0
        if owner_id <= 0:
            logger.info("No assigned agent on lead %s - skip chat/email notice", workflow.bitrix_lead_id)
            return

        chat_text = f"{subject}\n\n{body}"
        try:
            await self.bitrix.notify_user(user_id=owner_id, message=chat_text)
        except Exception:
            logger.exception("Failed Bitrix chat notice to user %s for lead %s", owner_id, workflow.bitrix_lead_id)

        agent_email = None
        agent_name = None
        try:
            user = await self.bitrix.get_user(owner_id)
        except Exception:
            logger.exception("Failed to load Bitrix user %s for agent email", owner_id)
            user = None
        if user:
            agent_email, agent_name = _bitrix_user_email_name(user)
        if not agent_email:
            logger.info(
                "Assigned agent %s has no email - chat only | lead_id=%s",
                owner_id,
                workflow.bitrix_lead_id,
            )
            return
        try:
            sent = await asyncio.to_thread(
                self.email.send_agent_payment_notice,
                to_email=agent_email,
                agent_name=agent_name,
                subject=subject,
                body=body,
            )
            if sent:
                logger.info(
                    "Agent payment notice emailed | to=%s lead_id=%s",
                    agent_email,
                    workflow.bitrix_lead_id,
                )
        except Exception:
            logger.exception(
                "Failed SendGrid agent notice | to=%s lead_id=%s",
                agent_email,
                workflow.bitrix_lead_id,
            )

    async def handle_failed_payment(self, data: PaymentWebhookData) -> CustomerWorkflow | None:
        existing = self.db.scalar(
            select(PaymentTransaction).where(PaymentTransaction.transaction_id == data.transaction_id)
        )
        if existing:
            logger.info("Duplicate failed transaction ignored: %s", data.transaction_id)
            return None

        session = self.db.scalar(
            select(PaymentSession).where(PaymentSession.merchant_reference == data.merchant_reference)
        )
        if not session:
            logger.warning("No payment session for failed merchant reference %s", data.merchant_reference)
            return None

        workflow = session.workflow
        transaction = PaymentTransaction(
            workflow_id=workflow.id,
            payment_session_id=session.id,
            transaction_id=data.transaction_id,
            order_id=data.order_id,
            amount=data.amount,
            currency=data.currency,
            remaining_balance=workflow.remaining_balance,
            status="failed",
            raw_payload=data.raw_payload,
        )
        apply_paymob_fields(transaction, data)
        transaction.success = False
        self.db.add(transaction)
        self.db.commit()

        comment = (
            f"Payment failed\n"
            f"Attempted: {data.amount} {data.currency}\n"
            f"Paid so far: {workflow.amount_paid} / {workflow.total_amount} {workflow.currency}\n"
            f"Remaining: {workflow.remaining_balance} {workflow.currency}\n"
            f"Transaction: {data.transaction_id}"
        )
        await self._comment_on_workflow_entities(workflow, comment)
        await self._notify_assigned_agent(
            workflow,
            subject=f"Payment failed - Lead {workflow.bitrix_lead_id}",
            body=comment,
        )
        self.db.refresh(workflow)
        return workflow

    async def handle_paymob_payload(self, payload: dict, signature: str | None = None) -> CustomerWorkflow | None:
        authenticate = getattr(self.paymob, "authenticate_webhook", None)
        if authenticate is not None:
            accepted = await authenticate(payload, signature)
        else:
            accepted = self.paymob.verify_webhook(payload, signature)
        if not accepted:
            raise ValueError("Invalid Paymob webhook signature")

        parse_callback = getattr(self.paymob, "parse_payment_callback", None)
        data = parse_callback(payload) if parse_callback is not None else self.paymob.parse_successful_payment(payload)
        if not data:
            return None
        if not data.success:
            return await self.handle_failed_payment(data)

        return await self.handle_paymob_webhook(data)

    async def handle_tabby_webhook(
        self, payload: dict[str, Any], *, auth_header: str | None
    ) -> CustomerWorkflow | None:
        """Verify Tabby webhook, capture AUTHORIZED payments, credit workflow."""
        if not self.tabby.verify_webhook_auth(auth_header):
            raise ValueError("Invalid Tabby webhook auth")

        data = self.tabby.parse_webhook_payload(payload)
        if not data:
            return None

        payment_id = data.transaction_id
        status = (data.source_sub_type or "").strip().lower()
        merchant_reference = (data.merchant_reference or "").strip()

        session = None
        if merchant_reference:
            session = self.db.scalar(
                select(PaymentSession).where(
                    PaymentSession.merchant_reference == merchant_reference
                )
            )
        if not session and payment_id:
            session = self.db.scalar(
                select(PaymentSession).where(
                    PaymentSession.tabby_payment_id == payment_id
                )
            )
        if not session:
            # Tabby retries on non-200 — session may not be committed yet.
            raise LookupError(
                f"No payment session for Tabby payment {payment_id} ref={merchant_reference or '-'}"
            )

        if not data.merchant_reference:
            data.merchant_reference = session.merchant_reference

        if status in ("rejected", "expired"):
            data.success = False
            if data.amount <= 0:
                data.amount = Decimal(session.charge_amount).quantize(Decimal("0.01"))
            return await self.handle_failed_payment(data)

        if status not in ("authorized", "closed"):
            logger.info(
                "Tabby webhook ignored status=%s payment_id=%s",
                status or "-",
                payment_id,
            )
            return None

        # Idempotent: closed can arrive before/after authorized — credit once.
        existing = self.db.scalar(
            select(PaymentTransaction).where(
                PaymentTransaction.transaction_id == payment_id
            )
        )
        if existing:
            logger.info("Duplicate Tabby transaction ignored: %s", payment_id)
            return None

        captures = payload.get("captures") if isinstance(payload.get("captures"), list) else []
        # Only capture on authorized with empty captures. Never capture again on closed
        # (payment already settled) or when a late authorized arrives after closed.
        needs_capture = status == "authorized" and not captures

        if needs_capture:
            # Confirm server-side before capture (do not trust redirect/webhook alone).
            try:
                verified = await self.tabby.get_payment(payment_id)
            except Exception:
                logger.exception("Tabby get_payment failed payment_id=%s", payment_id)
                raise
            verified_status = str(verified.get("status") or "").strip().upper()
            if verified_status == "CLOSED":
                needs_capture = False
            elif verified_status != "AUTHORIZED":
                logger.info(
                    "Tabby payment not AUTHORIZED yet payment_id=%s status=%s",
                    payment_id,
                    verified_status,
                )
                return None
            else:
                capture_amount = data.amount
                if capture_amount <= 0:
                    capture_amount = Decimal(session.charge_amount).quantize(
                        Decimal("0.01")
                    )
                    data.amount = capture_amount
                await self.tabby.capture_payment(
                    payment_id,
                    amount=capture_amount,
                    reference_id=f"capture-{session.merchant_reference}",
                )

        if data.amount <= 0:
            data.amount = Decimal(session.charge_amount).quantize(Decimal("0.01"))

        data.success = True
        return await self.handle_paymob_webhook(data)

    async def handle_tamara_webhook(
        self, payload: dict[str, Any], *, auth_token: str | None
    ) -> CustomerWorkflow | None:
        """Verify Tamara webhook, authorise+capture on approved, credit workflow."""
        if not self.tamara.verify_webhook_token(auth_token):
            raise ValueError("Invalid Tamara webhook token")

        data = self.tamara.parse_webhook_payload(payload)
        if not data:
            return None

        order_id = data.transaction_id
        event = (data.source_sub_type or "").strip().lower()
        merchant_reference = (data.merchant_reference or "").strip()

        session = None
        if merchant_reference:
            session = self.db.scalar(
                select(PaymentSession).where(
                    PaymentSession.merchant_reference == merchant_reference
                )
            )
        if not session and order_id:
            session = self.db.scalar(
                select(PaymentSession).where(
                    PaymentSession.tamara_order_id == order_id
                )
            )
        if not session:
            raise LookupError(
                f"No payment session for Tamara order {order_id} ref={merchant_reference or '-'}"
            )

        if not data.merchant_reference:
            data.merchant_reference = session.merchant_reference

        if event in (
            "order_declined",
            "order_canceled",
            "order_cancelled",
            "order_expired",
        ):
            data.success = False
            if data.amount <= 0:
                data.amount = Decimal(session.charge_amount).quantize(Decimal("0.01"))
            return await self.handle_failed_payment(data)

        if event not in (
            "order_approved",
            "order_authorised",
            "order_authorized",
            "order_captured",
            "order_fully_captured",
        ):
            logger.info(
                "Tamara webhook ignored event=%s order_id=%s",
                event or "-",
                order_id,
            )
            return None

        # Already credited (idempotent)
        existing = self.db.scalar(
            select(PaymentTransaction).where(
                PaymentTransaction.transaction_id == order_id
            )
        )
        if existing:
            logger.info("Duplicate Tamara transaction ignored: %s", order_id)
            return None

        item_title = "Course payment"
        pricing = session.workflow.pricing_snapshot or {}
        lines = pricing.get("lines") if isinstance(pricing, dict) else None
        if isinstance(lines, list) and lines:
            first = lines[0] if isinstance(lines[0], dict) else {}
            name = (first.get("name") or first.get("product_name") or "").strip()
            if name:
                item_title = name

        charge = Decimal(session.charge_amount).quantize(Decimal("0.01"))
        currency = session.currency or session.workflow.currency or "AED"

        if event == "order_approved":
            auth = await self.tamara.authorise_order(order_id)
            auth_status = str(auth.get("status") or "").strip().lower()
            auto_captured = bool(auth.get("auto_captured"))
            if not auto_captured and auth_status not in (
                "fully_captured",
                "partially_captured",
            ):
                await self.tamara.capture_order(
                    order_id,
                    amount=charge,
                    currency=currency,
                    item_title=item_title,
                )
        elif event in ("order_authorised", "order_authorized"):
            # Authorised webhook: capture if not already
            try:
                order = await self.tamara.get_order(order_id)
                status = str(order.get("status") or "").strip().lower()
            except Exception:
                status = ""
            if status not in ("fully_captured", "partially_captured"):
                await self.tamara.capture_order(
                    order_id,
                    amount=charge,
                    currency=currency,
                    item_title=item_title,
                )
        # order_captured / fully_captured: just credit

        if data.amount <= 0:
            data.amount = charge
        data.currency = currency
        data.success = True
        return await self.handle_paymob_webhook(data)

    async def simulate_payment(
        self,
        *,
        token: str | None = None,
        merchant_reference: str | None = None,
        amount: Decimal | None = None,
    ) -> CustomerWorkflow | None:
        session: PaymentSession | None = None
        if token:
            session = self.session_service.get_session_by_token(token)
        elif merchant_reference:
            session = self.db.scalar(
                select(PaymentSession).where(PaymentSession.merchant_reference == merchant_reference)
            )

        if not session:
            raise ValueError("Payment session not found")

        from app.integrations.paymob import build_mock_paymob_payload

        charge_amount = amount or session.charge_amount
        amount_cents = int(charge_amount * 100)
        txn_id = 100000 + session.id
        order_id = 200000 + session.id

        payload = build_mock_paymob_payload(
            transaction_id=txn_id,
            amount_cents=amount_cents,
            currency=session.currency,
            merchant_order_id=session.merchant_reference,
            order_id=order_id,
            email=session.workflow.customer_email or "customer@example.com",
        )
        data = self.paymob.parse_successful_payment(payload)
        if not data:
            return None
        dev_simulate = not self.settings.use_mock_integrations
        return await self.handle_paymob_webhook(data, dev_simulate=dev_simulate)
