"""The Admissions form holds what was BOUGHT; the lead's Products stay as the enquiry."""

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.integrations.factory import get_bitrix_client
from app.models.customer_workflow import CustomerWorkflow
from app.models.lead_split import LeadSplit
from app.models.payment_transaction import PaymentTransaction
from app.models.workflow_card import WorkflowCard
from app.services import admission_push, bought_courses
from app.services.admission_service import AdmissionService
from app.services.crosssell_split import CrossSellSplit
from app.services.order_cards import OrderCards, sales_card_arrived
from app.services.payment_readiness import problems_for
from app.services.workflow_orchestrator import WorkflowOrchestrator

KEY = "UF_CRM_LP_CROSSSELL_KEY"
TOTAL, PAID = "UF_CRM_1684374599490", "UF_CRM_1771500781458"
SOURCE_CS, YES, NO = "UF_CRM_1796726707306", "19856", "19858"
ORIG = "UF_CRM_64461C4D5CF41"

CHRP, CHRM, AI, AI_OFFER, POWERBI = 378, 400, 12686, 12688, 500


@pytest.fixture
def bought_ready(db_session):
    settings = get_settings()
    settings.admissions_enabled = True
    settings.admissions_bought_courses = True
    settings.admissions_hold_deal_won = False
    settings.bitrix_field_lead_crosssell_key = KEY
    settings.bitrix_field_original_deal_id = ORIG
    settings.bitrix_backend_convert_lead_to_sales = False
    settings.bitrix_invoice_sent_trigger_url = "https://bitrix.test/rest/trigger/?target=LEAD_{{ID}}"
    CrossSellSplit(db_session).set_on(True, None)
    admission_push.reset()
    yield settings
    admission_push.reset()


def _lead(lead_id, *, enquired=((CHRP, "CHRP Course"),)):
    bitrix = get_bitrix_client()
    bitrix.seed_catalog_product(CHRP, name="CHRP Course", price=Decimal("3500"))
    bitrix.seed_catalog_product(CHRM, name="CHRM Course", price=Decimal("2000"))
    bitrix.seed_catalog_product(AI, name="AI Courses", price=Decimal("0"))
    bitrix.seed_catalog_product(AI_OFFER, name="AI Courses", price=Decimal("1000"), parent_id=AI)
    bitrix.seed_catalog_product(POWERBI, name="Power BI", price=Decimal("1500"))
    bitrix.seed_lead(lead_id, email="sam@example.com", name="Sam Student", amount=Decimal("0"))
    bitrix._mock_leads[lead_id].update({
        "TITLE": "Sam Student", "STATUS_ID": "10", "SOURCE_ID": "WEB", "COMPANY_TITLE": "Sam Training",
        "PHONE": [{"ID": "9", "VALUE": "+971500000000", "VALUE_TYPE": "WORK"}],
    })
    bitrix._mock_product_rows[("L", lead_id)] = [
        {"productId": pid, "productName": name, "price": 0, "quantity": 1} for pid, name in enquired
    ]
    return bitrix


def _items(*courses):
    return [
        {"key": f"p:{pid}", "product_id": pid, "price": str(price), "tax_rate": 5, "values": {}}
        for pid, price in courses
    ]


async def _buy(db, lead_id, *courses):
    return await AdmissionService(db).save(lead_id, _items(*courses), user_id=7, user_name="Agent")


def _workflow(db, lead_id, total, paid):
    workflow = CustomerWorkflow(
        bitrix_lead_id=lead_id, customer_name="Sam Student", customer_email="sam@example.com",
        total_amount=Decimal(total), amount_paid=Decimal(paid),
    )
    db.add(workflow)
    db.commit()
    return workflow


