"""Agent changes Payment Mode in Bitrix after a link was sent, then generates again."""

from decimal import Decimal

from sqlalchemy import select

from app.config import get_settings
from app.integrations.factory import get_bitrix_client
from app.models.cash_collection import CashCollection
from app.models.customer_workflow import CustomerWorkflow
from app.models.payment_session import PaymentSession

CASH = "5774"


def _robot(client, lead_id: int):
    return client.post(
        "/webhooks/bitrix24",
        data={
            "document_id[0]": "crm",
            "document_id[1]": "CCrmDocumentLead",
            "document_id[2]": f"LEAD_{lead_id}",
            "code": "bitrix24.webhook",
        },
    ).json()


def _card_link(client, seed_lead, lead_id: int):
    settings = get_settings()
    seed_lead(lead_id, email=f"mode{lead_id}@test.com", amount=Decimal("4"))
    bitrix = get_bitrix_client()
    bitrix._mock_leads[lead_id]["STATUS_ID"] = settings.bitrix_lead_payment_stage_id
    first = _robot(client, lead_id)
    assert first["status"] == "processed", first
    return bitrix


def _sessions(db_session, lead_id: int):
    db_session.expire_all()
    workflow = db_session.scalar(
        select(CustomerWorkflow).where(CustomerWorkflow.bitrix_lead_id == lead_id)
    )
    return workflow, list(
        db_session.scalars(
            select(PaymentSession).where(PaymentSession.workflow_id == workflow.id)
        ).all()
    )


def test_switch_to_cash_before_payment_replaces_the_link(client, seed_lead, db_session):
    settings = get_settings()
    bitrix = _card_link(client, seed_lead, 620)
    _, before = _sessions(db_session, 620)
    assert [s.channel for s in before] == ["online"]

    bitrix._mock_leads[620][settings.bitrix_field_payment_1_mode] = CASH
    second = _robot(client, 620)

    assert second["status"] == "cash_queued", second
    workflow, after = _sessions(db_session, 620)
    old = next(s for s in after if s.id == before[0].id)
    assert old.status == "expired"
    assert any(s.channel == "cash" and s.status != "expired" for s in after)
    cases = db_session.scalars(
        select(CashCollection).where(CashCollection.workflow_id == workflow.id)
    ).all()
    assert [c.status for c in cases] == ["open"]
    comments = [c["COMMENT"] for c in bitrix._mock_comments.get(("LEAD", 620), [])]
    assert any("Payment mode changed to cash" in c for c in comments)


def test_back_from_cash_to_card_cancels_the_open_cash_case(client, seed_lead, db_session):
    settings = get_settings()
    bitrix = _card_link(client, seed_lead, 621)
    bitrix._mock_leads[621][settings.bitrix_field_payment_1_mode] = CASH
    assert _robot(client, 621)["status"] == "cash_queued"

    bitrix._mock_leads[621][settings.bitrix_field_payment_1_mode] = ""
    # Blank mode: nothing changes (the customer picks on the link).
    assert _robot(client, 621)["reason"] == "payment_link_already_active"

    bitrix._mock_leads[621][settings.bitrix_field_payment_1_mode] = "5770"  # not cash/bank
    third = _robot(client, 621)
    assert third["status"] == "processed", third
    workflow, sessions = _sessions(db_session, 621)
    live = [s for s in sessions if s.status != "expired"]
    assert [s.channel for s in live] == ["online"]
    cases = db_session.scalars(
        select(CashCollection).where(CashCollection.workflow_id == workflow.id)
    ).all()
    assert [c.status for c in cases] == ["cancelled"]


def test_no_switch_once_the_customer_chose_on_the_link(client, seed_lead, db_session):
    settings = get_settings()
    bitrix = _card_link(client, seed_lead, 622)
    _, sessions = _sessions(db_session, 622)
    sessions[0].customer_payment_mode = "card"
    db_session.commit()

    bitrix._mock_leads[622][settings.bitrix_field_payment_1_mode] = CASH
    again = _robot(client, 622)

    assert again["reason"] == "payment_link_already_active"
    _, after = _sessions(db_session, 622)
    assert after[0].status != "expired"
    assert len(after) == 1
