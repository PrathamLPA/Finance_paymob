"""A split order: each course's lead holds its share, the app keeps the whole order, and the
one Finance card carries it with the Payment Proof."""

from decimal import Decimal

from app.config import get_settings
from app.models.workflow_installment import WorkflowInstallment
from app.services.crosssell_split import CrossSellSplit
from app.services.order_cards import finance_card_arrived
from app.services.split_amounts import allocate, fitted_plan, write_course_shares
from app.services.workflow_orchestrator import WorkflowOrchestrator
from tests.test_crosssell_split import PAID, TOTAL, _lead, _workflow
from tests.test_order_cards import _robots, split_ready  # noqa: F401  (fixture)

D = Decimal


def _order(db, lead_id):
    """The order that came out wrong: courses 3 and 6, total 9, 6 paid, but the plan still
    says 6 + 6 from before the course was changed."""
    bitrix = _lead(lead_id)
    s = get_settings()
    bitrix._mock_product_rows[("L", lead_id)] = [
        {"productId": 1420, "productName": "ACCA", "price": 3, "quantity": 1},
        {"productId": 1500, "productName": "Accounting", "price": 6, "quantity": 1},
    ]
    bitrix._mock_leads[lead_id].update({
        "OPPORTUNITY": "9", TOTAL: "12|AED", PAID: "6",
        s.bitrix_field_installment_1: "6|AED", s.bitrix_field_installment_2: "6|AED",
        s.bitrix_field_complete_payment_proof: {"id": 1, "name": "proof.png"},
    })
    workflow = _workflow(db, lead_id)
    workflow.total_amount, workflow.amount_paid = D("9"), D("6")
    from datetime import date

    for number, due in ((1, date(2026, 12, 7)), (2, date(2026, 12, 8))):
        db.add(WorkflowInstallment(
            workflow_id=workflow.id, installment_number=number, amount=D("6"), due_date=due
        ))
    db.commit()
    db.refresh(workflow)
    return bitrix, workflow


def _amounts(lead):
    s = get_settings()
    return (lead[TOTAL], lead[PAID], lead[s.bitrix_field_installment_1], lead[s.bitrix_field_installment_2])


def test_shares_add_up_to_the_cent():
    plan = [(1, D("50.00")), (2, D("25.00")), (3, D("25.00"))]
    shares = allocate([D("1"), D("1"), D("1")], D("100"), plan, D("50"))
    assert sum(s.total for s in shares) == D("100.00")
    assert sum(s.paid for s in shares) == D("50.00")
    for position, (_, amount) in enumerate(plan):
        assert sum(s.installments[position][1] for s in shares) == amount
    for share in shares:
        assert sum(a for _, a in share.installments) == share.total
    assert fitted_plan([D("6"), D("6")], D("9")) == [D("6.00"), D("3.00")]
    assert fitted_plan([D("3"), D("3")], D("9")) == [D("3.00"), D("6.00")]


async def test_parent_and_copy_each_hold_their_own_share(db_session, split_ready):  # noqa: F811
    bitrix, workflow = _order(db_session, 901)
    result = await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    child = bitrix._mock_leads[result["leads"][0]["lead_id"]]

    assert _amounts(bitrix._mock_leads[901]) == ("3.00|AED", "2.00", "2.00|AED", "1.00|AED")
    assert _amounts(child) == ("6.00|AED", "4.00", "4.00|AED", "2.00|AED")

    # Running it again must not shrink the shares a second time.
    await write_course_shares(db_session, get_settings(), bitrix, workflow)
    assert _amounts(child) == ("6.00|AED", "4.00", "4.00|AED", "2.00|AED")


async def test_the_parents_share_is_never_read_back_as_the_order(db_session, split_ready):  # noqa: F811
    bitrix, workflow = _order(db_session, 902)
    await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    bitrix._mock_leads[902]["OPPORTUNITY"] = "3"          # the parent now lists one course

    orchestrator = WorkflowOrchestrator(db_session, get_settings())
    await orchestrator.sync_workflow_from_lead(workflow)
    s = get_settings()

    assert workflow.total_amount == D("9") and workflow.remaining_balance == D("3")
    payload = workflow.bitrix_lead_payload                 # what reminders read
    assert payload[s.bitrix_field_installment_1] == "6.00|AED"
    assert payload[s.bitrix_field_installment_2] == "3.00|AED"

    # A total already overwritten with the parent's course price is put back.
    workflow.total_amount = D("3")
    db_session.commit()
    await write_course_shares(db_session, s, bitrix, workflow)
    assert workflow.total_amount == D("9.00")


