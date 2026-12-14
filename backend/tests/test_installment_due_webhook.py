"""Bitrix BP Outbound webhook → installment due payment link + email."""

import asyncio
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.integrations.factory import get_bitrix_client, get_email_client
from app.models.customer_workflow import CustomerWorkflow
from app.services import daily_check
from app.services.installment_notices import DUBAI_TZ, next_due_installment, today_in_dubai
from app.services.payment_threshold_service import PaymentThresholdService
from app.services.reminder_service import ReminderService
from tests.conftest import SAMPLE_REGISTRANT
from tests.test_bitrix_webhook import _finance_deal


def test_next_due_installment_early_days():
    settings = get_settings()
    today = date(2026, 8, 23)
    lead = {
        settings.bitrix_field_installment_count: 2,
        settings.bitrix_field_installment_1: "500",
        settings.bitrix_field_installment_1_date: "2026-08-01",
        settings.bitrix_field_installment_2: "500",
        settings.bitrix_field_installment_2_due_date: "2026-08-24",
    }
    assert next_due_installment(lead, settings, amount_paid=Decimal("500"), today=today) is None
    slot = next_due_installment(
        lead, settings, amount_paid=Decimal("500"), today=today, early_days=1
    )
    assert slot is not None
    assert slot.number == 2


def test_installment_due_webhook_creates_link_and_emails(client, seed_lead, db_session):
    settings = get_settings()
    deal_id = _finance_deal(client, seed_lead, db_session, 501)
    bitrix = get_bitrix_client()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()

    workflow = db_session.scalar(
        select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == 501)
    )
    assert workflow is not None
    lead_id = workflow.bitrix_lead_id
    bitrix._mock_leads[lead_id].update(
        {
            settings.bitrix_field_client_email: "i2-due@test.com",
            settings.bitrix_field_installment_count: 3,
            settings.bitrix_field_installment_1: "1000",
            settings.bitrix_field_installment_1_date: "2026-01-01",
            settings.bitrix_field_installment_2: "1000",
            settings.bitrix_field_installment_2_due_date: tomorrow,
            settings.bitrix_field_installment_3: "8000",
            settings.bitrix_field_installment_3_due_date: "2026-12-01",
            # I1 was cash; I2 mode blank — installment-due must still issue Paymob link.
            settings.bitrix_field_payment_1_mode: "5774",
        }
    )
    workflow.bitrix_lead_payload = dict(bitrix._mock_leads[lead_id])
    workflow.installment_notices_sent = None
    db_session.commit()

    email_client = get_email_client()
    before = len(email_client.sent_emails)

    response = client.post(
        f"/webhooks/bitrix24/installment-due?deal_id={deal_id}&installment=2",
        data={
            "document_id[0]": "crm",
            "document_id[1]": "CCrmDocumentDeal",
            "document_id[2]": f"DEAL_{deal_id}",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "processed"
    assert body["installment_number"] == 2
    assert body["payment_url"]
    assert len(email_client.sent_emails) > before
    assert "Installment 2" in email_client.sent_emails[-1]["subject"]

    db_session.refresh(workflow)
    assert workflow.installment_notices_sent.get("2")

    second = client.post(
        f"/webhooks/bitrix24/installment-due?deal_id={deal_id}&installment=2"
    ).json()
    assert second["status"] == "ignored"
    assert second["reason"] == "notice_already_sent"


def test_installment_due_still_sends_when_threshold_percent_met(client, seed_lead, db_session):
    """50% threshold met must not block Installment 2+ due links."""
    settings = get_settings()
    deal_id = _finance_deal(client, seed_lead, db_session, 503)
    bitrix = get_bitrix_client()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()

    workflow = db_session.scalar(
        select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == 503)
    )
    assert workflow is not None
    lead_id = workflow.bitrix_lead_id
    bitrix._mock_leads[lead_id].update(
        {
            settings.bitrix_field_client_email: "threshold@test.com",
            settings.bitrix_field_installment_count: 2,
            settings.bitrix_field_installment_1: "5000",
            settings.bitrix_field_installment_1_date: "2026-01-01",
            settings.bitrix_field_installment_2: "5000",
            settings.bitrix_field_installment_2_due_date: tomorrow,
        }
    )
    workflow.bitrix_lead_payload = dict(bitrix._mock_leads[lead_id])
    workflow.total_amount = Decimal("10000")
    workflow.amount_paid = Decimal("5000")  # exactly 50% threshold
    workflow.installment_notices_sent = None
    db_session.commit()

    email_client = get_email_client()
    before = len(email_client.sent_emails)
    body = client.post(
        f"/webhooks/bitrix24/installment-due?deal_id={deal_id}&installment=2"
    ).json()
    assert body["status"] == "processed"
    assert body["installment_number"] == 2
    assert body.get("payment_url")
    assert len(email_client.sent_emails) > before


def test_installment_due_webhook_query_token_auth(client, seed_lead, db_session, monkeypatch):
    deal_id = _finance_deal(client, seed_lead, db_session, 502)
    monkeypatch.setenv("BITRIX_WEBHOOK_SECRET", "bp-secret")
    get_settings.cache_clear()

    rejected = client.post(
        f"/webhooks/bitrix24/installment-due?deal_id={deal_id}&installment=2&token=wrong"
    )
    assert rejected.status_code == 401

    # May ignore for business reasons after auth; must not 401.
    accepted = client.post(
        f"/webhooks/bitrix24/installment-due?deal_id={deal_id}&installment=2&token=bp-secret"
    )
    assert accepted.status_code == 200
    get_settings.cache_clear()


def test_installment_due_resolves_via_original_deal_id(client, seed_lead, db_session):
    """Finance UF Original Deal ID → Sales → LEAD_ID (preferred over Contact)."""
    settings = get_settings()
    lead_id = 593071
    seed_lead(lead_id, email="origdeal@test.com", amount=Decimal("10000"))
    link = client.post(
        "/api/dev/send-payment-link",
        json={
            "lead_id": lead_id,
            "customer_email": "origdeal@test.com",
            "total_amount": "10000",
        },
    ).json()
    client.post(
        f"/api/payment/{link['token']}/accept",
        json={"accepted": True, **SAMPLE_REGISTRANT},
    )
    from app.models.payment_session import PaymentSession

    session = db_session.scalar(
        select(PaymentSession).where(PaymentSession.token == link["token"])
    )
    assert session is not None
    assert (
        client.post(
            "/api/dev/simulate-paymob-webhook",
            json={"merchant_reference": session.merchant_reference, "amount": "1000"},
        ).json()["status"]
        == "ok"
    )

    bitrix = get_bitrix_client()
    workflow = db_session.scalar(
        select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == lead_id)
    )
    assert workflow is not None
    workflow.finance_deal_id = None
    workflow.sales_deal_id = None
    bitrix._mock_leads[lead_id].update(
        {
            settings.bitrix_field_client_email: "origdeal@test.com",
            settings.bitrix_field_installment_count: 2,
            settings.bitrix_field_installment_1: "1000",
            settings.bitrix_field_installment_1_date: "2026-01-01",
            settings.bitrix_field_installment_2: "9000",
            settings.bitrix_field_installment_2_due_date: (
                date.today() + timedelta(days=1)
            ).isoformat(),
        }
    )
    workflow.bitrix_lead_payload = dict(bitrix._mock_leads[lead_id])
    workflow.installment_notices_sent = None

    sales_id = 152410
    finance_id = 152416
    orig_field = settings.bitrix_field_original_deal_id
    bitrix._mock_deals[sales_id] = {
        "ID": sales_id,
        "LEAD_ID": lead_id,
        "TITLE": "Sales",
        "CATEGORY_ID": settings.bitrix_sales_pipeline_id or "16",
    }
    # No CONTACT_ID / LEAD_ID on Finance — only Original Deal ID.
    bitrix._mock_deals[finance_id] = {
        "ID": finance_id,
        "LEAD_ID": None,
        "TITLE": "Finance",
        "CATEGORY_ID": "44",
        orig_field: str(sales_id),
        "STAGE_ID": settings.bitrix_finance_generate_link_stage_id,
    }
    db_session.commit()

    response = client.post(
        "/webhooks/bitrix24/installment-due?installment=2",
        data={
            "document_id[0]": "crm",
            "document_id[1]": "CCrmDocumentDeal",
            "document_id[2]": f"DEAL_{finance_id}",
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "processed"

    db_session.refresh(workflow)
    assert workflow.finance_deal_id == finance_id
    assert workflow.sales_deal_id == sales_id


def test_installment_due_resolves_orphan_finance_deal_via_contact(client, seed_lead, db_session):
    """Finance tunnel often drops LEAD_ID; recover via Sales sibling + Contact."""
    settings = get_settings()
    lead_id = 593070
    seed_lead(lead_id, email="orphan@test.com", amount=Decimal("10000"))
    link = client.post(
        "/api/dev/send-payment-link",
        json={
            "lead_id": lead_id,
            "customer_email": "orphan@test.com",
            "total_amount": "10000",
        },
    ).json()
    client.post(
        f"/api/payment/{link['token']}/accept",
        json={"accepted": True, **SAMPLE_REGISTRANT},
    )
    from app.models.payment_session import PaymentSession

    session = db_session.scalar(
        select(PaymentSession).where(PaymentSession.token == link["token"])
    )
    assert session is not None
    payment = client.post(
        "/api/dev/simulate-paymob-webhook",
        json={"merchant_reference": session.merchant_reference, "amount": "1000"},
    ).json()
    assert payment["status"] == "ok"

    bitrix = get_bitrix_client()
    workflow = db_session.scalar(
        select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == lead_id)
    )
    assert workflow is not None
    workflow.finance_deal_id = None
    workflow.sales_deal_id = None
    contact_id = 7239
    bitrix._mock_leads[lead_id]["CONTACT_ID"] = contact_id
    bitrix._mock_leads[lead_id].update(
        {
            settings.bitrix_field_client_email: "orphan@test.com",
            settings.bitrix_field_installment_count: 2,
            settings.bitrix_field_installment_1: "1000",
            settings.bitrix_field_installment_1_date: "2026-01-01",
            settings.bitrix_field_installment_2: "9000",
            settings.bitrix_field_installment_2_due_date: (
                date.today() + timedelta(days=1)
            ).isoformat(),
        }
    )
    workflow.bitrix_lead_payload = dict(bitrix._mock_leads[lead_id])
    workflow.installment_notices_sent = None

    sales_id = 252410
    finance_id = 252416
    bitrix._mock_deals[sales_id] = {
        "ID": sales_id,
        "LEAD_ID": lead_id,
        "CONTACT_ID": contact_id,
        "TITLE": "Sales",
        "CATEGORY_ID": settings.bitrix_sales_pipeline_id or "16",
    }
    bitrix._mock_deals[finance_id] = {
        "ID": finance_id,
        "LEAD_ID": None,
        "CONTACT_ID": contact_id,
        "TITLE": "Finance",
        "CATEGORY_ID": "44",
        "STAGE_ID": settings.bitrix_finance_generate_link_stage_id,
    }
    db_session.commit()

    response = client.post(
        "/webhooks/bitrix24/installment-due?installment=2",
        data={
            "document_id[0]": "crm",
            "document_id[1]": "CCrmDocumentDeal",
            "document_id[2]": f"DEAL_{finance_id}",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "processed"
    assert body["installment_number"] == 2

    db_session.refresh(workflow)
    assert workflow.finance_deal_id == finance_id


def _plan_on_lead(client, seed_lead, db_session, lead_id, due, **extra):
    """A half-paid two-instalment order whose second instalment falls on `due`."""
    settings = get_settings()
    deal_id = _finance_deal(client, seed_lead, db_session, lead_id)
    bitrix = get_bitrix_client()
    workflow = db_session.scalar(
        select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == lead_id)
    )
    bitrix._mock_leads[lead_id].update(
        {
            settings.bitrix_field_client_email: "loop@test.com",
            settings.bitrix_field_installment_count: 2,
            settings.bitrix_field_installment_1: "5000",
            settings.bitrix_field_installment_1_date: "2026-01-01",
            settings.bitrix_field_installment_2: "5000",
            settings.bitrix_field_installment_2_due_date: due.isoformat(),
            **extra,
        }
    )
    workflow.bitrix_lead_payload = dict(bitrix._mock_leads[lead_id])
    workflow.total_amount = Decimal("10000")
    workflow.amount_paid = Decimal("5000")
    workflow.installment_notices_sent = None
    db_session.commit()
    return deal_id, workflow


def test_calls_wait_until_the_day_before_the_due_date(client, seed_lead, db_session):
    later = today_in_dubai() + timedelta(days=2)
    deal_id, _ = _plan_on_lead(client, seed_lead, db_session, 511, later)
    url = f"/webhooks/bitrix24/installment-due?deal_id={deal_id}"

    assert client.post(url).json()["reason"] == "no_unpaid_installment_due"
    assert client.post(url + "&installment=2").json()["reason"] == "not_due_yet"


def test_a_lost_card_gets_no_link(client, seed_lead, db_session):
    deal_id, _ = _plan_on_lead(client, seed_lead, db_session, 516, today_in_dubai())
    get_bitrix_client()._mock_deals[deal_id]["STAGE_ID"] = "C44:LOSE"

    body = client.post(f"/webhooks/bitrix24/installment-due?deal_id={deal_id}").json()

    assert body["reason"] == "card_lost"


@pytest.mark.asyncio
async def test_daily_check_runs_once_a_day_and_catches_up(client, seed_lead, db_session):
    yesterday = today_in_dubai() - timedelta(days=1)
    _, workflow = _plan_on_lead(client, seed_lead, db_session, 517, yesterday)
    settings = get_settings()
    due_time = datetime.combine(today_in_dubai(), time(11, 5), DUBAI_TZ)
    emails = get_email_client().sent_emails
    before = len(emails)

    assert await daily_check.run_if_due(db_session, settings, due_time.replace(hour=10)) is None
    result = await daily_check.run_if_due(db_session, settings, due_time)

    assert result["sent"] == 1 and result["errors"] == 0
    assert len(emails) == before + 1
    assert await daily_check.run_if_due(db_session, settings, due_time) is None
    db_session.refresh(workflow)
    assert workflow.installment_notices_sent.get("2")


def test_daily_call_reminds_once_two_days_later(client, seed_lead, db_session):
    today = today_in_dubai()
    deal_id, workflow = _plan_on_lead(client, seed_lead, db_session, 512, today)
    url = f"/webhooks/bitrix24/installment-due?deal_id={deal_id}"
    emails = get_email_client().sent_emails

    assert client.post(url).json()["status"] == "processed"
    after_first = len(emails)
    assert client.post(url).json()["reason"] == "notice_already_sent"

    # Two days pass.
    db_session.refresh(workflow)
    earlier = (today - timedelta(days=2)).isoformat()
    workflow.installment_notices_sent = {"2": earlier, "2:sent_on": earlier}
    workflow.bitrix_lead_payload = dict(workflow.bitrix_lead_payload)
    db_session.commit()
    lead = get_bitrix_client()._mock_leads[512]
    lead[get_settings().bitrix_field_installment_2_due_date] = earlier

    assert client.post(url).json()["status"] == "processed"
    assert len(emails) > after_first
    assert "Installment 2" in emails[-1]["subject"]
    after_reminder = len(emails)
    assert client.post(url).json()["reason"] == "notice_already_sent"
    assert len(emails) == after_reminder


def test_daily_call_queues_cash_only_once(client, seed_lead, db_session):
    settings = get_settings()
    today = today_in_dubai()
    deal_id, workflow = _plan_on_lead(
        client,
        seed_lead,
        db_session,
        513,
        today - timedelta(days=5),
        **{settings.bitrix_field_payment_2_mode: "5774"},
    )
    url = f"/webhooks/bitrix24/installment-due?deal_id={deal_id}"

    assert client.post(url).json()["status"] == "processed"
    second = client.post(url).json()

    assert second["reason"] == "notice_already_sent"
    db_session.refresh(workflow)
    assert workflow.installment_notices_sent.get("2")


def test_daily_call_collects_an_unpaid_first_payment_once(client, seed_lead, db_session):
    later = today_in_dubai() + timedelta(days=30)
    deal_id, workflow = _plan_on_lead(client, seed_lead, db_session, 514, later)
    workflow.amount_paid = Decimal("1000")
    workflow.last_reminder_at = None  # no link has gone out yet
    db_session.commit()
    url = f"/webhooks/bitrix24/installment-due?deal_id={deal_id}"
    emails = get_email_client().sent_emails
    before = len(emails)

    body = client.post(url).json()

    assert body["status"] == "processed" and body["installment_number"] == 1
    assert body["payment_url"] and len(emails) > before
    assert client.post(url).json()["reason"] == "notice_already_sent"


def test_first_link_is_not_sent_again_right_after_the_invoice(client, seed_lead, db_session):
    later = today_in_dubai() + timedelta(days=30)
    deal_id, workflow = _plan_on_lead(client, seed_lead, db_session, 521, later)
    workflow.amount_paid = Decimal("0")
    workflow.last_reminder_at = datetime.now(DUBAI_TZ)  # the invoice just went out
    db_session.commit()
    emails = get_email_client().sent_emails
    before = len(emails)

    body = client.post(f"/webhooks/bitrix24/installment-due?deal_id={deal_id}").json()

    assert body["reason"] == "notice_already_sent"
    assert len(emails) == before


def test_daily_call_moves_a_half_paid_card_forward_only(client, seed_lead, db_session):
    settings = get_settings()
    later = today_in_dubai() + timedelta(days=30)
    deal_id, _ = _plan_on_lead(client, seed_lead, db_session, 515, later)
    deals = get_bitrix_client()._mock_deals
    url = f"/webhooks/bitrix24/installment-due?deal_id={deal_id}"

    deals[deal_id]["STAGE_ID"] = settings.bitrix_finance_invoice_stage_id
    client.post(url)
    assert deals[deal_id]["STAGE_ID"] == settings.bitrix_finance_partial_paid_stage_id

    deals[deal_id]["STAGE_ID"] = "C44:FINAL_INVOICE"
    client.post(url)
    assert deals[deal_id]["STAGE_ID"] == "C44:FINAL_INVOICE"


@pytest.mark.asyncio
async def test_two_calls_at_once_send_one_email(client, seed_lead, db_session):
    deal_id, _ = _plan_on_lead(client, seed_lead, db_session, 518, today_in_dubai())
    service = ReminderService(db_session)
    emails = get_email_client().sent_emails
    before = len(emails)

    results = await asyncio.gather(
        service.process_bitrix_installment_due(deal_id),
        service.process_bitrix_installment_due(deal_id, installment_number=2),
    )

    assert sorted(r["status"] for r in results) == ["ignored", "processed"]
    assert len(emails) == before + 1


@pytest.mark.asyncio
async def test_finance_stage_triggers_run_when_they_are_set(client, seed_lead, db_session):
    settings = get_settings()
    deal_id, workflow = _plan_on_lead(client, seed_lead, db_session, 519, today_in_dubai())
    bitrix = get_bitrix_client()
    bitrix._mock_deals[deal_id]["STAGE_ID"] = settings.bitrix_finance_invoice_stage_id
    bitrix._mock_deal_triggers.clear()
    codes = {
        "bitrix_finance_half_paid_trigger_code": "half1",
        "bitrix_finance_installment_2_trigger_code":
            "https://x.bitrix24.com/rest/1/k/crm.automation.trigger/?target=DEAL_1&code=two22",
        "bitrix_finance_fully_paid_trigger_code": "full3",
    }
    before = {name: getattr(settings, name) for name in codes}
    for name, value in codes.items():
        setattr(settings, name, value)
    try:
        client.post(f"/webhooks/bitrix24/installment-due?deal_id={deal_id}")
        assert [code for _, code in bitrix._mock_deal_triggers] == ["half1", "two22"]
        # The trigger moves the card, so the app leaves the stage alone.
        assert bitrix._mock_deals[deal_id]["STAGE_ID"] == settings.bitrix_finance_invoice_stage_id

        db_session.refresh(workflow)
        workflow.amount_paid = workflow.total_amount
        db_session.commit()
        await PaymentThresholdService(db_session).apply_after_payment(
            workflow, latest_transaction_id="TX-LAST"
        )
        assert bitrix._mock_deal_triggers[-1] == (workflow.finance_deal_id, "full3")
    finally:
        for name, value in before.items():
            setattr(settings, name, value)


@pytest.mark.asyncio
async def test_daily_check_sends_a_lost_card_nothing(client, seed_lead, db_session, monkeypatch):
    deal_id, workflow = _plan_on_lead(client, seed_lead, db_session, 520, today_in_dubai())
    get_bitrix_client()._mock_deals[deal_id]["STAGE_ID"] = "C44:LOSE"
    # Even when the ordinary reminders would pick the order up.
    monkeypatch.setattr(ReminderService, "workflows_due_for_reminder", lambda self: [workflow])
    emails = get_email_client().sent_emails
    before = len(emails)

    result = await daily_check.run(db_session, get_settings())

    assert result["sent"] == 0 and result["reminders"] == 0
    assert len(emails) == before

