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
        "UF_CRM_1771503330575": "Sam Student", "COMPANY_TITLE": "Sam Training",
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
    assert cma["TITLE"] == "Sam Student"  # the parent's name, as it is
    assert cma["SOURCE_ID"] == "46"  # Source: Cross Sell
    assert cma["STATUS_ID"] == "PAYMENT_RECEIVED" and cma["ASSIGNED_BY_ID"] == "77"
    assert str(cma["CONTACT_ID"]) == str(bitrix._mock_leads[701]["CONTACT_ID"])
    assert cma["UF_CRM_1771503330575"] == "Sam Student"
    assert cma["PHONE"] == [{"VALUE": "+971500000000", "VALUE_TYPE": "WORK"}]  # no copied IDs
    assert cma["OPPORTUNITY"] == "3500.00" and cma[KEY] == "LP-701-xs-1"
    assert cma[TOTAL] == "3500.00|AED" and cma[PAID] == "1750.00"  # its share of the payment
    assert cma["UF_CRM_1771238558828"] == "40 Hours"                  # its admission details
    assert [r["productName"] for r in bitrix._mock_product_rows[("L", cma["ID"])]] == ["CMA"]

    # The parent keeps its first course and, like the copies, that course's share.
    assert [r["productName"] for r in bitrix._mock_product_rows[("L", 701)]] == ["ACCA"]
    assert bitrix._mock_leads[701][PAID] == "3000.00" and bitrix._mock_leads[701][TOTAL] == "6000.00|AED"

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


def _contact_only_lead(lead_id, *, contact_phone=True):
    """The way real leads look: phone, email and name live on the contact card only."""
    bitrix = _lead(lead_id)
    lead = bitrix._mock_leads[lead_id]
    for code in ("PHONE", "EMAIL", "NAME", "LAST_NAME", "COMPANY_TITLE"):
        lead.pop(code, None)
    lead["CONTACT_ID"] = "385"
    bitrix._mock_contacts[385] = {
        "ID": "385", "NAME": "Sabith", "LAST_NAME": None,
        "PHONE": [{"ID": "1", "VALUE": "+97124214", "VALUE_TYPE": "WORK"}] if contact_phone else [],
        "EMAIL": [{"ID": "2", "VALUE": "sabith@example.com", "VALUE_TYPE": "WORK"}],
    }
    return bitrix


async def test_new_leads_take_phone_email_and_name_from_the_contact_card(db_session, split_ready):
    bitrix = _contact_only_lead(710)
    result = await CrossSellSplit(db_session).split(_workflow(db_session, 710), fire_trigger=False)
    assert result["status"] == "split"
    child = bitrix._mock_leads[result["leads"][0]["lead_id"]]
    assert child["PHONE"][0]["VALUE"] == "+97124214"
    assert child["EMAIL"][0]["VALUE"] == "sabith@example.com"
    assert child["NAME"] == "Sabith"


async def test_phone_falls_back_to_what_the_customer_gave_the_app(db_session, split_ready):
    bitrix = _contact_only_lead(711, contact_phone=False)
    workflow = _workflow(db_session, 711)
    workflow.customer_phone = "+971555000111"
    db_session.commit()
    result = await CrossSellSplit(db_session).split(workflow, fire_trigger=False)
    child = bitrix._mock_leads[result["leads"][0]["lead_id"]]
    assert child["PHONE"][0]["VALUE"] == "+971555000111"


async def test_missing_details_are_reported_before_payment_once(db_session, split_ready):
    bitrix = _contact_only_lead(712, contact_phone=False)
    bitrix._mock_contacts[385]["EMAIL"] = []
    workflow = _workflow(db_session, 712)
    workflow.customer_email = None
    db_session.commit()
    assert await CrossSellSplit(db_session).preflight(workflow) == ["phone number", "email"]

    orchestrator = WorkflowOrchestrator(db_session)
    found = await orchestrator.warn_before_payment_if_split_would_fail(workflow)
    assert found == [
        "The contact card and the lead have no phone number and no email.",
        "The lead has no Company Name. Bitrix will not make the other courses' leads without one.",
    ]
    await orchestrator.warn_before_payment_if_split_would_fail(workflow)
    notes = [c["COMMENT"] for c in bitrix._mock_comments[("LEAD", 712)] if "split into" in c["COMMENT"]]
    assert len(notes) == 1 and "phone number and no email" in notes[0]