async def _pay(db, workflow, amount):
    # As the payment handlers do: the money is on the order before the follow-up runs.
    workflow.amount_paid = Decimal(amount)
    txn = PaymentTransaction(
        workflow_id=workflow.id, transaction_id=f"CASH-{workflow.bitrix_lead_id}",
        amount=Decimal(amount), remaining_balance=Decimal(workflow.total_amount) - Decimal(amount),
        source_type="cash",
    )
    db.add(txn)
    db.commit()
    await WorkflowOrchestrator(db).apply_recorded_payment(
        workflow, txn, amount=Decimal(amount), currency="AED"
    )


def _products(bitrix, owner, owner_id):
    return [r["productName"] for r in bitrix._mock_product_rows.get((owner, owner_id), [])]


def _children(db, lead_id):
    return db.scalars(
        select(LeadSplit).where(LeadSplit.parent_lead_id == lead_id).order_by(LeadSplit.id)
    ).all()


# ── the form ────────────────────────────────────────────────────────────────
async def test_the_form_records_what_was_bought_and_leaves_the_products(db_session, bought_ready):
    bitrix = _lead(901)
    view = await AdmissionService(db_session).form_view(901)
    assert view["bought_mode"] and not view["locked"] and view["courses"] == []
    assert [(e["name"], e["family_id"]) for e in view["enquired"]] == [("CHRP Course", CHRP)]

    view = await _buy(db_session, 901, (CHRP, "3,000"), (AI, 1050))
    assert [(c["name"], c["price"], c["tax_rate"]) for c in view["courses"]] == [
        ("CHRP Course", "3000.00", 5.0), ("AI Courses", "1050.00", 5.0)]
    # A course with variations goes on rows as its offer, matched on the course itself.
    assert (view["courses"][1]["product_id"], view["courses"][1]["family_id"]) == (AI_OFFER, AI)
    assert bitrix._mock_leads[901][TOTAL] == "4050.00|AED"
    lead = bitrix._mock_leads[901]
    assert (lead["OPPORTUNITY"], lead["CURRENCY_ID"], lead["IS_MANUAL_OPPORTUNITY"]) == (
        "4050.00", "AED", "Y")
    assert _products(bitrix, "L", 901) == ["CHRP Course"]
    assert view["errors"] == {}

    # Saving again changes amounts and removes courses.
    view = await AdmissionService(db_session).save(
        901, _items((CHRP, 3200)), user_id=7, user_name="Agent")
    assert [c["price"] for c in view["courses"]] == ["3200.00"]
    assert bitrix._mock_leads[901][TOTAL] == "3200.00|AED"
    assert bitrix._mock_leads[901]["OPPORTUNITY"] == "3200.00"  # follows every change


async def test_a_course_without_an_amount_is_marked(db_session, bought_ready):
    _lead(902)
    view = await _buy(db_session, 902, (CHRP, ""), (CHRM, "abc"))
    assert set(view["errors"]) == {f"p:{CHRP}", f"p:{CHRM}"}
    assert all("price" in e for e in view["errors"].values())


async def test_search_finds_catalog_courses(db_session, bought_ready):
    bitrix = _lead(903)
    found = await bitrix.search_catalog_courses("chr")
    assert [c["name"] for c in found] == ["CHRM Course", "CHRP Course"]


async def test_the_link_waits_for_a_course_and_its_amount(db_session, bought_ready):
    bitrix = _lead(904)
    workflow = _workflow(db_session, 904, 0, 0)
    orchestrator = WorkflowOrchestrator(db_session)
    problems = await problems_for(orchestrator, workflow, bitrix._mock_leads[904])
    assert any("No course added" in p for p in problems)
    await _buy(db_session, 904, (CHRP, ""))
    problems = await problems_for(orchestrator, workflow, bitrix._mock_leads[904])
    assert any("Type the amount" in p for p in problems)


async def test_the_link_needs_the_split_when_the_enquiry_was_not_bought(db_session, bought_ready):
    bitrix = _lead(905)
    CrossSellSplit(db_session).set_on(False, None)
    await _buy(db_session, 905, (CHRM, 2000))
    workflow = _workflow(db_session, 905, 2000, 0)
    problems = await problems_for(WorkflowOrchestrator(db_session), workflow, bitrix._mock_leads[905])
    assert any("cross-sell" in p for p in problems)


