"""The "Courses & Payments" tab on a deal, and the Deal Lost trigger."""

from app.config import get_settings
from app.services import bought_courses
from app.services.order_summary import order_summary
from app.integrations.factory import get_bitrix_client
from tests.test_bought_courses import (  # noqa: F401
    AI, CHRM, _buy, _children, _lead, _pay, _workflow, bought_ready,
)

ORIG = "UF_CRM_64461C4D5CF41"


async def test_a_finance_card_shows_each_course_and_its_money(db_session, bought_ready):
    bought_ready.bitrix_field_original_deal_id = ORIG
    bitrix = _lead(930)
    await _buy(db_session, 930, (CHRM, 2000), (AI, 1000))
    await _pay(db_session, _workflow(db_session, 930, 3000, 0), 1500)
    # The Finance card is a copy of the first new lead's Sales card, known only by that link.
    first = _children(db_session, 930)[0].child_lead_id
    bitrix._mock_deals[9301] = {"ID": 9301, "CATEGORY_ID": "16", "LEAD_ID": first}
    bitrix._mock_deals[9302] = {"ID": 9302, "CATEGORY_ID": "44", ORIG: "9301"}

    view = await order_summary(db_session, bought_ready, bitrix, 9302)

    assert view["found"] and view["lead_id"] == 930
    assert (view["total"], view["collected"], view["remaining"]) == ("3000.00", "1500.00", "1500.00")
    assert [(c["name"], c["amount"], c["collected"]) for c in view["courses"]] == [
        ("CHRM Course", "2000.00", "1000.00"), ("AI Courses", "1000.00", "500.00")]
    assert [p["amount"] for p in view["payments"]] == ["1500.00"]


async def test_a_card_without_an_order_says_so(db_session, bought_ready):
    bitrix = get_bitrix_client()
    bitrix._mock_deals[9400] = {"ID": 9400, "CATEGORY_ID": "44"}
    assert await order_summary(db_session, bought_ready, bitrix, 9400) == {"found": False}


def test_the_tab_is_served_and_needs_a_bitrix_user(client, db_session, bought_ready):
    assert "Courses and payments" in client.get("/b24/order").text
    assert client.get("/b24/api/deal/9400/order").status_code == 401


async def test_deal_lost_uses_the_trigger_when_it_is_set(db_session, bought_ready):
    bitrix = _lead(931)
    get_settings().bitrix_lead_lost_trigger_code = "abc12"
    try:
        await _buy(db_session, 931, (CHRM, 2000))
        await _pay(db_session, _workflow(db_session, 931, 2000, 0), 2000)
    finally:
        get_settings().bitrix_lead_lost_trigger_code = ""
    assert 931 in bitrix._mock_lead_lost_triggers
    assert bitrix._mock_leads[931]["STATUS_ID"] == "JUNK"
    assert bought_courses.parent_not_bought(db_session, 931)
