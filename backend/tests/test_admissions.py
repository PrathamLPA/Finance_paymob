"""Admission details per course: form rules, prompts, the Deal Won hold and the Ops cards."""

import asyncio
from decimal import Decimal

import pytest
from sqlalchemy.orm import sessionmaker

from app.config import get_settings
from app.integrations.factory import get_bitrix_client
from app.models.customer_workflow import CustomerWorkflow
from app.models.lead_admission import LeadAdmission, LeadAdmissionState
from app.models.payment_transaction import PaymentTransaction
from app.routers import b24_app
from app.services import admission_fields as af
from app.services import admission_push, background_jobs
from app.services.admission_service import AdmissionService
from app.services.workflow_orchestrator import WorkflowOrchestrator

FULL = {
    "training_start_date": "2026-12-15",
    "mode_of_training": "online",
    "batch_type": "Public Batch",
    "course_duration": "24 Hours",
    "class_timing": "10:00 AM - 02:00 PM",
    "enrollment_date": "2026-11-30",
    "schedule_finalized": "Yes",
    "trainer_profile_shared": "No",
    "certificates_promised": "LP & KHDA",
    "training_cost": "1,575",
    "exam_voucher_cost": "0",
    "exam_kit_cost": "250.50",
}


@pytest.fixture
def admissions_on(db_session):
    settings = get_settings()
    settings.admissions_enabled = True
    settings.bitrix_field_admission_status = "UF_CRM_ADMISSION_STATUS"
    settings.b24_app_client_id = "local.test"
    admission_push.reset()
    b24_app.reset_pending()
    background_jobs.reset_jobs()
    background_jobs.session_factory = sessionmaker(bind=db_session.get_bind())
    yield settings
    background_jobs.session_factory = None
    background_jobs.reset_jobs()
    admission_push.reset()
    b24_app.reset_pending()


def _products(lead_id, *rows):
    bitrix = get_bitrix_client()
    bitrix._mock_product_rows[("L", lead_id)] = [
        {"productId": pid, "productName": name, "price": 1000, "quantity": 1} for pid, name in rows
    ]
    return bitrix


