"""A split order's one Finance / Balance Due / Current Revenue / General card stands for the
whole order, and later instalments reach every card the right way."""

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models.lead_split import LeadSplit
from app.models.workflow_card import WorkflowCard
from app.services.crosssell_split import CrossSellSplit
from app.services.order_cards import NotReady, OrderCards
from tests.test_crosssell_split import KEY, PAID, TOTAL, _lead, _workflow

ORIG = "UF_CRM_64461C4D5CF41"
PAID_DEAL = "UF_CRM_1648473806515"


@pytest.fixture
def split_ready(db_session):
    settings = get_settings()
    settings.bitrix_field_lead_crosssell_key = KEY
    settings.bitrix_invoice_sent_trigger_url = "https://bitrix.test/rest/trigger/?target=LEAD_{{ID}}"
    settings.bitrix_field_original_deal_id = ORIG
    CrossSellSplit(db_session).set_on(True, None)
    return settings


def _robots(bitrix, lead_id, *, with_money=True):
    """What the Bitrix robots make after the conversions (Finance etc. only for the parent)."""
    sales_id = 900000 + lead_id
    bitrix._mock_deals[sales_id] = {"ID": sales_id, "CATEGORY_ID": "16", "LEAD_ID": lead_id,
                                    "TITLE": "Sam Student", "OPPORTUNITY": "6000",
                                    "UF_CRM_LEAD_ID": str(lead_id)}
    if with_money:
        for n, category in enumerate(("44", "22", "20", "0"), start=1):
            bitrix._mock_deals[sales_id + n] = {"ID": sales_id + n, "CATEGORY_ID": category,
                                                ORIG: sales_id, "OPPORTUNITY": "6000"}
    for n, lead in enumerate([l for l in bitrix._mock_leads.values()
                              if str(l.get(KEY, "")).startswith(f"LP-{lead_id}-xs-")], start=10):
        bitrix._mock_deals[sales_id + n] = {"ID": sales_id + n, "CATEGORY_ID": "16",
                                            "LEAD_ID": lead["ID"], "TITLE": lead["TITLE"]}
    return sales_id


async def test_the_order_finance_card_carries_the_whole_order(db_session, split_ready):
    bitrix = _lead(801)
    workflow = _workflow(db_session, 801)
    await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    sales_id = _robots(bitrix, 801)

    result = await OrderCards(db_session).complete(workflow)
    assert result["status"] == "completed"
    finance = bitrix._mock_deals[sales_id + 1]
    assert finance["OPPORTUNITY"] == "10000.00"
    assert [r["productName"] for r in bitrix._mock_product_rows[("D", sales_id + 1)]] == ["ACCA", "CMA", "Excel"]
    assert finance[PAID_DEAL] == "5000.00"              # the whole order's payment
    assert finance["UF_CRM_LEAD_ID"] == "801"           # a field that reached Sales late
    note = bitrix._mock_comments[("DEAL", sales_id + 1)][0]["COMMENT"]
    assert "Order of 3 courses" in note and "CMA" in note and "Excel" in note
    for n in (2, 4):                                    # Balance Due, General: whole order too
        assert bitrix._mock_deals[sales_id + n]["OPPORTUNITY"] == "10000.00"
    assert bitrix._mock_deals[sales_id + 3][PAID_DEAL] == "5000.00"  # Current Revenue: this payment
    assert bitrix._mock_deals[sales_id][PAID_DEAL] == "3000.00"      # parent Sales: its own course

    kinds = sorted(c.kind for c in db_session.scalars(
        select(WorkflowCard).where(WorkflowCard.lead_id == 801)).all())
    assert kinds == ["balance_due", "current_revenue", "finance", "general", "sales", "sales", "sales_main"]
    db_session.refresh(workflow)
    assert workflow.finance_deal_id == sales_id + 1 and workflow.sales_deal_id == sales_id

    # Running again changes nothing and adds no second note.
    await OrderCards(db_session).complete(workflow)
    assert len(bitrix._mock_comments[("DEAL", sales_id + 1)]) == 1


async def test_waits_until_the_robots_made_the_cards(db_session, split_ready):
    bitrix = _lead(802)
    workflow = _workflow(db_session, 802)
    await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    with pytest.raises(NotReady):
        await OrderCards(db_session).complete(workflow)          # no Sales card yet
    _robots(bitrix, 802, with_money=False)
    with pytest.raises(NotReady):
        await OrderCards(db_session).complete(workflow)          # no Finance card yet


