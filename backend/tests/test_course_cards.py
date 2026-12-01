"""One Sales and one Ops card per course, one set of money cards, all on the lead's contact."""

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.integrations.factory import get_bitrix_client
from app.models.customer_workflow import CustomerWorkflow
from app.models.payment_transaction import PaymentTransaction
from app.models.workflow_card import WorkflowCard
from app.services import course_cards
from app.services.admission_service import AdmissionService
from app.services.course_cards import CourseCardBuilder
from app.services.workflow_orchestrator import WorkflowOrchestrator

KEY = "UF_CRM_CARD_KEY"
MARK = "UF_CRM_CARDS_BY_APP"
STUDENT_NAME_LEAD, STUDENT_NAME_DEAL = "UF_CRM_1771503330575", "UF_CRM_6997027A88DD2"


@pytest.fixture
def cards_ready(db_session):
    settings = get_settings()
    settings.bitrix_field_deal_card_key = KEY
    settings.bitrix_field_lead_cards_by_app = MARK
    settings.bitrix_b2c_pipeline_id = "42"
    settings.bitrix_b2c_ops_assign_by_course_handling_dept = False
    settings.admissions_enabled = True
    CourseCardBuilder(db_session).set_on(True, None)
    return settings


def _lead(lead_id, *courses, paid="10000", total="10000"):
    bitrix = get_bitrix_client()
    bitrix.seed_lead(lead_id, email="sam@example.com", name="Sam Student", amount=Decimal(total))
    lead = bitrix._mock_leads[lead_id]
    lead.update({"TITLE": "Sam Student", "ASSIGNED_BY_ID": "77", STUDENT_NAME_LEAD: "Sam Student"})
    bitrix._mock_product_rows[("L", lead_id)] = [
        {"productId": pid, "productName": name, "price": price, "quantity": 1}
        for pid, name, price in courses
    ]
    return bitrix


def _workflow(db, lead_id, *, total="10000", paid="10000"):
    workflow = CustomerWorkflow(
        bitrix_lead_id=lead_id,
        customer_name="Sam Student",
        customer_email="sam@example.com",
        total_amount=Decimal(total),
        amount_paid=Decimal(paid),
    )
    db.add(workflow)
    db.commit()
    return workflow


def test_off_by_default_and_cannot_turn_on_without_the_marker_fields(db_session):
    builder = CourseCardBuilder(db_session)
    assert builder.is_on() is False and builder.active() is False
    with pytest.raises(ValueError):
        builder.set_on(True, None)


async def test_three_courses_make_three_sales_three_ops_and_one_of_each_money_card(
    db_session, cards_ready
):
    bitrix = _lead(401, (1420, "ACCA", 6000), (1500, "CMA", 3500), (1600, "Excel", 500))
    workflow = _workflow(db_session, 401, total="10000", paid="5000")
    await AdmissionService(db_session).save(
        401,
        [{"key": "p:1500", "values": {"course_duration": "40 Hours", "mode_of_training": "Online"}}],
        user_id=77,
        user_name="Agent",
    )

    result = await CourseCardBuilder(db_session).build(
        workflow, context={"amount_paid": "5000", "total_amount": "10000"}
    )
    assert result["status"] == "built" and result["courses"] == 3

    rows = db_session.scalars(select(WorkflowCard).where(WorkflowCard.lead_id == 401)).all()
    kinds = sorted(r.kind for r in rows)
    assert kinds == ["balance_due", "current_revenue", "finance", "general",
                     "ops", "ops", "ops", "sales", "sales", "sales"]
    deals = {r.kind + (r.course_name or ""): bitrix._mock_deals[r.bitrix_deal_id] for r in rows}

    # Every card is on the lead's contact and carries the lead's own fields.
    contact = bitrix._mock_leads[401]["CONTACT_ID"]
    assert all(str(d["CONTACT_ID"]) == str(contact) for d in deals.values())
    assert all(d[STUDENT_NAME_DEAL] == "Sam Student" for d in deals.values())
    assert all(d[KEY].startswith("LP-401-") for d in deals.values())

    cma_sales, cma_ops = deals["salesCMA"], deals["opsCMA"]
    assert cma_sales["CATEGORY_ID"] == "16" and str(cma_sales["LEAD_ID"]) == "401"
    assert cma_sales["STAGE_ID"] == "C16:NEW"  # half paid
    assert cma_sales["OPPORTUNITY"] == "3500.00"
    # Paid is shared by price: 5000 x 3500/10000.
    assert cma_sales[get_settings().bitrix_field_deal_amount_paid] == "1750.00"
    # The course's own admission details.
    assert cma_sales["UF_CRM_6992F5AE7DBBD"] == "40 Hours"
    assert cma_ops["CATEGORY_ID"] == "42" and cma_ops["UF_CRM_6992F5AE7DBBD"] == "40 Hours"
    assert cma_ops[get_settings().bitrix_field_original_deal_id] == cma_sales["ID"]
    assert "UF_CRM_6992F5AE7DBBD" not in deals["salesACCA"]

    finance = deals["finance"]
    assert finance["CATEGORY_ID"] == "44" and finance["OPPORTUNITY"] == "10000.00"
    assert finance[get_settings().bitrix_field_deal_amount_paid] == "5000"
    assert len(bitrix._mock_product_rows[("D", finance["ID"])]) == 3
    assert len(bitrix._mock_product_rows[("D", cma_sales["ID"])]) == 1
    assert deals["general"]["CATEGORY_ID"] == "0"

    assert bitrix._mock_leads[401][MARK] == "Yes"
    db_session.refresh(workflow)
    assert workflow.sales_deal_id == deals["salesACCA"]["ID"]
    assert workflow.finance_deal_id == finance["ID"]
    assert len(workflow.b2c_deal_ids) == 3