async def test_instalments_and_total_follow_the_bought_amounts(db_session, bought_ready):
    bitrix = _lead(906)
    bitrix._mock_leads[906]["OPPORTUNITY"] = "9999"  # the enquiry's amount
    await _buy(db_session, 906, (CHRP, 3000), (CHRM, 2000))
    workflow = _workflow(db_session, 906, 0, 0)
    await WorkflowOrchestrator(db_session).sync_workflow_from_lead(workflow)
    assert workflow.total_amount == Decimal("5000.00")


async def test_the_popup_opens_when_no_course_is_added(db_session, bought_ready):
    bitrix = _lead(907)
    queue = admission_push.subscribe(7)
    bitrix._mock_leads[907]["MOVED_BY_ID"] = "7"
    result = await AdmissionService(db_session).prompt_at_payment_link(907, bitrix._mock_leads[907])
    assert result["status"] == "prompted" and queue.qsize() == 1


# ── after payment ───────────────────────────────────────────────────────────
async def test_enquired_course_bought_with_two_more_makes_three_cards(db_session, bought_ready):
    bitrix = _lead(910)
    await _buy(db_session, 910, (CHRM, 2000), (CHRP, 3000), (AI, 1000))
    await _pay(db_session, _workflow(db_session, 910, 6000, 0), 3000)

    children = _children(db_session, 910)
    assert [c.course_name for c in children] == ["CHRM Course", "AI Courses"]
    assert all(c.triggered for c in children)
    parent = bitrix._mock_leads[910]
    # The enquiry stays on the lead; its money is its own course's share.
    assert _products(bitrix, "L", 910) == ["CHRP Course"]
    assert parent[TOTAL] == "3000.00|AED" and parent[PAID] == "1500.00"
    assert parent["OPPORTUNITY"] == "3000.00" and parent["STATUS_ID"] != "JUNK"
    assert parent[SOURCE_CS] == YES and 910 in bitrix._mock_invoice_sent_triggers

    chrm = bitrix._mock_leads[children[0].child_lead_id]
    assert chrm[SOURCE_CS] == NO and chrm["SOURCE_ID"] == "46"
    assert chrm[TOTAL] == "2000.00|AED" and chrm[PAID] == "1000.00"
    assert _products(bitrix, "L", chrm["ID"]) == ["CHRM Course"]
    assert [e.price for e in bought_courses.entries(db_session, chrm["ID"])] == [Decimal("2000.00")]


async def test_enquired_course_not_bought_closes_the_lead_as_lost(db_session, bought_ready):
    bitrix = _lead(911)
    await _buy(db_session, 911, (CHRM, 2000), (AI, 1000), (POWERBI, 1500))
    workflow = _workflow(db_session, 911, 4500, 0)
    await _pay(db_session, workflow, 4500)

    children = _children(db_session, 911)
    assert [c.course_name for c in children] == ["CHRM Course", "AI Courses", "Power BI"]
    parent = bitrix._mock_leads[911]
    assert parent["STATUS_ID"] == "JUNK" and 911 not in bitrix._mock_invoice_sent_triggers
    assert _products(bitrix, "L", 911) == ["CHRP Course"]
    assert parent[TOTAL] == "4500.00|AED"  # its amounts are not split down
    assert any("not bought" in c["COMMENT"] for c in bitrix._mock_comments[("LEAD", 911)])
    leads = [bitrix._mock_leads[c.child_lead_id] for c in children]
    assert [l[SOURCE_CS] for l in leads] == [YES, NO, NO]
    assert [l[PAID] for l in leads] == ["2000.00", "1000.00", "1500.00"]
    assert all(l["ID"] in bitrix._mock_invoice_sent_triggers for l in leads)


