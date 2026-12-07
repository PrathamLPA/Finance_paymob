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


def test_moving_back_into_the_stage_counts_as_a_new_entry(client, seed_lead, db_session):
    """Leaving the stage tells the backend nothing; a new MOVED_TIME is what shows a return."""
    from datetime import datetime, timedelta, timezone

    from app.routers.webhooks import _moved_into_stage_again

    def stamp(minutes_ago: int) -> str:
        return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()

    old = stamp(30)
    assert _moved_into_stage_again(db_session, 630, {"MOVED_TIME": old}) is False  # first sight, long ago
    assert _moved_into_stage_again(db_session, 630, {"MOVED_TIME": old}) is False  # plain edit
    assert _moved_into_stage_again(db_session, 630, {"MOVED_TIME": stamp(0)}) is True  # moved again
    assert _moved_into_stage_again(db_session, 631, {"MOVED_TIME": stamp(0)}) is True  # first sight, just now
    assert _moved_into_stage_again(db_session, 632, {}) is False  # no MOVED_TIME on the lead


def test_unpaid_link_for_a_later_instalment_is_replaced_on_reentry(client, seed_lead, db_session):
    bitrix = _card_link(client, seed_lead, 633)
    workflow, before = _sessions(db_session, 633)
    before[0].installment_number = 2  # the bad link: instalment 2 although nothing is paid
    db_session.commit()

    bitrix._mock_leads[633]["MOVED_TIME"] = datetime_now_iso()
    result = _robot(client, 633)

    assert result["status"] == "processed", result
    _, after = _sessions(db_session, 633)
    assert next(s for s in after if s.id == before[0].id).status == "expired"
    assert any(s.status != "expired" and (s.installment_number or 1) == 1 for s in after)


def datetime_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


# ── readiness gate: everything is asked for before the approval and the link ──────────

def _ready_lead(lead_id: int, **extra):
    """A lead with a full 3-instalment plan; the tests then break one thing at a time."""
    from app.integrations.factory import get_bitrix_client

    settings = get_settings()
    bitrix = get_bitrix_client()
    bitrix.seed_lead(lead_id, email=f"r{lead_id}@test.com", name="Ready", amount=Decimal("3000"))
    bitrix._mock_leads[lead_id].update({
        settings.bitrix_field_installment_count: "3",
        settings.bitrix_field_installment_1: "1000",
        settings.bitrix_field_installment_2: "1000",
        settings.bitrix_field_installment_2_due_date: "2026-12-20",
        settings.bitrix_field_installment_3: "1000",
        settings.bitrix_field_installment_3_due_date: "2027-01-20",
        **extra,
    })
    return bitrix


def test_missing_instalment_dates_hold_everything_and_say_so(client, db_session, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "bitrix_price_gate_enabled", False)
    bitrix = _ready_lead(640)
    lead = bitrix._mock_leads[640]
    lead[settings.bitrix_field_installment_2_due_date] = ""
    lead[settings.bitrix_field_installment_3_due_date] = ""
    lead["STATUS_ID"] = settings.bitrix_lead_payment_stage_id

    result = _robot(client, 640)

    assert result["status"] == "not_ready", result
    assert any("Installment 2 needs a due date" in p for p in result["problems"])
    assert any("Installment 3 needs a due date" in p for p in result["problems"])
    workflow, sessions = _sessions(db_session, 640)
    assert sessions == [] and not workflow.bitrix_estimate_id
    comments = [c["COMMENT"] for c in bitrix._mock_comments.get(("LEAD", 640), [])]
    assert any("payment link is not generated yet" in c.lower() for c in comments)


def test_once_filled_the_next_entry_goes_through(client, db_session, monkeypatch):
    from app.models.app_setting import AppSetting

    settings = get_settings()
    monkeypatch.setattr(settings, "bitrix_price_gate_enabled", False)
    bitrix = _ready_lead(641)
    lead = bitrix._mock_leads[641]
    lead[settings.bitrix_field_installment_2_due_date] = ""
    lead["STATUS_ID"] = settings.bitrix_lead_payment_stage_id
    assert _robot(client, 641)["status"] == "not_ready"

    lead[settings.bitrix_field_installment_2_due_date] = "2026-12-20"
    row = db_session.get(AppSetting, "payment_readiness:641")
    if row:  # not "repeated within a minute": the agent fixed it and moved the lead again
        row.value = "x|0"
        db_session.commit()
    result = _robot(client, 641)

    assert result["status"] in ("processed", "cash_queued", "pending_approval"), result  # past the readiness check