async def test_nothing_to_report_when_the_contact_has_everything(db_session, split_ready):
    _contact_only_lead(713)
    assert await CrossSellSplit(db_session).preflight(_workflow(db_session, 713)) == []


async def test_a_refused_lead_is_explained_on_the_parent(db_session, split_ready, monkeypatch):
    bitrix = _contact_only_lead(714)

    async def refuse(fields):
        raise RuntimeError('crm.lead.add failed: {"error_description":"The field Phone is required"}')

    monkeypatch.setattr(bitrix, "add_lead", refuse)
    with pytest.raises(RuntimeError):
        await CrossSellSplit(db_session).split(_workflow(db_session, 714), fire_trigger=False)
    notes = [c["COMMENT"] for c in bitrix._mock_comments[("LEAD", 714)]]
    assert any("could not be made" in n and "Phone is required" in n for n in notes)


def test_a_cross_sell_copy_never_gets_a_payment_link(client, db_session, split_ready):
    bitrix = _lead(720)
    bitrix._mock_leads[720]["STATUS_ID"] = get_settings().bitrix_lead_payment_stage_id
    bitrix._mock_leads[720][KEY] = "LP-1-xs-1"
    response = client.post(
        "/webhooks/bitrix24",
        data={"document_id[0]": "crm", "document_id[1]": "CCrmDocumentLead",
              "document_id[2]": "LEAD_720", "code": "bitrix24.webhook"},
    ).json()
    assert response["reason"] == "cross_sell_lead"
    from app.models.payment_session import PaymentSession
    assert db_session.scalars(select(PaymentSession)).all() == []


def _lead_webhook(client, lead_id):
    return client.post(
        "/webhooks/bitrix24",
        data={"document_id[0]": "crm", "document_id[1]": "CCrmDocumentLead",
              "document_id[2]": f"LEAD_{lead_id}", "code": "bitrix24.webhook"},
    ).json()


def test_a_skipped_link_is_explained_on_the_lead_once(client, db_session, split_ready):
    bitrix = _lead(721)
    bitrix._mock_leads[721]["STATUS_ID"] = get_settings().bitrix_lead_payment_stage_id
    bitrix._mock_leads[721][KEY] = "LP-1-xs-1"
    _lead_webhook(client, 721)
    _lead_webhook(client, 721)  # Bitrix fires again on every edit
    notes = [c["COMMENT"] for c in bitrix._mock_comments[("LEAD", 721)] if "No payment link" in c["COMMENT"]]
    assert len(notes) == 1 and "LP-1-xs-1" in notes[0]


def test_a_hand_made_copy_of_a_cross_sell_lead_is_not_taken_for_paid(client, db_session, split_ready):
    bitrix = _lead(722)
    original = bitrix._mock_leads[722]
    original["STATUS_ID"] = get_settings().bitrix_lead_payment_stage_id
    original[KEY] = "LP-700-xs-1"
    workflow = _workflow(db_session, 700)
    db_session.add(LeadSplit(
        workflow_id=workflow.id, parent_lead_id=700, split_key="LP-700-xs-1",
        course_key="p:1500", course_name="CMA", rows=[], amount=Decimal("1"), child_lead_id=722,
    ))
    db_session.commit()
    _lead(723)
    bitrix._mock_leads[723]["STATUS_ID"] = get_settings().bitrix_lead_payment_stage_id
    bitrix._mock_leads[723][KEY] = "LP-700-xs-1"  # carried over by the copy

    assert _lead_webhook(client, 723).get("reason") != "cross_sell_lead"
    assert bitrix._mock_leads[723][KEY] == ""
    assert _lead_webhook(client, 722)["reason"] == "cross_sell_lead"  # the real one stays paid
    assert original[KEY] == "LP-700-xs-1"
    assert not [c for c in bitrix._mock_comments[("LEAD", 722)] if "No payment link" in c["COMMENT"]]