async def _wait(key, timeout=10.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        job = background_jobs.get_job(key)
        if job is not None and job.state != background_jobs.STATE_RUNNING:
            return job
        await asyncio.sleep(0.05)
    raise AssertionError("background job did not finish")


# ── form rules ────────────────────────────────────────────────────────────────
def test_values_are_cleaned_and_checked():
    values, errors = af.clean_values(FULL)
    assert errors == {}
    assert values["mode_of_training"] == "Online"
    assert values["training_cost"] == "1575"
    assert values["exam_kit_cost"] == "250.50"
    assert af.missing(values) == []

    values, errors = af.clean_values(
        {"training_start_date": "next week", "mode_of_training": "Weekend", "training_cost": "abc"}
    )
    assert set(errors) == {"training_start_date", "mode_of_training", "training_cost"}
    assert values == {}


def test_bitrix_values_use_each_entitys_own_option_ids():
    values, _ = af.clean_values(FULL)
    lead_ids = {"UF_CRM_1771499914629": {"online": "12906"}}
    deal_ids = {"UF_CRM_6996F9CA2369A": {"online": "77"}}
    lead = af.to_bitrix_fields(values, entity="lead", enum_ids=lead_ids)
    deal = af.to_bitrix_fields(values, entity="deal", enum_ids=deal_ids)
    assert lead["UF_CRM_1771499914629"] == "12906"
    assert deal["UF_CRM_6996F9CA2369A"] == "77"
    # A choice with no known option ID is left out, never guessed.
    assert "UF_CRM_1772455024093" not in lead
    assert lead["UF_CRM_1771401869239"] == "15-Dec-2026"  # start date kept as text
    assert lead["UF_CRM_1793426033300"] == "1575|AED"
    assert deal["UF_CRM_699706DDD23F9"] == "2026-11-30"


def test_several_courses_share_the_leads_single_fields():
    merged = af.merge_for_lead(
        [("ACCA", {"course_duration": "24 Hours", "mode_of_training": "Online"}),
         ("CMA", {"course_duration": "40 Hours", "mode_of_training": "Offline"})]
    )
    assert merged["course_duration"] == "ACCA: 24 Hours | CMA: 40 Hours"
    assert merged["mode_of_training"] == "Online"


# ── tab / popup data ──────────────────────────────────────────────────────────
async def test_each_course_is_saved_on_its_own(db_session, admissions_on):
    bitrix = _products(301, (1420, "ACCA"), (1500, "CMA"), (1420, "ACCA"))
    service = AdmissionService(db_session)

    view = await service.lead_view(301)
    assert [c["name"] for c in view["courses"]] == ["ACCA", "CMA"]  # the same course counts once
    assert view["missing_count"] == 2

    view = await service.save(301, [{"key": "p:1420", "values": FULL}], user_id=7, user_name="Asha")
    acca = next(c for c in view["courses"] if c["key"] == "p:1420")
    assert acca["complete"] is True and acca["updated_by"] == "Asha"
    assert view["missing_count"] == 1
    assert "UF_CRM_ADMISSION_STATUS" not in bitrix._mock_leads.get(301, {})

    view = await service.save(
        301, [{"key": "p:1500", "values": {**FULL, "mode_of_training": "Hybrid"}}], user_id=7, user_name="Asha"
    )
    assert view["all_complete"] is True
    assert bitrix._mock_leads[301]["UF_CRM_ADMISSION_STATUS"] == "Complete - 2 of 2 courses"

    # A field sent blank is cleared again, so the lead is no longer complete.
    view = await service.save(301, [{"key": "p:1500", "values": {"batch_type": ""}}], user_id=7, user_name="Asha")
    assert view["all_complete"] is False
    assert bitrix._mock_leads[301]["UF_CRM_ADMISSION_STATUS"] == ""


async def test_removed_course_keeps_its_details(db_session, admissions_on):
    _products(302, (1420, "ACCA"), (1500, "CMA"))
    service = AdmissionService(db_session)
    await service.save(302, [{"key": "p:1500", "values": FULL}], user_id=7, user_name="Asha")
    _products(302, (1420, "ACCA"))
    await service.products_changed(302, 7)
    view = await service.lead_view(302)
    assert [c["name"] for c in view["courses"]] == ["ACCA"]
    assert [r["name"] for r in view["removed"]] == ["CMA"]
    record = db_session.query(LeadAdmission).filter_by(lead_id=302, product_key="p:1500").one()
    assert record.removed is True and record.values["batch_type"] == "Public Batch"


# ── prompts after a product save ──────────────────────────────────────────────
async def test_the_person_who_saved_gets_the_popup_once(db_session, admissions_on):
    admissions_on.admissions_popup_on_save = True  # the on-save popup is opt-in now
    _products(303, (1420, "ACCA"))
    service = AdmissionService(db_session)
    queue = admission_push.subscribe(7)

    result = await service.products_changed(303, 7)
    assert result["status"] == "prompted" and result["delivery"] == "popup"
    message = queue.get_nowait()
    assert '"lead_id":303' in message and "ACCA" in message

    # The same products saved again: no second popup.
    assert (await service.products_changed(303, 7))["status"] == "unchanged"
    assert queue.empty()

    # A new course is added: only the missing course is asked for.
    await service.save(303, [{"key": "p:1420", "values": FULL}], user_id=7, user_name="Asha")
    _products(303, (1420, "ACCA"), (1500, "CMA"))
    assert (await service.products_changed(303, 7))["status"] == "prompted"
    message = queue.get_nowait()
    assert "CMA" in message and "ACCA" not in message


async def test_integrations_and_people_outside_the_pilot_get_no_popup(db_session, admissions_on):
    service = AdmissionService(db_session)
    _products(304, (1420, "ACCA"))
    assert (await service.products_changed(304, 31))["status"] == "not_prompted"

    service.set_switches(popup_enabled=None, pilot_user_ids=[9], staff_id=None)
    _products(305, (1420, "ACCA"))
    assert (await service.products_changed(305, 7))["status"] == "not_prompted"

    service.set_switches(popup_enabled=False, pilot_user_ids=[], staff_id=None)
    _products(306, (1420, "ACCA"))
    assert (await service.products_changed(306, 7))["status"] == "not_prompted"


async def test_no_open_tab_sends_no_notification_for_new_courses(db_session, admissions_on):
    admissions_on.admissions_popup_on_save = True  # the on-save popup is opt-in now
    bitrix = _products(307, (1420, "ACCA"))
    before = len(bitrix._mock_notifications)
    result = await AdmissionService(db_session).products_changed(307, 7)
    assert result["delivery"] == "no_listener"
    assert len(bitrix._mock_notifications) == before


def test_exam_costs_are_optional():
    values, _ = af.clean_values({k: v for k, v in FULL.items() if "exam" not in k})
    assert af.missing(values) == []
    required = {f["key"]: f["required"] for f in af.definitions()}
    assert required["exam_voucher_cost"] is False and required["exam_kit_cost"] is False


# ── Deal Won hold ─────────────────────────────────────────────────────────────
def _paid(db, lead_id):
    workflow = CustomerWorkflow(
        bitrix_lead_id=lead_id,
        customer_name="Sam",
        customer_email="sam@example.com",
        total_amount=Decimal("1000.00"),
        amount_paid=Decimal("1000.00"),
    )
    db.add(workflow)
    db.commit()
    txn = PaymentTransaction(
        workflow_id=workflow.id,
        transaction_id=f"CASH-{lead_id}",
        amount=Decimal("1000.00"),
        remaining_balance=Decimal("0.00"),
        source_type="cash",
    )
    db.add(txn)
    db.commit()
    return workflow, txn


async def test_deal_won_waits_for_details_and_goes_on_after_the_last_save(db_session, admissions_on):
    settings = admissions_on
    bitrix = _products(310, (1420, "ACCA"))
    bitrix.seed_lead(310, email="sam@example.com", name="Sam", amount=Decimal("1000"))
    bitrix._mock_leads[310]["ASSIGNED_BY_ID"] = "7"
    settings.bitrix_invoice_sent_trigger_url = "https://bitrix.test/rest/trigger/?target=LEAD_{{ID}}"
    settings.bitrix_backend_convert_lead_to_sales = False
    workflow, txn = _paid(db_session, 310)
    queue = admission_push.subscribe(7)
    notes_before = len(bitrix._mock_notifications)

    await WorkflowOrchestrator(db_session, settings).apply_recorded_payment(
        workflow, txn, amount=Decimal("1000.00"), currency="AED"
    )
    assert 310 not in bitrix._mock_invoice_sent_triggers
    state = db_session.get(LeadAdmissionState, 310)
    assert state.hold_status == "held"
    # The owner gets the popup (reason: payment), never a Bitrix notification.
    assert '"reason":"payment"' in queue.get_nowait()
    assert not any(
        "admission" in n["message"].lower() for n in bitrix._mock_notifications[notes_before:]
    )

    view = await AdmissionService(db_session).save(
        310, [{"key": "p:1420", "values": FULL}], user_id=7, user_name="Asha"
    )
    assert view["released"] is True
    job = await _wait("admission:310")
    assert job.state == background_jobs.STATE_DONE, job.problems
    assert bitrix._mock_invoice_sent_triggers == [310]
    db_session.expire_all()
    assert db_session.get(LeadAdmissionState, 310).hold_status == "released"
    # The lead's Deal Won fields now carry what the agent typed, not placeholders.
    assert bitrix._mock_leads[310]["UF_CRM_1771238558828"] == "24 Hours"


async def test_nothing_waits_when_details_are_complete_or_the_feature_is_off(db_session, admissions_on):
    settings = admissions_on
    bitrix = _products(311, (1420, "ACCA"))
    await AdmissionService(db_session).save(311, [{"key": "p:1420", "values": FULL}], user_id=7, user_name="A")
    assert await AdmissionService(db_session).hold_if_incomplete(311) is False

    _products(312, (1420, "ACCA"))
    settings.admissions_hold_deal_won = False
    assert await AdmissionService(db_session).hold_if_incomplete(312) is False
    settings.admissions_hold_deal_won = True
    settings.admissions_enabled = False
    assert await AdmissionService(db_session).hold_if_incomplete(312) is False
    assert bitrix is not None


# ── Ops cards ─────────────────────────────────────────────────────────────────
async def test_each_ops_card_gets_its_own_courses_details(db_session, admissions_on):
    settings = admissions_on
    settings.bitrix_b2c_pipeline_id = "42"
    bitrix = _products(320, (1420, "ACCA"), (1500, "CMA"))
    service = AdmissionService(db_session)
    await service.save(
        320,
        [{"key": "p:1420", "values": FULL},
         {"key": "p:1500", "values": {**FULL, "course_duration": "40 Hours"}}],
        user_id=7,
        user_name="A",
    )
    sales_id = 990320
    bitrix._mock_deals[sales_id] = {"ID": sales_id, "TITLE": "Sam", "CATEGORY_ID": "16"}
    bitrix._mock_product_rows[("D", sales_id)] = bitrix._mock_product_rows[("L", 320)]

    async def extra(products):
        return await service.deal_fields_for_rows(320, products)

    ids = await bitrix.create_b2c_ops_deals_from_sales(
        sales_deal_id=sales_id, lead_id=320, extra_fields_for=extra
    )
    durations = sorted(bitrix._mock_deals[i]["UF_CRM_6992F5AE7DBBD"] for i in ids)
    assert durations == ["24 Hours", "40 Hours"]
    assert all(bitrix._mock_deals[i]["UF_CRM_6996F9CA2369A"] == "deal-mode_of_training-1" for i in ids)


# ── the Bitrix app endpoints ──────────────────────────────────────────────────
def test_tab_api_needs_a_bitrix_user_and_saves(client, admissions_on):
    _products(330, (1420, "ACCA"))
    assert client.get("/b24/api/lead/330").status_code == 401
    res = client.get("/b24/api/lead/330", headers={"X-B24-Auth": "test-7"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["courses"][0]["name"] == "ACCA" and body["user"]["id"] == 7
    assert [f["key"] for f in body["fields"]][:2] == ["training_start_date", "mode_of_training"]

    res = client.post(
        "/b24/api/lead/330",
        headers={"X-B24-Auth": "test-7"},
        json={"courses": [{"key": "p:1420", "values": {**FULL, "training_cost": "lots"}}]},
    )
    assert res.status_code == 200
    assert res.json()["errors"]["p:1420"]["training_cost"]


def test_pages_can_only_be_framed_by_our_portal(client, admissions_on):
    admissions_on.bitrix24_webhook_url = "https://learnerspoint.bitrix24.com/rest/1/abc/"
    res = client.post("/b24/app")
    assert res.status_code == 200 and "Admission details" in res.text
    assert res.headers["content-security-policy"] == "frame-ancestors https://learnerspoint.bitrix24.com"
    assert "x-frame-options" not in res.headers
    assert client.get("/health").headers.get("x-frame-options") == "DENY"


def test_events_must_come_from_our_portal_and_app(client, admissions_on):
    admissions_on.bitrix24_webhook_url = "https://learnerspoint.bitrix24.com/rest/1/abc/"
    form = {
        "event": "ONCRMLEADUPDATE",
        "data[FIELDS][ID]": "340",
        "auth[domain]": "learnerspoint.bitrix24.com",
        "auth[application_token]": "first-token",
        "auth[user_id]": "7",
    }
    assert client.post("/b24/events", data={**form, "auth[domain]": "evil.example"}).status_code == 403
    assert client.post("/b24/events", data=form).status_code == 200  # first token is kept
    assert client.post("/b24/events", data={**form, "auth[application_token]": "other"}).status_code == 403
    assert client.post("/b24/events", data={**form, "event": "ONCRMLEADADD"}).json()["status"] == "ignored"


def test_admin_can_switch_the_popup_and_set_the_pilot(client, db_session, monkeypatch):
    from app.models.staff_user import ROLE_ADMIN
    from tests.test_admin_api import _login, _make_user

    monkeypatch.setenv("STAFF_JWT_SECRET", "test-secret-for-admissions")
    monkeypatch.setenv("ADMISSIONS_ENABLED", "true")
    get_settings.cache_clear()
    _make_user(db_session, email="admin@example.com", role=ROLE_ADMIN)
    headers = _login(client, "admin@example.com")
    res = client.put(
        "/api/staff/admin/admissions",
        headers=headers,
        json={"popup_enabled": False, "pilot_user_ids": [7, 7, 9]},
    )
    assert res.status_code == 200, res.text
    assert res.json()["popup_enabled"] is False and res.json()["pilot_user_ids"] == [7, 9]
    info = client.get("/api/staff/admin/admissions", headers=headers).json()
    assert info["enabled"] is True and info["leads_waiting"] == 0


async def test_no_popup_on_a_lead_that_is_already_won_or_lost(db_session, admissions_on):
    admissions_on.admissions_popup_on_save = True  # the on-save popup is opt-in now
    bitrix = _products(350, (1420, "ACCA"))
    bitrix.seed_lead(350, email="old@example.com", name="Old Lead", amount=Decimal("1000"))
    bitrix._mock_leads[350]["STATUS_ID"] = "CONVERTED"
    queue = admission_push.subscribe(7)
    result = await AdmissionService(db_session).products_changed(350, 7)
    assert result["status"] == "closed_lead" and queue.empty()


async def test_integration_writes_are_ignored_without_any_bitrix_read(db_session, admissions_on, monkeypatch):
    calls = []

    async def no_read(lead_id):
        calls.append(lead_id)
        return None

    monkeypatch.setattr(b24_app, "_actor_from_lead", no_read)
    await b24_app._note_event(351, 31)  # bitrix-cleanup's own write
    assert 351 not in b24_app._pending and calls == []
    await b24_app._note_event(352, 7)   # a person's save is gathered for the popup
    assert 352 in b24_app._pending
    b24_app.reset_pending()


async def test_a_release_that_fails_is_left_for_the_follow_up_retry(db_session, admissions_on, monkeypatch):
    settings = admissions_on
    bitrix = _products(353, (1420, "ACCA"))
    bitrix.seed_lead(353, email="sam@example.com", name="Sam", amount=Decimal("1000"))
    settings.bitrix_invoice_sent_trigger_url = "https://bitrix.test/rest/trigger/?target=LEAD_{{ID}}"
    settings.bitrix_backend_convert_lead_to_sales = False
    workflow, txn = _paid(db_session, 353)
    orchestrator = WorkflowOrchestrator(db_session, settings)
    await orchestrator.apply_recorded_payment(workflow, txn, amount=Decimal("1000.00"), currency="AED")
    assert db_session.get(LeadAdmissionState, 353).hold_status == "held"

    async def broken_trigger(lead_id):
        raise RuntimeError("Bitrix down")

    monkeypatch.setattr(bitrix, "trigger_invoice_sent", broken_trigger)
    await AdmissionService(db_session).save(353, [{"key": "p:1420", "values": FULL}], user_id=7, user_name="A")
    problems = await WorkflowOrchestrator(db_session, settings).release_admission_hold(353)
    assert problems
    db_session.refresh(txn)
    assert txn.post_state == "problem"  # the recovery loop picks this up and tries again


async def test_saving_products_opens_no_popup_by_default(db_session, admissions_on):
    """The popup opens at Generate Payment Link, not when courses are saved on the lead."""
    admissions_on.admissions_popup_on_save = False
    _products(910, (1420, "ACCA"))
    service = AdmissionService(db_session)
    result = await service.products_changed(910, actor_id=77)
    assert result["status"] == "not_prompted"
    assert result["reason"] == "popup_at_payment_link_only"


# ── popup kept while the browser is not connected ─────────────────────────────
def _at_payment_link(lead_id, user="7"):
    bitrix = _products(lead_id, (1420, "ACCA"))
    bitrix.seed_lead(lead_id, email="sam@example.com", name="Sam", amount=Decimal("1000"))
    bitrix._mock_leads[lead_id].update(
        {"STATUS_ID": get_settings().bitrix_lead_payment_stage_id, "MOVED_BY_ID": user}
    )
    return bitrix


async def test_payment_link_popup_waits_for_the_browser_and_is_sent_once(db_session, admissions_on):
    bitrix = _at_payment_link(320)
    service = AdmissionService(db_session)
    result = await service.prompt_at_payment_link(320, bitrix._mock_leads[320])
    assert result["delivery"] == "held"

    assert await b24_app._held_popups(8) == []  # only the person it was meant for
    lines = await b24_app._held_popups(7)
    assert len(lines) == 1 and '"lead_id":320' in lines[0] and lines[0].startswith("data: ")
    assert await b24_app._held_popups(7) == []


async def test_a_connected_stream_receives_the_kept_popup(db_session, admissions_on):
    class _Request:
        async def is_disconnected(self):
            return False

    bitrix = _at_payment_link(321)
    await AdmissionService(db_session).prompt_at_payment_link(321, bitrix._mock_leads[321])
    other = sessionmaker(bind=db_session.get_bind())()
    response = await b24_app.stream(_Request(), db=other, user={"id": 7})
    events = response.body_iterator
    assert "connected" in await events.__anext__()
    assert '"lead_id":321' in await events.__anext__()
    await events.aclose()
    assert admission_push.listening(7) is False


@pytest.mark.parametrize("change", ["stage_left", "details_filled", "expired"])
async def test_a_kept_popup_that_is_no_longer_needed_is_dropped(
    db_session, admissions_on, monkeypatch, change
):
    bitrix = _at_payment_link(322)
    service = AdmissionService(db_session)
    if change == "expired":
        monkeypatch.setattr(admission_push, "HOLD_SECONDS", -1)
    await service.prompt_at_payment_link(322, bitrix._mock_leads[322])
    if change == "stage_left":
        bitrix._mock_leads[322]["STATUS_ID"] = "NEW"
    if change == "details_filled":
        await service.save(322, [{"key": "p:1420", "values": FULL}], user_id=7, user_name="Asha")

    assert await service.held_prompts(7) == []
    assert admission_push.held(7) == []


async def test_only_the_newest_mover_keeps_the_popup(db_session, admissions_on):
    bitrix = _at_payment_link(323)
    service = AdmissionService(db_session)
    await service.prompt_at_payment_link(323, bitrix._mock_leads[323])
    queue = admission_push.subscribe(9)
    bitrix._mock_leads[323]["MOVED_BY_ID"] = "9"
    result = await service.prompt_at_payment_link(323, bitrix._mock_leads[323])
    assert result["delivery"] == "popup" and not queue.empty()
    assert admission_push.held(7) == []