async def test_later_instalments_reach_every_card_the_right_way(db_session, split_ready):
    from app.services.payment_threshold_service import PaymentThresholdService

    bitrix = _lead(803)
    workflow = _workflow(db_session, 803)
    await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    sales_id = _robots(bitrix, 803)
    await OrderCards(db_session).complete(workflow)
    db_session.refresh(workflow)

    workflow.amount_paid = Decimal("8000")
    db_session.commit()
    await PaymentThresholdService(db_session, get_settings()).apply_after_payment(
        workflow, latest_transaction_id="CASH-803-2"
    )
    deals = bitrix._mock_deals
    assert deals[sales_id + 1][PAID_DEAL] == "8000.00"         # Finance: the whole order
    assert deals[sales_id + 2][PAID_DEAL] == "8000.00"         # Balance Due: the whole order
    assert deals[sales_id][PAID_DEAL] == "4800.00"             # 8000 x 6000 / 10000
    from sqlalchemy import select

    cma_lead = db_session.scalar(
        select(LeadSplit.child_lead_id).where(LeadSplit.course_name == "CMA")
    )  # the copies share the parent's name, so find the course's lead from the split record
    cma = next(
        d for d in deals.values()
        if str(d.get("LEAD_ID")) == str(cma_lead) and d.get("CATEGORY_ID") == "16"
    )
    assert cma[PAID_DEAL] == "2800.00"                         # 8000 x 3500 / 10000
    assert deals[sales_id + 3][PAID_DEAL] == "5000.00"         # Current Revenue untouched


def test_not_split_orders_are_left_alone(db_session, split_ready):
    import asyncio

    _lead(804)
    workflow = _workflow(db_session, 804)
    assert asyncio.run(OrderCards(db_session).complete(workflow))["status"] == "not_split"
    assert TOTAL and PAID


async def test_cards_made_long_after_the_payment_are_still_completed(db_session, split_ready):
    """Deal Won can come days later (required fields still empty), after the first
    six-minute attempts have given up: the recovery pass finishes the Finance card."""
    bitrix = _lead(805)
    workflow = _workflow(db_session, 805)
    await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    service = OrderCards(db_session)
    assert service.unfinished_parents() == [805]
    assert await service.catch_up(805) is False                 # no cards yet: nothing to do

    sales_id = _robots(bitrix, 805)                             # the lead is moved to Deal Won
    assert await service.catch_up(805) is True

    finance = bitrix._mock_deals[sales_id + 1]
    assert finance["OPPORTUNITY"] == "10000.00"
    assert [r["productName"] for r in bitrix._mock_product_rows[("D", sales_id + 1)]] == ["ACCA", "CMA", "Excel"]
    assert service.unfinished_parents() == []                   # not revisited again


async def test_the_money_cards_carry_every_courses_admission_costs(db_session, split_ready):
    from app.models.lead_admission import LeadAdmission
    from app.services.admission_service import product_key

    split_ready.admissions_enabled = True
    bitrix = _lead(806)
    workflow = _workflow(db_session, 806)
    for row, cost in zip(bitrix._mock_product_rows[("L", 806)], ("100", "200", "50")):
        db_session.add(LeadAdmission(
            lead_id=806, product_key=product_key(row), product_name=row["productName"],
            values={"training_cost": cost},
        ))
    db_session.commit()
    await CrossSellSplit(db_session).split(workflow, fire_trigger=True)

    details = await OrderCards(db_session)._order_details(
        806, db_session.scalars(select(LeadSplit).where(LeadSplit.parent_lead_id == 806)).all(), "AED"
    )

    assert any(str(value).startswith("350") for value in details.values()), details


async def test_a_course_without_stock_does_not_block_the_order_cards(db_session, split_ready, monkeypatch):
    bitrix = _lead(807)
    workflow = _workflow(db_session, 807)
    await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    sales_id = _robots(bitrix, 807)

    async def refuse(deal_id, rows):
        raise RuntimeError('crm.deal.productrows.set failed (400 ERROR_CORE): Not enough stock of "ACCA"')

    monkeypatch.setattr(bitrix, "set_deal_rows", refuse)
    service = OrderCards(db_session)
    assert (await service.complete(workflow))["status"] == "completed"
    assert bitrix._mock_deals[sales_id + 1][PAID_DEAL] == "5000.00"
    assert service.unfinished_parents() == []  # not retried for ever
    assert 'Not enough stock of "ACCA"' in bitrix._mock_comments[("DEAL", sales_id + 1)][0]["COMMENT"]