async def test_a_retry_after_a_failed_first_attempt_still_trims_the_parent_and_shares_correctly(
    db_session, split_ready, monkeypatch
):
    bitrix = _lead(740)
    pay_mode = get_settings().bitrix_field_payment_1_mode
    bitrix._mock_leads[740][pay_mode] = "5774"
    bitrix._mock_lead_field_meta = {TOTAL: {"type": "money"}, pay_mode: {"type": "enumeration"}}
    workflow = _workflow(db_session, 740)

    real_add = bitrix.add_lead
    calls = {"n": 0}

    async def fail_first(fields):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("Bitrix said no")
        return await real_add(fields)

    monkeypatch.setattr(bitrix, "add_lead", fail_first)
    with pytest.raises(RuntimeError):
        await CrossSellSplit(db_session).split(workflow, fire_trigger=False)
    assert db_session.scalars(select(LeadSplit)).all()  # the plan was saved by the failed run

    result = await CrossSellSplit(db_session).split(workflow, fire_trigger=False)
    assert result["status"] == "split"
    children = {l["course"]: bitrix._mock_leads[l["lead_id"]] for l in result["leads"]}
    # The share is out of the WHOLE order (10000): CMA 3500, Excel 500.
    assert children["CMA"][TOTAL] == "3500.00|AED"
    assert children["Excel"][TOTAL] == "500.00|AED"
    # Choices are copied as they are, never multiplied.
    assert children["CMA"][pay_mode] == "5774"
    # The parent keeps only its first course, even though the first attempt failed.
    kept = [r["productName"] for r in bitrix._mock_product_rows[("L", 740)]]
    assert kept == ["ACCA"]


def _typed_rows(lead_id, rows):
    """Rows as the catalog enrichment leaves them: Product Type and Associated course."""
    from app.integrations.bitrix import CATALOG_ASSOCIATED_IDS_KEY, CATALOG_PRODUCT_KIND_KEY

    bitrix = _lead(lead_id)
    bitrix._mock_product_rows[("L", lead_id)] = [
        {"productId": pid, "productName": name, "price": price, "quantity": 1,
         CATALOG_PRODUCT_KIND_KEY: kind, CATALOG_ASSOCIATED_IDS_KEY: assoc}
        for pid, name, price, kind, assoc in rows
    ]
    return bitrix


async def test_a_lab_associated_with_its_course_stays_on_that_courses_lead(db_session, split_ready):
    bitrix = _typed_rows(750, [
        (10, "Test", 6000, "course", []),
        (11, "Test lab", 500, "lab", [10]),        # Associated course = Test
        (20, "CMA", 3500, "course", []),
    ])
    result = await CrossSellSplit(db_session).split(_workflow(db_session, 750), fire_trigger=False)
    assert result["status"] == "split"
    assert [l["course"] for l in result["leads"]] == ["CMA"]           # one new lead, not two
    kept = [r["productName"] for r in bitrix._mock_product_rows[("L", 750)]]
    assert kept == ["Test", "Test lab"]                                 # the lab did not leave


async def test_a_course_and_its_lab_alone_are_not_split(db_session, split_ready):
    _typed_rows(751, [(10, "Test", 6000, "course", []), (11, "Test lab", 500, "lab", [10])])
    result = await CrossSellSplit(db_session).split(_workflow(db_session, 751), fire_trigger=False)
    assert result["status"] == "single_course"