async def test_one_other_course_makes_one_new_card(db_session, bought_ready):
    bitrix = _lead(912)
    await _buy(db_session, 912, (CHRM, 2000))
    await _pay(db_session, _workflow(db_session, 912, 2000, 0), 2000)
    assert [c.course_name for c in _children(db_session, 912)] == ["CHRM Course"]
    assert bitrix._mock_leads[912]["STATUS_ID"] == "JUNK"


async def test_enquired_course_bought_alone_stays_one_card(db_session, bought_ready):
    bitrix = _lead(913)
    await _buy(db_session, 913, (CHRP, 3100))
    await _pay(db_session, _workflow(db_session, 913, 3100, 0), 3100)
    assert _children(db_session, 913) == []
    lead = bitrix._mock_leads[913]
    assert lead["OPPORTUNITY"] == "3100.00" and lead[SOURCE_CS] == YES
    assert 913 in bitrix._mock_invoice_sent_triggers

    # Bitrix fills the Sales card with the enquiry; the app shows what was bought.
    bitrix._mock_deals[990] = {"ID": 990, "CATEGORY_ID": "16", "LEAD_ID": 913, "OPPORTUNITY": "0"}
    bitrix._mock_deals[991] = {"ID": 991, "CATEGORY_ID": "44", ORIG: 990}
    await sales_card_arrived(db_session, 990)
    for deal in (990, 991):
        assert [r["price"] for r in bitrix._mock_product_rows[("D", deal)]] == [3100.0]
        assert bitrix._mock_deals[deal]["OPPORTUNITY"] == "3100.00"


async def test_money_cards_hang_off_the_first_new_lead(db_session, bought_ready):
    bitrix = _lead(914)
    await _buy(db_session, 914, (CHRM, 2000), (POWERBI, 1500))
    workflow = _workflow(db_session, 914, 3500, 0)
    await _pay(db_session, workflow, 3500)
    first, second = [c.child_lead_id for c in _children(db_session, 914)]
    bitrix._mock_deals.update({
        970: {"ID": 970, "CATEGORY_ID": "16", "LEAD_ID": first, "TITLE": "Sam Student"},
        971: {"ID": 971, "CATEGORY_ID": "16", "LEAD_ID": second, "TITLE": "Sam Student"},
        972: {"ID": 972, "CATEGORY_ID": "44", ORIG: 970},
    })
    assert 914 in OrderCards(db_session).unfinished_parents()
    db_session.refresh(workflow)
    await OrderCards(db_session).complete(workflow, final=True)

    assert _products(bitrix, "D", 972) == ["CHRM Course", "Power BI"]
    assert bitrix._mock_deals[972]["OPPORTUNITY"] == "3500.00"
    assert _products(bitrix, "D", 970) == ["CHRM Course"] and _products(bitrix, "D", 971) == ["Power BI"]
    note = bitrix._mock_comments[("DEAL", 972)][0]["COMMENT"]
    assert "Order of 2 courses" in note and "not bought" in note
    kinds = sorted(c.kind for c in db_session.scalars(
        select(WorkflowCard).where(WorkflowCard.lead_id == 914)).all())
    assert kinds == ["finance", "sales", "sales_main"]
    assert 914 not in OrderCards(db_session).unfinished_parents()


async def test_after_payment_only_the_details_can_change(db_session, bought_ready):
    bitrix = _lead(915)
    await _buy(db_session, 915, (CHRP, 3000), (CHRM, 2000))
    await _pay(db_session, _workflow(db_session, 915, 5000, 0), 5000)
    child = _children(db_session, 915)[0].child_lead_id
    bitrix._mock_deals[960] = {"ID": 960, "CATEGORY_ID": "16", "LEAD_ID": child}
    view = await AdmissionService(db_session).save(
        915,
        [{"key": f"p:{CHRM}", "product_id": CHRM, "price": "1", "tax_rate": 0,
          "values": {"course_duration": "40 Hours"}}],
        user_id=7, user_name="Agent",
    )
    assert view["locked"]
    assert [c["price"] for c in view["courses"]] == ["3000.00", "2000.00"]  # untouched
    # The late detail reaches that course's own lead and Sales card.
    assert bitrix._mock_leads[child]["UF_CRM_1771238558828"] == "40 Hours"
    assert "40 Hours" in bitrix._mock_deals[960].values()