def test_count_without_any_instalments_is_held(client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "bitrix_price_gate_enabled", False)
    bitrix = _ready_lead(642)
    lead = bitrix._mock_leads[642]
    for code in (
        settings.bitrix_field_installment_1, settings.bitrix_field_installment_2,
        settings.bitrix_field_installment_2_due_date, settings.bitrix_field_installment_3,
        settings.bitrix_field_installment_3_due_date,
    ):
        lead.pop(code, None)
    lead["STATUS_ID"] = settings.bitrix_lead_payment_stage_id
    result = _robot(client, 642)
    assert result["status"] == "not_ready"
    assert any("Number of installments is 3" in p for p in result["problems"])


def test_a_changed_pending_approval_is_replaced_not_reused(db_session):
    """The agent corrected an amount after the request went out: the manager sees the new one."""
    import asyncio

    from app.models.price_approval import STATUS_PENDING, STATUS_SUPERSEDED, PriceApproval
    from app.services.estimate_price_gate import evaluate_price_gate
    from app.services.price_approval_service import PriceApprovalService

    settings = get_settings()
    bitrix = _ready_lead(643)
    bitrix.seed_user(77, email="owner@test.com", name="Owner", department_ids=[5])
    bitrix.seed_user(78, email="boss@test.com", name="Boss", department_ids=[5])
    bitrix.seed_department_manager(5, 78)
    bitrix._mock_leads[643]["ASSIGNED_BY_ID"] = 77
    workflow = CustomerWorkflow(bitrix_lead_id=643, customer_name="Ready", total_amount=Decimal("0"))
    db_session.add(workflow)
    db_session.commit()

    def gate_for(price):
        rows = [{"productId": 11, "productName": "Course", "price": price, "quantity": 1}]
        return evaluate_price_gate(rows, {})

    service = PriceApprovalService(db_session, settings)
    first = asyncio.run(service.request_manager_approval(workflow, gate_for(900), lead=bitrix._mock_leads[643]))
    same = asyncio.run(service.request_manager_approval(workflow, gate_for(900), lead=bitrix._mock_leads[643]))
    assert same.id == first.id  # nothing changed: still the same request

    second = asyncio.run(service.request_manager_approval(workflow, gate_for(1100), lead=bitrix._mock_leads[643]))

    assert second.id != first.id and second.total_payable == "1100.00"
    db_session.refresh(first)
    assert first.status == STATUS_SUPERSEDED
    pending = db_session.query(PriceApproval).filter_by(bitrix_lead_id=643, status=STATUS_PENDING).all()
    assert [a.id for a in pending] == [second.id]


def test_instalments_that_do_not_add_up_are_held_before_approval(client, db_session):
    from app.models.price_approval import PriceApproval

    settings = get_settings()
    bitrix = _ready_lead(644)
    lead = bitrix._mock_leads[644]
    lead[settings.bitrix_field_installment_3] = "500"  # 1000 + 1000 + 500 against 3000
    lead["STATUS_ID"] = settings.bitrix_lead_payment_stage_id

    result = _robot(client, 644)

    assert result["status"] == "not_ready", result
    assert any("total 2500.00 but payable total is 3000.00" in p for p in result["problems"])
    assert db_session.query(PriceApproval).filter_by(bitrix_lead_id=644).count() == 0


def test_the_agent_is_told_after_approval_only_when_switched_on(db_session):
    import asyncio
    from types import SimpleNamespace

    from app.services import approval_notice
    from app.services.workflow_orchestrator import WorkflowOrchestrator

    bitrix = get_bitrix_client()
    bitrix.seed_user(88, email="agent@test.com", name="Agent", department_ids=[5])
    approval = SimpleNamespace(
        bitrix_lead_id=645, total_payable="3000.00", currency="AED",
        lines_payload={"approval_kinds": ["installment"]},
    )
    lead = {"ASSIGNED_BY_ID": "88", "TITLE": "Sam"}
    orchestrator = WorkflowOrchestrator(db_session)
    before = len(bitrix._mock_notifications)

    assert asyncio.run(approval_notice.notify_approved(orchestrator, approval, lead))["status"] == "off"
    assert len(bitrix._mock_notifications) == before

    approval_notice.set_on(db_session, True, None)
    result = asyncio.run(approval_notice.notify_approved(orchestrator, approval, lead))

    assert result["status"] == "sent" and result["bitrix"] is True
    sent = bitrix._mock_notifications[-1]
    assert sent["user_id"] == 88 and "approved installment for Sam" in sent["message"]