async def test_running_again_never_makes_a_second_card(db_session, cards_ready):
    bitrix = _lead(402, (1420, "ACCA", 6000), (1500, "CMA", 3500))
    workflow = _workflow(db_session, 402)
    await CourseCardBuilder(db_session).build(workflow)
    count = len(bitrix._mock_deals)
    await CourseCardBuilder(db_session).build(workflow)
    assert len(bitrix._mock_deals) == count

    # A card made just before a crash, but not recorded, is found by its key.
    row = db_session.scalar(select(WorkflowCard).where(WorkflowCard.card_key == "LP-402-ops-2"))
    row.bitrix_deal_id = None
    db_session.commit()
    await CourseCardBuilder(db_session).build(workflow)
    assert len(bitrix._mock_deals) == count
    db_session.refresh(row)
    assert row.bitrix_deal_id is not None


async def test_one_course_and_option_off_leave_the_lead_to_the_robots(db_session, cards_ready):
    bitrix = _lead(403, (1420, "ACCA", 6000))
    workflow = _workflow(db_session, 403)
    assert (await CourseCardBuilder(db_session).build(workflow))["status"] == "single_course"
    assert MARK not in bitrix._mock_leads[403]

    _lead(404, (1420, "ACCA", 6000), (1500, "CMA", 3500))
    CourseCardBuilder(db_session).set_on(False, None)
    assert (await CourseCardBuilder(db_session).build(_workflow(db_session, 404)))["status"] == "off"


async def test_payment_makes_the_cards_and_moves_the_lead_to_deal_won(db_session, cards_ready):
    settings = cards_ready
    settings.admissions_hold_deal_won = False
    settings.bitrix_invoice_sent_trigger_url = "https://bitrix.test/rest/trigger/?target=LEAD_{{ID}}"
    bitrix = _lead(405, (1420, "ACCA", 6000), (1500, "CMA", 4000))
    workflow = _workflow(db_session, 405, total="10000", paid="10000")
    txn = PaymentTransaction(
        workflow_id=workflow.id, transaction_id="CASH-405", amount=Decimal("10000"),
        remaining_balance=Decimal("0"), source_type="cash",
    )
    db_session.add(txn)
    db_session.commit()

    await WorkflowOrchestrator(db_session, settings).apply_recorded_payment(
        workflow, txn, amount=Decimal("10000"), currency="AED"
    )
    cards = db_session.scalars(select(WorkflowCard).where(WorkflowCard.lead_id == 405)).all()
    assert len(cards) == 8  # 2 Sales + 2 Ops + Finance, Balance Due, Current Revenue, General
    assert str(bitrix._mock_leads[405]["STATUS_ID"]).upper() == "CONVERTED"
    sales = [bitrix._mock_deals[c.bitrix_deal_id] for c in cards if c.kind == "sales"]
    assert all(s["STAGE_ID"] == "C16:WON" for s in sales)  # paid in full
    # The app's own Sales convert did not run as well.
    assert not any(
        d.get("CATEGORY_ID") == "16" and not str(d.get(KEY) or "").startswith("LP-")
        for d in bitrix._mock_deals.values()
    )


def test_field_map_covers_the_deal_won_fields():
    mapped = course_cards.field_map()
    for lead_code in ("UF_CRM_1771503410009", "UF_CRM_1771499914629", "UF_CRM_1772455024093",
                      "UF_CRM_1684373846380", "UF_CRM_1771503330575"):
        assert lead_code in mapped


def test_admin_switch_needs_setup(client, db_session, monkeypatch):
    from app.models.staff_user import ROLE_ADMIN
    from tests.test_admin_api import _login, _make_user

    monkeypatch.setenv("STAFF_JWT_SECRET", "test-secret-for-course-cards")
    get_settings.cache_clear()
    _make_user(db_session, email="admin@example.com", role=ROLE_ADMIN)
    headers = _login(client, "admin@example.com")
    info = client.get("/api/staff/admin/course-cards", headers=headers).json()
    assert info["enabled"] is False and info["missing_setup"]
    res = client.put("/api/staff/admin/course-cards", headers=headers, json={"enabled": True})
    assert res.status_code == 400 and "robots" in res.json()["detail"]