async def test_switched_off_the_products_are_still_the_order(db_session, bought_ready):
    _lead(916)
    bought_ready.admissions_bought_courses = False
    view = await AdmissionService(db_session).form_view(916)
    assert not view["bought_mode"]
    assert [c["name"] for c in view["courses"]] == ["CHRP Course"]


async def test_the_real_client_reads_the_catalog_answers(monkeypatch):
    """Bitrix answers a list as a list; the other tests never go through that."""
    import httpx

    from app.integrations import bitrix as module

    answers = {
        "crm.product.list": [{"ID": "378", "NAME": "CHRP Course", "PRICE": "3500.00000000"},
                             {"ID": "12686", "NAME": "AI Courses ", "PRICE": None}],
        "catalog.product.get": {"product": {"id": 12686, "name": "AI Courses ", "type": 3}},
        "catalog.product.list": {"products": [{"id": 12688}]},
    }

    class Client:
        async def post(self, url, **_):
            return httpx.Response(200, json={"result": answers[url.rsplit("/", 1)[-1]]})

    monkeypatch.setattr(module, "shared_client", lambda: Client())
    settings = get_settings()
    settings.bitrix24_webhook_url = "https://bitrix.test/rest/1/x/"
    client = module.RealBitrixClient(settings)
    assert await client.search_catalog_courses("c") == [
        {"product_id": 378, "name": "CHRP Course", "price": "3500.00"},
        {"product_id": 12686, "name": "AI Courses", "price": ""},
    ]
    assert await client.get_catalog_course(12686) == {
        "product_id": 12688, "name": "AI Courses", "family_id": 12686}


async def test_new_leads_keep_their_amount_and_the_lost_lead_closes_even_if_a_trigger_fails(
    db_session, bought_ready, monkeypatch
):
    bitrix = _lead(915)
    await _buy(db_session, 915, (CHRM, 2000), (AI, 1000))

    async def no_trigger(lead_id):
        return False

    monkeypatch.setattr(bitrix, "trigger_invoice_sent", no_trigger)
    with pytest.raises(RuntimeError):
        await CrossSellSplit(db_session).split(_workflow(db_session, 915, 3000, 3000), fire_trigger=True)

    assert bitrix._mock_leads[915]["STATUS_ID"] == "JUNK"
    children = [bitrix._mock_leads[c.child_lead_id] for c in _children(db_session, 915)]
    assert [c["IS_MANUAL_OPPORTUNITY"] for c in children] == ["Y", "Y"]
    assert [c["STATUS_ID"] != "JUNK" for c in children] == [True, True]


# ── labs and study materials offered with a course ──────
LAB, MATERIAL, OTHER_LAB, UNLINKED = 7001, 7002, 7003, 7004


def _seed_addons(bitrix):
    bitrix.seed_catalog_product(LAB, name="CHRP Lab", price=Decimal("500"),
                                product_type_enum="496", associated_course_ids=[CHRP])
    bitrix.seed_catalog_product(MATERIAL, name="CHRP Study Pack", price=Decimal("250"),
                                product_type_enum="498")
    bitrix.seed_catalog_product(OTHER_LAB, name="CHRM Lab", price=Decimal("400"),
                                product_type_enum="496", associated_course_ids=[CHRM])
    bitrix.seed_catalog_product(UNLINKED, name="Loose Lab", price=Decimal("100"),
                                product_type_enum="496")
    # The course may also list its own material.
    bitrix._mock_product_catalog[CHRP]["PROPERTY_414"] = [MATERIAL]


