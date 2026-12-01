"""Cross-sell split: the paid lead keeps its first course, every other course gets its own lead."""

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.integrations.factory import get_bitrix_client
from app.models.customer_workflow import CustomerWorkflow
from app.models.lead_admission import LeadAdmission
from app.models.lead_split import LeadSplit
from app.models.payment_transaction import PaymentTransaction
from app.services.admission_service import AdmissionService
from app.services.crosssell_split import CrossSellSplit
from app.services.workflow_orchestrator import WorkflowOrchestrator

KEY = "UF_CRM_LP_CROSSSELL_KEY"
TOTAL, PAID = "UF_CRM_1684374599490", "UF_CRM_1771500781458"
TRIGGER = "https://bitrix.test/rest/trigger/?target=LEAD_{{ID}}"


@pytest.fixture
def split_ready(db_session):
    settings = get_settings()
    settings.bitrix_field_lead_crosssell_key = KEY
    settings.admissions_enabled = True
    settings.bitrix_invoice_sent_trigger_url = TRIGGER
    CrossSellSplit(db_session).set_on(True, None)
    return settings


def _lead(lead_id):
    bitrix = get_bitrix_client()
    bitrix.seed_lead(lead_id, email="sam@example.com", name="Sam Student", amount=Decimal("10000"))
    bitrix._mock_leads[lead_id].update({
        "TITLE": "Sam Student", "STATUS_ID": "PAYMENT_RECEIVED", "ASSIGNED_BY_ID": "77",
        "SOURCE_ID": "WEB", TOTAL: "10000|AED", PAID: "5000",
        "PHONE": [{"ID": "9", "VALUE": "+971500000000", "VALUE_TYPE": "WORK"}],
        "UF_CRM_1771503330575": "Sam Student",
    })
    bitrix._mock_product_rows[("L", lead_id)] = [
        {"productId": 1420, "productName": "ACCA", "price": 6000, "quantity": 1},
        {"productId": 1500, "productName": "CMA", "price": 3500, "quantity": 1},
        {"productId": 1600, "productName": "Excel", "price": 500, "quantity": 1},
    ]
    bitrix._mock_comments[("LEAD", lead_id)] = [
        {"id": 1, "COMMENT": "Student wants weekend classes", "CREATED": "2026-11-29T10:00:00",
         "FILES": {"5": {"id": 5, "name": "passport.pdf"}}},
    ]
    return bitrix


def _workflow(db, lead_id):
    workflow = CustomerWorkflow(
        bitrix_lead_id=lead_id, customer_name="Sam Student", customer_email="sam@example.com",
        total_amount=Decimal("10000"), amount_paid=Decimal("5000"),
    )
    db.add(workflow)
    db.commit()
    return workflow


def test_off_by_default_and_needs_its_field(db_session):
    split = CrossSellSplit(db_session)
    assert split.is_on() is False
    with pytest.raises(ValueError):
        split.set_on(True, None)


