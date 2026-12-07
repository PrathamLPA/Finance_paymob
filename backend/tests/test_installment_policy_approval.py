"""Installment policy → manager approval tests."""

from decimal import Decimal

import pytest

from app.config import get_settings
from app.integrations.factory import get_bitrix_client, get_email_client
from app.services.installment_plan import evaluate_installment_policy
from app.services.price_approval_service import PriceApprovalPending
from app.services.workflow_orchestrator import WorkflowOrchestrator
from tests.test_installment_plan import _settings


def test_policy_first_installment_below_50_percent():
    settings = _settings()
    result = evaluate_installment_policy(
        {"UF_I1": "1000"},
        settings,
        payable_total=Decimal("3000.00"),
        required_percent=50,
    )
    assert result.needs_approval is True
    assert any("below the 50" in r for r in result.reasons)


def test_policy_count_more_than_two():
    settings = _settings()
    lead = {
        "UF_COUNT": "3",
        "UF_I1": "1500",
        "UF_D1": "2026-01-01",
        "UF_I2": "750",
        "UF_D2": "2026-01-15",
        "UF_I3": "750",
        "UF_D3": "2026-01-30",
    }
    result = evaluate_installment_policy(
        lead, settings, payable_total=Decimal("3000.00"), required_percent=50
    )
    assert result.needs_approval is True
    assert result.count_above_two is True
    assert any("more than 2" in r for r in result.reasons)


def test_enum_installment_count_5830_maps_to_three():
    """Bitrix Number Of Installments returns list IDs (5830), not the digit 3."""
    settings = _settings(**{"BITRIX_INSTALLMENT_COUNT_ENUM_MAP": "5826:1,5828:2,5830:3,5832:4"})
    lead = {
        "UF_COUNT": "5830",
        "UF_I1": "1000",
        "UF_D1": "2026-01-01",
        "UF_I2": "1000",
        "UF_D2": "2026-01-15",
        "UF_I3": "1000",
        "UF_D3": "2026-01-30",
    }
    result = evaluate_installment_policy(
        lead, settings, payable_total=Decimal("3000.00"), required_percent=50
    )
    assert result.installment_count == 3
    assert result.count_above_two is True
    assert any("count is 3" in r.lower() for r in result.reasons)


def test_unknown_garbage_count_is_ignored():
    settings = _settings()
    lead = {
        "UF_COUNT": "99999",
        "UF_I1": "1500",
        "UF_D1": "2026-01-01",
        "UF_I2": "1500",
        "UF_D2": "2026-01-20",
    }
    result = evaluate_installment_policy(
        lead, settings, payable_total=Decimal("3000.00"), required_percent=50
    )
    assert result.installment_count == 2
    assert result.count_above_two is False
    assert result.needs_approval is False


def test_missing_amount_flagged_for_manager():
    settings = _settings()
    lead = {
        "UF_COUNT": "2",
        "UF_I1": "1500",
        "UF_D1": "2026-01-01",
        "UF_D2": "2026-01-20",
    }
    result = evaluate_installment_policy(
        lead, settings, payable_total=Decimal("3000.00"), required_percent=50
    )
    assert result.missing_amounts is True
    assert result.needs_approval is True


def test_policy_gap_over_one_month():
    settings = _settings()
    lead = {
        "UF_COUNT": "2",
        "UF_I1": "1500",
        "UF_D1": "2026-01-01",
        "UF_I2": "1500",
        "UF_D2": "2026-03-15",
    }
    result = evaluate_installment_policy(
        lead, settings, payable_total=Decimal("3000.00"), required_percent=50
    )
    assert result.needs_approval is True
    assert any("days after Installment 1" in r for r in result.reasons)


def test_policy_ok_when_rules_pass():
    settings = _settings()
    lead = {
        "UF_COUNT": "2",
        "UF_I1": "1500",
        "UF_D1": "2026-01-01",
        "UF_I2": "1500",
        "UF_D2": "2026-01-20",
    }
    result = evaluate_installment_policy(
        lead, settings, payable_total=Decimal("3000.00"), required_percent=50
    )
    assert result.needs_approval is False


@pytest.mark.asyncio
async def test_installment_policy_requests_manager_approval(db_session, monkeypatch):
    monkeypatch.setenv("BITRIX_PRICE_GATE_ENABLED", "false")
    monkeypatch.setenv("BITRIX_APPROVAL_FALLBACK_EMAIL", "manager@test.com")
    settings = _settings()

    bitrix = get_bitrix_client()
    bitrix.seed_lead(720, email="policy@test.com", name="Policy", amount=Decimal("3000"))
    bitrix._mock_leads[720].update(
        {
            "ASSIGNED_BY_ID": 101,
            settings.bitrix_field_installment_count: "3",
            settings.bitrix_field_installment_1: "1500",
            settings.bitrix_field_installment_1_date: "2026-01-01",
            settings.bitrix_field_installment_2: "750",
            settings.bitrix_field_installment_2_due_date: "2026-01-15",
            settings.bitrix_field_installment_3: "750",
            settings.bitrix_field_installment_3_due_date: "2026-01-30",
        }
    )
    bitrix.seed_user(101, email="owner@test.com", name="Owner", department_ids=[5])
    bitrix.seed_user(202, email="manager@test.com", name="Manager", department_ids=[5])
    bitrix.seed_department_manager(5, 202)

    orchestrator = WorkflowOrchestrator(db_session)
    with pytest.raises(PriceApprovalPending) as pending:
        await orchestrator.initiate_payment_from_lead(720)

    approval = orchestrator.approval_service.get_by_token(
        pending.value.approval_url.rsplit("/", 1)[-1]
    )
    assert approval is not None
    public = orchestrator.approval_service.to_public_dict(approval)
    assert "installment" in public["approval_kinds"]
    assert public["installment_policy"]["needs_approval"] is True
    assert any("more than 2" in r for r in public["installment_policy"]["reasons"])

    emails = get_email_client().sent_emails
    assert emails
    assert "Approval needed" in emails[-1]["subject"]
    assert "Installment policy" in emails[-1]["body"]

    session = await orchestrator.complete_approved_payment(approval.token, note="OK plan")
    assert session.charge_amount == Decimal("1500.00")
    assert session.charge_source == "installment_1"