async def test_a_course_offers_its_linked_labs_and_materials_with_prices(db_session, bought_ready):
    bitrix = _lead(920)
    _seed_addons(bitrix)
    found = await bitrix.list_course_addons(CHRP)
    assert [(a["name"], a["kind"], a["price"]) for a in found] == [
        ("CHRP Lab", "lab", "500.00"), ("CHRP Study Pack", "study_material", "250.00")]
    assert await bitrix.list_course_addons(CHRM) == [
        {"product_id": OTHER_LAB, "name": "CHRM Lab", "kind": "lab", "price": "400.00"}]
    assert await bitrix.list_course_addons(POWERBI) == []  # nothing linked: nothing offered


async def test_an_offered_lab_is_saved_as_an_add_on_at_its_price(db_session, bought_ready):
    bitrix = _lead(921)
    _seed_addons(bitrix)
    view = await _buy(db_session, 921, (CHRP, 3500), (LAB, 500))
    lab = next(c for c in view["courses"] if c["product_id"] == LAB)
    assert lab["addon"] is True and lab["price"] == "500.00" and lab["missing"] == []
    assert view["errors"] == {}


async def test_the_addons_route_lists_them_and_never_breaks_the_form(client, db_session, bought_ready, monkeypatch):
    from app.routers import b24_app

    bitrix = _lead(922)
    _seed_addons(bitrix)
    from app.main import app

    app.dependency_overrides[b24_app.b24_user] = lambda: {"id": 7, "name": "Agent"}
    try:
        ok = client.get(f"/b24/api/lead/922/products/{CHRP}/addons")
        assert ok.status_code == 200
        assert [a["name"] for a in ok.json()["addons"]] == ["CHRP Lab", "CHRP Study Pack"]

        async def boom(course_id):
            raise RuntimeError("Bitrix down")

        monkeypatch.setattr(bitrix, "list_course_addons", boom)
        assert client.get(f"/b24/api/lead/922/products/{CHRP}/addons").json() == {"addons": []}
    finally:
        app.dependency_overrides.pop(b24_app.b24_user, None)


async def test_the_real_client_finds_addons_from_either_side(monkeypatch):
    import httpx

    from app.integrations import bitrix as module

    module._ADDON_LIST_CACHE = None
    asked = []

    def answer(method, params):
        asked.append((method, params))
        if method == "catalog.product.list":
            return {"products": [
                {"id": 7001, "name": "CHRP Lab", "property400": {"value": "496"},
                 "property414": [{"value": "378"}]},
                {"id": 7002, "name": "CHRP Study Pack", "property400": {"value": "498"}, "property414": []},
                {"id": 7003, "name": "CHRM Lab", "property400": {"value": "496"},
                 "property414": [{"value": "400"}]},
            ]}
        if method == "catalog.product.get":
            return {"product": {"id": 378, "name": "CHRP Course",
                                "property414": [{"value": "7002"}]}}
        if method == "crm.product.list":
            return [{"ID": "7001", "PRICE": "500.00000000"}, {"ID": "7002", "PRICE": None}]
        raise AssertionError(method)

    class Client:
        async def post(self, url, json=None, **_):
            return httpx.Response(200, json={"result": answer(url.rsplit("/", 1)[-1], json)})

    monkeypatch.setattr(module, "shared_client", lambda: Client())
    settings = get_settings()
    settings.bitrix24_webhook_url = "https://bitrix.test/rest/1/x/"
    client = module.RealBitrixClient(settings)
    found = await client.list_course_addons(378)
    assert found == [
        {"product_id": 7001, "name": "CHRP Lab", "kind": "lab", "price": "500.00"},
        {"product_id": 7002, "name": "CHRP Study Pack", "kind": "study_material", "price": ""},
    ]
    listing = next(p for m, p in asked if m == "catalog.product.list")
    assert listing["filter"]["iblockId"] == 24 and listing["filter"]["property400"] == [496, 498]
    await client.list_course_addons(400)  # a second course reuses the one catalog scan
    assert sum(1 for m, _ in asked if m == "catalog.product.list") == 1
    module._ADDON_LIST_CACHE = None