async def test_the_new_finance_card_is_filled_and_moved_on(db_session, split_ready):  # noqa: F811
    bitrix, workflow = _order(db_session, 903)
    s = get_settings()
    await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    sales_id = _robots(bitrix, 903)
    finance = bitrix._mock_deals[sales_id + 1]
    finance["STAGE_ID"] = s.bitrix_finance_invoice_stage_id   # stuck: no Payment Proof

    result = await finance_card_arrived(db_session, sales_id + 1)

    assert result["status"] == "completed"
    assert finance["OPPORTUNITY"] == "9.00"
    assert D(finance[s.bitrix_field_deal_total_amount]) == D("9")
    assert finance[s.bitrix_field_deal_installment_1] == "6.00|AED"
    assert finance[s.bitrix_field_deal_installment_2] == "3.00|AED"
    assert finance[s.bitrix_field_deal_payment_proof]
    assert finance["STAGE_ID"] == s.bitrix_finance_partial_paid_stage_id
    sales = bitrix._mock_deals[sales_id]
    assert sales[s.bitrix_field_deal_installment_2] == "1.00|AED" and sales[s.bitrix_field_deal_payment_proof]

    # A card somebody has since moved is left where it is.
    finance["STAGE_ID"] = "C44:FINAL_INVOICE"
    await finance_card_arrived(db_session, sales_id + 1)
    assert finance["STAGE_ID"] == "C44:FINAL_INVOICE"


def test_finance_card_webhook_ignores_other_cards(client, db_session):
    bitrix = _lead(904)
    bitrix._mock_deals[5] = {"ID": 5, "CATEGORY_ID": "16"}
    response = client.post("/webhooks/bitrix24/finance-card?deal_id=5")
    assert response.json() == {"status": "ignored", "reason": "not_a_finance_card"}

async def test_a_new_sales_card_gets_the_invoice_and_proof_on_a_single_course_order(db_session, split_ready):  # noqa: F811
    from app.services.order_cards import sales_card_arrived

    s = get_settings()
    bitrix = _lead(905)
    workflow = _workflow(db_session, 905)
    bitrix._mock_leads[905].update({
        s.bitrix_field_complete_payment_proof: {"id": 1}, s.bitrix_field_lead_invoice_file: {"id": 2},
    })
    sales_id = _robots(bitrix, 905)
    finance = bitrix._mock_deals[sales_id + 1]
    finance["STAGE_ID"] = s.bitrix_finance_invoice_stage_id

    result = await sales_card_arrived(db_session, sales_id)

    assert result["status"] == "completed" and workflow.amount_paid
    for deal in (bitrix._mock_deals[sales_id], finance):
        assert deal[s.bitrix_field_deal_payment_proof] and deal[s.bitrix_field_deal_invoice_file]
    assert finance["STAGE_ID"] == s.bitrix_finance_partial_paid_stage_id


async def test_a_cross_sell_card_never_becomes_the_parents_card(db_session, split_ready):  # noqa: F811
    bitrix, workflow = _order(db_session, 906)
    s = get_settings()
    result = await CrossSellSplit(db_session).split(workflow, fire_trigger=True)
    child = result["leads"][0]["lead_id"]
    bitrix._mock_deals[777001] = {"ID": 777001, "CATEGORY_ID": "16", "LEAD_ID": child,
                                  s.bitrix_field_original_deal_id: "777001", "OPPORTUNITY": "6"}

    found, _ = await WorkflowOrchestrator(db_session, s).resolve_workflow_for_bitrix_deal(777001)

    assert found.id == workflow.id
    assert found.sales_deal_id is None and found.finance_deal_id is None
    assert found.total_amount == D("9")