@pytest.mark.asyncio
async def test_first_installment_below_50_needs_approval_even_without_full_plan(
    db_session, monkeypatch
):
    monkeypatch.setenv("BITRIX_PRICE_GATE_ENABLED", "false")
    monkeypatch.setenv("BITRIX_APPROVAL_FALLBACK_EMAIL", "manager@test.com")
    settings = _settings()

    bitrix = get_bitrix_client()
    bitrix.seed_lead(721, email="low@test.com", name="Low First", amount=Decimal("4000"))
    bitrix._mock_leads[721].update(
        {
            settings.bitrix_field_installment_1: "1000",
        }
    )

    orchestrator = WorkflowOrchestrator(db_session)
    with pytest.raises(PriceApprovalPending) as pending:
        await orchestrator.initiate_payment_from_lead(721)

    approval = orchestrator.approval_service.get_by_token(
        pending.value.approval_url.rsplit("/", 1)[-1]
    )
    public = orchestrator.approval_service.to_public_dict(approval)
    assert "installment" in public["approval_kinds"]
    assert any("below the 50" in r for r in public["installment_policy"]["reasons"])


@pytest.mark.asyncio
async def test_approved_plan_keeps_installment_1_when_its_date_is_still_blank(
    db_session, monkeypatch
):
    """Instalment 1's date is stamped when it is paid, so it is blank at approval time.
    The approved plan must still start with instalment 1, not jump to instalment 2."""
    monkeypatch.setenv("BITRIX_PRICE_GATE_ENABLED", "true")  # the price check stops it first, as in real life
    monkeypatch.setenv("BITRIX_APPROVAL_FALLBACK_EMAIL", "manager@test.com")
    settings = _settings()

    bitrix = get_bitrix_client()
    bitrix.seed_lead(722, email="blank@test.com", name="Blank Date", amount=Decimal("52500"))
    bitrix._mock_leads[722].update(
        {
            settings.bitrix_field_installment_count: "2",
            settings.bitrix_field_installment_1: "26250",
            settings.bitrix_field_installment_2: "26250",
            settings.bitrix_field_installment_2_due_date: "2026-12-05",
        }
    )

    bitrix.seed_lead_products(
        722,
        [{"productId": 4776, "productName": "EV course", "price": 52500, "quantity": 1,
          "taxRate": 5, "taxIncluded": "Y"}],  # 5% VAT inside; not in the catalog: needs approval
    )
    get_settings.cache_clear()

    orchestrator = WorkflowOrchestrator(db_session)
    with pytest.raises(PriceApprovalPending) as pending:
        await orchestrator.initiate_payment_from_lead(722)
    token = pending.value.approval_url.rsplit("/", 1)[-1]

    session = await orchestrator.complete_approved_payment(token, note="OK")

    assert session.installment_number == 1
    assert session.charge_source == "installment_1"
    assert session.charge_amount == Decimal("26250.00")
    plan = sorted(session.workflow.installments, key=lambda r: r.installment_number)
    assert [r.installment_number for r in plan] == [1, 2]


def test_a_saved_plan_missing_installment_1_is_rebuilt_while_nothing_is_paid(db_session):
    """Lead 606780 was saved with only instalment 2. While unpaid it is rebuilt from Bitrix."""
    from datetime import date

    from app.models.customer_workflow import CustomerWorkflow
    from app.models.workflow_installment import WorkflowInstallment
    from app.services.installment_plan import sync_installment_plan_from_lead

    settings = _settings()
    workflow = CustomerWorkflow(
        bitrix_lead_id=723, customer_name="Shallow", customer_email="s@test.com",
        total_amount=Decimal("52500"), amount_paid=Decimal("0"),
    )
    db_session.add(workflow)
    db_session.commit()
    db_session.add(WorkflowInstallment(
        workflow_id=workflow.id, installment_number=2, amount=Decimal("25000"), due_date=date(2026, 12, 5)
    ))
    db_session.commit()
    db_session.refresh(workflow)
    lead = {
        settings.bitrix_field_installment_count: "2",
        settings.bitrix_field_installment_1: "25000",
        settings.bitrix_field_installment_2: "25000",
        settings.bitrix_field_installment_2_due_date: "2026-12-05",
    }

    result = sync_installment_plan_from_lead(
        db_session, workflow, lead, settings, payable_total=Decimal("52500")
    )

    assert result == "replaced"
    assert [r.installment_number for r in sorted(workflow.installments, key=lambda r: r.installment_number)] == [1, 2]
