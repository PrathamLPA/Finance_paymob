"""A link regenerated for the same order reuses the manager's approval."""

from decimal import Decimal

import pytest

from app.config import get_settings
from app.integrations.factory import get_bitrix_client
from app.services.price_approval_service import PriceApprovalPending
from app.services.workflow_orchestrator import WorkflowOrchestrator


def _lead(lead_id: int, price: int):
    bitrix = get_bitrix_client()
    bitrix.seed_user(101, email="owner@test.com", name="Lead Owner", department_ids=[5])
    bitrix.seed_user(202, email="manager@test.com", name="Sales Manager", department_ids=[5])
    bitrix.seed_department_manager(5, 202)
    bitrix.seed_lead(lead_id, email=f"r{lead_id}@test.com", name="Reuse", amount=Decimal(price))
    bitrix._mock_leads[lead_id]["ASSIGNED_BY_ID"] = 101
    bitrix.seed_catalog_product(10, name="AWS", price=Decimal("6000"))
    bitrix.seed_lead_products(
        lead_id,
        [{"productId": 10, "productName": "AWS", "price": price, "quantity": 1,
          "taxRate": 0, "taxIncluded": "Y"}],
    )
    return bitrix


async def _approve_first_link(db_session, lead_id: int):
    orchestrator = WorkflowOrchestrator(db_session)
    with pytest.raises(PriceApprovalPending) as pending:
        await orchestrator.initiate_payment_from_lead(lead_id)
    token = pending.value.approval_url.rsplit("/", 1)[-1]
    session = await orchestrator.complete_approved_payment(token, note="ok")
    assert session is not None
    return orchestrator, session


@pytest.mark.asyncio
async def test_regenerating_the_same_order_does_not_ask_again(db_session, monkeypatch):
    monkeypatch.setenv("BITRIX_PRICE_GATE_ENABLED", "true")
    get_settings.cache_clear()
    _lead(930, 4)
    orchestrator, first = await _approve_first_link(db_session, 930)

    orchestrator.session_service.expire_active_sessions_for_workflow(first.workflow)
    again = await orchestrator.initiate_payment_from_lead(930)

    assert again.id != first.id
    assert orchestrator.approval_service.get_pending_for_lead(930) is None


@pytest.mark.asyncio
async def test_a_different_price_needs_a_new_approval(db_session, monkeypatch):
    monkeypatch.setenv("BITRIX_PRICE_GATE_ENABLED", "true")
    get_settings.cache_clear()
    bitrix = _lead(931, 4)
    orchestrator, first = await _approve_first_link(db_session, 931)

    orchestrator.session_service.expire_active_sessions_for_workflow(first.workflow)
    bitrix.seed_lead_products(
        931,
        [{"productId": 10, "productName": "AWS", "price": 3, "quantity": 1,
          "taxRate": 0, "taxIncluded": "Y"}],
    )
    bitrix._mock_leads[931]["OPPORTUNITY"] = "3"
    with pytest.raises(PriceApprovalPending):
        await orchestrator.initiate_payment_from_lead(931)
