"""A returning student's new purchase is noted on their existing AM card."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.config import get_settings
from app.integrations.factory import get_bitrix_client
from app.models.customer_workflow import CustomerWorkflow
from app.models.payment_transaction import PaymentTransaction
from app.services.am_updates import AmPurchaseUpdates
from app.services.workflow_orchestrator import WorkflowOrchestrator

NOW = datetime.now(timezone.utc)


def _student(lead_id, *, am_card_created=None, am_owner="78250"):
    bitrix = get_bitrix_client()
    bitrix.seed_lead(lead_id, email="sam@example.com", name="Sam Student", amount=Decimal("9500"))
    bitrix._mock_leads[lead_id]["TITLE"] = "Sam Student"
    bitrix._mock_product_rows[("L", lead_id)] = [
        {"productId": 1420, "productName": "ACCA", "price": 6000, "quantity": 1},
        {"productId": 1500, "productName": "CMA", "price": 3500, "quantity": 1},
    ]
    if am_card_created is not None:
        card_id = 990000 + lead_id
        bitrix._mock_deals[card_id] = {
            "ID": card_id,
            "CATEGORY_ID": "48",
            "CONTACT_ID": bitrix._mock_leads[lead_id]["CONTACT_ID"],
            "ASSIGNED_BY_ID": am_owner,
            "DATE_CREATE": am_card_created.isoformat(),
        }
    return bitrix


def _workflow(db, lead_id, *, paid_at=NOW):
    workflow = CustomerWorkflow(
        bitrix_lead_id=lead_id,
        customer_name="Sam Student",
        customer_email="sam@example.com",
        total_amount=Decimal("9500"),
        amount_paid=Decimal("5000"),
        first_payment_at=paid_at,
    )
    db.add(workflow)
    db.commit()
    return workflow


def test_note_is_on_and_todo_is_off_by_default(db_session):
    assert AmPurchaseUpdates(db_session).switches() == {"timeline_note": True, "todo": False}


async def test_returning_student_gets_a_note_on_their_existing_am_card(db_session):
    bitrix = _student(501, am_card_created=NOW - timedelta(days=90))
    result = await AmPurchaseUpdates(db_session).record_purchase(_workflow(db_session, 501))
    assert result["status"] == "updated" and result["am_card"] == 990501
    note = bitrix._mock_timeline_notes[-1]
    assert note["deal_id"] == 990501 and note["title"] == "New purchase: Sam Student"
    assert "ACCA, CMA" in note["text"] and "5,000.00 of 9,500.00" in note["text"]
    assert "/crm/lead/details/501/" in note["text"] or "Lead:" not in note["text"]
    assert not getattr(bitrix, "_mock_todos", [])


async def test_todo_goes_to_the_am_card_owner_when_switched_on(db_session):
    bitrix = _student(502, am_card_created=NOW - timedelta(days=30), am_owner="163588")
    updates = AmPurchaseUpdates(db_session)
    assert updates.set_switches(timeline_note=False, todo=True, staff_id=None) == {
        "timeline_note": False, "todo": True}
    before = len(getattr(bitrix, "_mock_timeline_notes", []))
    await updates.record_purchase(_workflow(db_session, 502))
    assert bitrix._mock_todos[-1]["responsible_id"] == "163588"
    assert len(getattr(bitrix, "_mock_timeline_notes", [])) == before


async def test_new_students_are_skipped(db_session):
    _student(503)  # no AM card at all
    assert (await AmPurchaseUpdates(db_session).record_purchase(
        _workflow(db_session, 503)))["status"] == "new_student"
    # The card the win itself just made (after the payment) does not count.
    _student(504, am_card_created=NOW + timedelta(minutes=1))
    assert (await AmPurchaseUpdates(db_session).record_purchase(
        _workflow(db_session, 504)))["status"] == "new_student"


async def test_the_payment_follow_up_writes_the_note_once(db_session):
    settings = get_settings()
    settings.admissions_enabled = False
    bitrix = _student(505, am_card_created=NOW - timedelta(days=200))
    workflow = _workflow(db_session, 505, paid_at=None)
    txn = PaymentTransaction(
        workflow_id=workflow.id, transaction_id="CASH-505", amount=Decimal("5000"),
        remaining_balance=Decimal("4500"), source_type="cash",
    )
    db_session.add(txn)
    db_session.commit()
    orchestrator = WorkflowOrchestrator(db_session, settings)
    await orchestrator.apply_recorded_payment(workflow, txn, amount=Decimal("5000"), currency="AED")
    await orchestrator.apply_recorded_payment(workflow, txn, amount=Decimal("5000"), currency="AED")
    notes = [n for n in bitrix._mock_timeline_notes if n["deal_id"] == 990505]
    assert len(notes) == 1


def test_admin_can_switch_both(client, db_session, monkeypatch):
    from app.models.staff_user import ROLE_ADMIN
    from tests.test_admin_api import _login, _make_user

    monkeypatch.setenv("STAFF_JWT_SECRET", "test-secret-for-am-updates")
    get_settings.cache_clear()
    _make_user(db_session, email="admin@example.com", role=ROLE_ADMIN)
    headers = _login(client, "admin@example.com")
    assert client.get("/api/staff/admin/am-updates", headers=headers).json() == {
        "timeline_note": True, "todo": False}
    res = client.put("/api/staff/admin/am-updates", headers=headers, json={"todo": True})
    assert res.json() == {"timeline_note": True, "todo": True}