# ── a course sold in packages ───────────────────────────
STD, PREMIUM, SELF = 8101, 8102, 8103


def _seed_packages(bitrix):
    bitrix.seed_catalog_product(UNITY := 8100, name="Unity 3D", price=Decimal("0"))
    for pid, pkg, price in ((STD, "Standard", "400"), (PREMIUM, "Premium", "5500"), (SELF, "Self-Paced", "4500")):
        bitrix.seed_catalog_product(pid, name="Unity 3D", price=Decimal(price), parent_id=UNITY, package=pkg)
    return UNITY


async def test_a_course_lists_its_packages_and_the_chosen_one_is_sold(db_session, bought_ready):
    bitrix = _lead(930)
    unity = _seed_packages(bitrix)
    packages = await bitrix.list_course_packages(unity)
    assert [(p["package"], p["price"]) for p in packages] == [
        ("Standard", "400.00"), ("Premium", "5500.00"), ("Self-Paced", "4500.00")]

    view = await _buy(db_session, 930, (PREMIUM, 5500))
    course = view["courses"][0]
    assert (course["product_id"], course["family_id"], course["name"]) == (
        PREMIUM, unity, "Unity 3D - Premium")
    assert view["errors"] == {}


async def test_the_packages_route_never_breaks_the_form(client, db_session, bought_ready, monkeypatch):
    from app.main import app
    from app.routers import b24_app

    bitrix = _lead(931)
    unity = _seed_packages(bitrix)
    app.dependency_overrides[b24_app.b24_user] = lambda: {"id": 7, "name": "Agent"}
    try:
        res = client.get(f"/b24/api/lead/931/products/{unity}/packages")
        assert [p["package"] for p in res.json()["packages"]] == ["Standard", "Premium", "Self-Paced"]

        async def boom(course_id):
            raise RuntimeError("Bitrix down")

        monkeypatch.setattr(bitrix, "list_course_packages", boom)
        assert client.get(f"/b24/api/lead/931/products/{unity}/packages").json() == {"packages": []}
    finally:
        app.dependency_overrides.pop(b24_app.b24_user, None)


async def test_the_real_client_reads_packages_with_their_base_price(monkeypatch):
    import httpx

    from app.integrations import bitrix as module

    answers = {
        "catalog.product.list": {"products": [
            {"id": 12900, "name": "Unity 3D", "property432": {"value": "534", "valueEnum": "Standard"}},
            {"id": 12902, "name": "Unity 3D", "property432": {"value": "532", "valueEnum": "Premium"}},
        ]},
        "catalog.priceType.list": {"priceTypes": [{"id": 2, "base": "Y"}, {"id": 5, "base": "N"}]},
        "catalog.price.list": {"prices": [
            {"productId": 12900, "price": 400, "catalogGroupId": 2},
            {"productId": 12902, "price": 5500, "catalogGroupId": 2},
        ]},
        "catalog.product.get": {"product": {"id": 12902, "name": "Unity 3D", "parentId": {"value": "12898"},
                                            "property432": {"value": "532", "valueEnum": "Premium"}}},
    }
    seen = {}

    class Client:
        async def post(self, url, json=None, **_):
            method = url.rsplit("/", 1)[-1]
            seen[method] = json
            return httpx.Response(200, json={"result": answers[method]})

    monkeypatch.setattr(module, "shared_client", lambda: Client())
    settings = get_settings()
    settings.bitrix24_webhook_url = "https://bitrix.test/rest/1/x/"
    client = module.RealBitrixClient(settings)
    assert await client.list_course_packages(12898) == [
        {"product_id": 12900, "package": "Standard", "price": "400.00"},
        {"product_id": 12902, "package": "Premium", "price": "5500.00"},
    ]
    assert seen["catalog.price.list"]["filter"]["catalogGroupId"] == 2  # the selling price, not a minimum
    assert (await client.get_catalog_course(12902))["name"] == "Unity 3D - Premium"