async def test_a_lab_linked_to_two_courses_is_charged_on_one_lead_only(db_session, split_ready):
    bitrix = _typed_rows(752, [
        (10, "Test", 6000, "course", []),
        (20, "CMA", 3500, "course", []),
        (11, "Shared lab", 500, "lab", [10, 20]),   # linked to both courses
    ])
    result = await CrossSellSplit(db_session).split(_workflow(db_session, 752), fire_trigger=False)
    child = bitrix._mock_leads[result["leads"][0]["lead_id"]]
    kept = [r["productName"] for r in bitrix._mock_product_rows[("L", 752)]]
    child_rows = [r["productName"] for r in bitrix._mock_product_rows[("L", result["leads"][0]["lead_id"])]]
    assert kept == ["Test", "Shared lab"] and child_rows == ["CMA"]
    assert child["OPPORTUNITY"] == "3500.00"


async def test_a_lab_linked_to_no_course_and_a_free_course_are_flagged_before_payment(
    db_session, split_ready
):
    bitrix = _typed_rows(760, [
        (10, "Test", 6000, "course", []),
        (11, "Loose lab", 500, "lab", [99]),       # linked to a course that is not on the lead
        (20, "Free workshop", 0, "course", []),
    ])
    bitrix._mock_leads[760]["PHONE"] = [{"ID": "1", "VALUE": "+971500000000", "VALUE_TYPE": "WORK"}]
    workflow = _workflow(db_session, 760)

    orchestrator = WorkflowOrchestrator(db_session)
    found = await orchestrator.warn_before_payment_if_split_would_fail(workflow)

    assert any("Loose lab" in p and "not linked to any course" in p for p in found)
    assert any("Free workshop" in p and "no price" in p for p in found)
    notes = [c["COMMENT"] for c in bitrix._mock_comments[("LEAD", 760)] if "would not come out right" in c["COMMENT"]]
    assert len(notes) == 1 and "Correct this before the customer pays." in notes[0]


async def test_a_clean_multi_course_lead_gets_no_warning(db_session, split_ready):
    bitrix = _typed_rows(761, [
        (10, "Test", 6000, "course", []),
        (11, "Test lab", 500, "lab", [10]),
        (20, "CMA", 3500, "course", []),
    ])
    bitrix._mock_leads[761]["PHONE"] = [{"ID": "1", "VALUE": "+971500000000", "VALUE_TYPE": "WORK"}]
    bitrix._mock_leads[761]["EMAIL"] = [{"ID": "2", "VALUE": "a@b.co", "VALUE_TYPE": "WORK"}]
    bitrix._mock_leads[761]["NAME"] = "Sam"
    workflow = _workflow(db_session, 761)
    assert await WorkflowOrchestrator(db_session).warn_before_payment_if_split_would_fail(workflow) == []
    assert not [c for c in bitrix._mock_comments.get(("LEAD", 761), []) if "split into" in c["COMMENT"]]


async def test_the_popup_opens_for_whoever_moved_the_lead_to_generate_payment_link(
    db_session, split_ready, monkeypatch
):
    from app.services import admission_push

    sent = []
    monkeypatch.setattr(admission_push, "publish", lambda user, message: sent.append((user, message)) or True)
    bitrix = _lead(762)
    bitrix._mock_leads[762]["MOVED_BY_ID"] = "55"

    result = await AdmissionService(db_session).prompt_at_payment_link(762, bitrix._mock_leads[762])

    assert result["status"] == "prompted"
    assert sent and sent[0][0] == 55 and sent[0][1]["reason"] == "payment_link"
    assert sent[0][1]["courses"]          # the courses that still need details


def test_moving_a_lead_to_generate_payment_link_opens_the_popup(client, db_session, split_ready, monkeypatch):
    from app.services import admission_push

    sent = []
    monkeypatch.setattr(admission_push, "publish", lambda user, message: sent.append((user, message)) or True)
    bitrix = _lead(770)
    bitrix._mock_leads[770].update({
        "STATUS_ID": get_settings().bitrix_lead_payment_stage_id, "MOVED_BY_ID": "55",
    })
    response = client.post(
        "/webhooks/bitrix24",
        data={"document_id[0]": "crm", "document_id[1]": "CCrmDocumentLead",
              "document_id[2]": "LEAD_770", "code": "bitrix24.webhook"},
    )
    assert response.status_code == 200
    assert [(u, m["reason"]) for u, m in sent] == [(55, "payment_link")]