async def test_three_courses_become_the_parent_plus_two_cross_sell_leads(db_session, split_ready):
    bitrix = _lead(701)
    await AdmissionService(db_session).save(
        701, [{"key": "p:1500", "values": {"course_duration": "40 Hours"}}], user_id=77, user_name="A"
    )
    result = await CrossSellSplit(db_session).split(_workflow(db_session, 701), fire_trigger=True)
    assert result["status"] == "split"
    children = {l["course"]: bitrix._mock_leads[l["lead_id"]] for l in result["leads"]}
    assert set(children) == {"CMA", "Excel"}

    cma = children["CMA"]
    assert cma["TITLE"] == "Cross-sell - Sam Student - CMA"
    assert cma["STATUS_ID"] == "PAYMENT_RECEIVED" and cma["ASSIGNED_BY_ID"] == "77"
    assert str(cma["CONTACT_ID"]) == str(bitrix._mock_leads[701]["CONTACT_ID"])
    assert cma["SOURCE_ID"] == "WEB" and cma["UF_CRM_1771503330575"] == "Sam Student"
    assert cma["PHONE"] == [{"VALUE": "+971500000000", "VALUE_TYPE": "WORK"}]  # no copied IDs
    assert cma["OPPORTUNITY"] == "3500.00" and cma[KEY] == "LP-701-xs-1"
    assert cma[TOTAL] == "3500.00|AED" and cma[PAID] == "1750.00"  # its share of the payment
    assert cma["UF_CRM_1771238558828"] == "40 Hours"                  # its admission details
    assert [r["productName"] for r in bitrix._mock_product_rows[("L", cma["ID"])]] == ["CMA"]

    # The parent keeps its first course, and the WHOLE order's payment (finance is per order).
    assert [r["productName"] for r in bitrix._mock_product_rows[("L", 701)]] == ["ACCA"]
    assert bitrix._mock_leads[701][PAID] == "5000" and bitrix._mock_leads[701][TOTAL] == "10000|AED"

    # Timeline: a payment summary, then the parent's comments with their files.
    notes = bitrix._mock_comments[("LEAD", cma["ID"])]
    assert "1,750.00 paid of 3,500.00" in notes[0]["COMMENT"]
    assert "Student wants weekend classes" in notes[1]["COMMENT"] and notes[1]["FILES"] == ["passport.pdf"]
    assert any("cross-sell leads" in c["COMMENT"] for c in bitrix._mock_comments[("LEAD", 701)])

    # Admission details travel with the course, so nobody is asked again.
    copied = db_session.scalar(select(LeadAdmission).where(LeadAdmission.lead_id == cma["ID"]))
    assert copied is not None and copied.values["course_duration"] == "40 Hours"

    # Both new leads went through the same trigger as the parent.
    assert {cma["ID"], children["Excel"]["ID"]} <= set(bitrix._mock_invoice_sent_triggers)


async def test_running_again_makes_nothing_twice(db_session, split_ready):
    bitrix = _lead(702)
    workflow = _workflow(db_session, 702)
    await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    leads, comments = len(bitrix._mock_leads), sum(len(v) for v in bitrix._mock_comments.values())
    triggers = list(bitrix._mock_invoice_sent_triggers)
    result = await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    assert result["status"] == "split"
    assert len(bitrix._mock_leads) == leads
    assert sum(len(v) for v in bitrix._mock_comments.values()) == comments
    assert bitrix._mock_invoice_sent_triggers == triggers


async def test_one_course_is_left_alone(db_session, split_ready):
    bitrix = _lead(703)
    bitrix._mock_product_rows[("L", 703)] = bitrix._mock_product_rows[("L", 703)][:1]
    assert (await CrossSellSplit(db_session).split(_workflow(db_session, 703), fire_trigger=True))[
        "status"] == "single_course"


async def test_payment_splits_the_lead_then_triggers_everything(db_session, split_ready):
    settings = split_ready
    settings.admissions_hold_deal_won = False
    settings.bitrix_backend_convert_lead_to_sales = False
    bitrix = _lead(704)
    workflow = _workflow(db_session, 704)
    txn = PaymentTransaction(
        workflow_id=workflow.id, transaction_id="CASH-704", amount=Decimal("5000"),
        remaining_balance=Decimal("5000"), source_type="cash",
    )
    db_session.add(txn)
    db_session.commit()
    await WorkflowOrchestrator(db_session, settings).apply_recorded_payment(
        workflow, txn, amount=Decimal("5000"), currency="AED"
    )
    splits = db_session.scalars(select(LeadSplit).where(LeadSplit.parent_lead_id == 704)).all()
    assert len(splits) == 2 and all(s.triggered for s in splits)
    assert [r["productName"] for r in bitrix._mock_product_rows[("L", 704)]] == ["ACCA"]
    assert 704 in bitrix._mock_invoice_sent_triggers  # the parent goes on as before


async def test_a_trigger_failure_stops_before_deal_won_and_retries(db_session, split_ready, monkeypatch):
    bitrix = _lead(705)
    workflow = _workflow(db_session, 705)
    real = bitrix.trigger_invoice_sent

    async def flaky(lead_id):
        if lead_id != 705:
            raise RuntimeError("Bitrix busy")
        return await real(lead_id)

    monkeypatch.setattr(bitrix, "trigger_invoice_sent", flaky)
    with pytest.raises(RuntimeError):
        await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    monkeypatch.setattr(bitrix, "trigger_invoice_sent", real)
    result = await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    assert result["status"] == "split"
    assert len([l for l in bitrix._mock_leads.values() if str(l.get(KEY, "")).startswith("LP-705-")]) == 2