async def test_the_company_typed_in_the_custom_field_fills_bitrix_company_name(db_session, split_ready):
    """Lead 606826: 'Company Name' was filled, but Bitrix checks the standard company name."""
    bitrix = _contact_only_lead(713)
    bitrix._mock_leads[713]["UF_CRM_1716456635959"] = "Acme Training"
    result = await CrossSellSplit(db_session).split(_workflow(db_session, 713), fire_trigger=False)
    assert result["status"] == "split"
    child = bitrix._mock_leads[result["leads"][0]["lead_id"]]
    assert child["COMPANY_TITLE"] == "Acme Training"


async def test_a_company_refusal_tells_the_agent_which_field_to_fill(db_session, split_ready):
    bitrix = _lead(714)
    posted = []

    async def note(**kw):
        posted.append(kw["comment"])

    bitrix.add_timeline_comment = note
    await CrossSellSplit(db_session)._explain_refusal(
        714, "Accounting", [], RuntimeError('{"error_description": "The field \\"Company name\\" is required"}')
    )
    assert "Company Name field" in posted[0]


async def test_a_new_lead_takes_the_hawkeye_value_of_its_own_course(db_session, split_ready):
    bitrix = _lead(760)
    bitrix._mock_leads[760]["UF_CRM_HAWKEYE"] = "Hawkeye"   # the parent's course (ACCA)
    bitrix.seed_catalog_product(1420, name="ACCA", price=6000, hawkeye_enum=504)
    bitrix.seed_catalog_product(1500, name="CMA", price=3500, hawkeye_enum=504)
    bitrix.seed_catalog_product(1600, name="Excel", price=500, hawkeye_enum=506)

    result = await CrossSellSplit(db_session).split(_workflow(db_session, 760), fire_trigger=False)

    children = {l["course"]: bitrix._mock_leads[l["lead_id"]] for l in result["leads"]}
    assert children["CMA"]["UF_CRM_HAWKEYE"] == "Hawkeye"
    assert children["Excel"]["UF_CRM_HAWKEYE"] == "Non Hawkeye"   # not the parent's value


async def test_a_course_the_catalog_does_not_describe_keeps_the_copied_value(db_session, split_ready):
    bitrix = _lead(761)
    bitrix._mock_leads[761]["UF_CRM_HAWKEYE"] = "Hawkeye"
    bitrix.seed_catalog_product(1500, name="CMA", price=3500)       # no Hawkeye set
    bitrix.seed_catalog_product(1600, name="Excel", price=500, hawkeye_enum=506)

    result = await CrossSellSplit(db_session).split(_workflow(db_session, 761), fire_trigger=False)

    children = {l["course"]: bitrix._mock_leads[l["lead_id"]] for l in result["leads"]}
    assert children["CMA"]["UF_CRM_HAWKEYE"] == "Hawkeye"
    assert children["Excel"]["UF_CRM_HAWKEYE"] == "Non Hawkeye"


def test_the_catalog_value_is_read_from_any_shape_bitrix_returns():
    from app.integrations.bitrix import hawkeye_label

    settings = get_settings()
    assert hawkeye_label(settings, {"value": "504", "valueId": "7"}) == "Hawkeye"
    assert hawkeye_label(settings, {"valueEnumId": "506", "value": "x"}) == "Non Hawkeye"
    assert hawkeye_label(settings, "506") == "Non Hawkeye"
    assert hawkeye_label(settings, "hawkeye") == "Hawkeye"
    assert hawkeye_label(settings, "999") is None and hawkeye_label(settings, None) is None

