"""POS slip number: ask Paymob whether the amount was really received."""

import io
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.integrations import paymob as paymob_module
from app.integrations.paymob import MockPaymobClient
from app.models.cash_collection import STATUS_CLAIMED, CashCollection
from app.models.customer_workflow import CustomerWorkflow
from app.models.staff_user import ROLE_ADMIN, ROLE_EMPLOYEE, StaffUser
from app.services import pos_verification
from app.services.staff_auth import hash_password

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 200 + b"\xff\xd9"


@pytest.fixture(autouse=True)
def paymob_transactions():
    paymob_module.MOCK_TRANSACTIONS.clear()
    yield paymob_module.MOCK_TRANSACTIONS
    paymob_module.MOCK_TRANSACTIONS.clear()


def _txn(amount=100, *, success=True, pending=False, refunded=False, currency="AED"):
    return {"success": success, "pending": pending, "amount_cents": int(amount * 100),
            "currency": currency, "is_refunded": refunded, "is_voided": False}


def _desk(db, lead=700001, due="100.00"):
    workflow = CustomerWorkflow(
        bitrix_lead_id=lead, customer_name="Pos Customer", customer_email="pos@example.com",
        total_amount=Decimal("300.00"), amount_paid=Decimal("0.00"), currency="AED")
    employee = StaffUser(email=f"e{lead}@example.com", name="Desk", role=ROLE_EMPLOYEE,
                         password_hash=hash_password("secret1"), is_active=True)
    db.add_all([workflow, employee])
    db.flush()
    row = CashCollection(
        workflow_id=workflow.id, bitrix_lead_id=lead, installment_number=1,
        due_amount=Decimal(due), currency="AED", status=STATUS_CLAIMED, claimed_by_id=employee.id,
        details_ready_at=datetime.now(timezone.utc))
    db.add(row)
    db.commit()
    return row, employee


async def _check(db, row, number, amount=None):
    return await pos_verification.check_pos_transaction(db, MockPaymobClient(), row, number, amount)


@pytest.mark.asyncio
async def test_every_answer_paymob_can_give(db_session, paymob_transactions):
    row, _ = _desk(db_session)
    paymob_transactions.update({
        "111": _txn(100), "222": _txn(80), "333": _txn(100, success=False),
        "444": _txn(100, pending=True), "555": _txn(100, refunded=True),
        "666": _txn(100, currency="USD")})
    expect = {"": "empty", "999": "not_found", "abc": "not_found", "111": "verified",
              "222": "amount_mismatch", "333": "not_paid", "444": "not_paid",
              "555": "refunded", "666": "amount_mismatch"}
    for number, status in expect.items():
        assert (await _check(db_session, row, number)).status == status, number
    # The amount being collected is what counts, not the amount first asked for.
    assert (await _check(db_session, row, "222", Decimal("80"))).status == "verified"
    assert "100.00" in (await _check(db_session, row, "111")).message


@pytest.mark.asyncio
async def test_a_number_cannot_be_used_twice(db_session, paymob_transactions):
    row, _ = _desk(db_session)
    other, _ = _desk(db_session, lead=700002)
    paymob_transactions["111"] = _txn(100)
    other.pos_transaction_id = "111"
    db_session.commit()
    assert (await _check(db_session, row, "111")).status == "already_used"
    assert (await _check(db_session, other, "111")).status == "verified"  # its own number


@pytest.mark.asyncio
async def test_paymob_being_unreachable_is_its_own_answer(db_session):
    class Down:
        async def lookup_transaction(self, number):
            return "unavailable", None

    row, _ = _desk(db_session)
    result = await pos_verification.check_pos_transaction(db_session, Down(), row, "111")
    assert result.status == "unavailable" and not result.ok


def _login(client, email):
    res = client.post("/api/staff/login", json={"email": email, "password": "secret1"})
    return {"Authorization": f"Bearer {res.json()['token']}"}


def _collect(client, headers, row_id, number, amount=None):
    data = {"collect_method": "pos", "pos_transaction_id": number}
    if amount:
        data["amount"] = amount
    return client.post(f"/api/staff/cash/{row_id}/collect", headers=headers, data=data,
                       files={"proof": ("slip.jpg", io.BytesIO(JPEG), "image/jpeg")})


def test_verify_route_answers_the_desk(client, db_session, paymob_transactions):
    row, employee = _desk(db_session)
    paymob_transactions["111"] = _txn(100)
    headers = _login(client, employee.email)
    ok = client.post(f"/api/staff/cash/{row.id}/verify-pos", headers=headers, json={"transaction_id": "111"})
    assert ok.json()["status"] == "verified" and ok.json()["ok"] is True and ok.json()["mode"] == "warn"
    bad = client.post(f"/api/staff/cash/{row.id}/verify-pos", headers=headers, json={"transaction_id": "404"})
    assert bad.json()["status"] == "not_found" and bad.json()["ok"] is False
    # Another employee's collection is not theirs to check.
    other, _ = _desk(db_session, lead=700003)
    assert client.post(f"/api/staff/cash/{other.id}/verify-pos", headers=headers,
                       json={"transaction_id": "111"}).status_code == 403


def test_warn_mode_never_blocks_but_remembers_the_result(client, db_session, paymob_transactions):
    row, employee = _desk(db_session)
    res = _collect(client, _login(client, employee.email), row.id, "404")  # Paymob has no such number
    assert res.status_code == 200, res.text
    db_session.refresh(row)
    assert (row.pos_transaction_id, row.pos_check_status) == ("404", "not_found")
    assert "Paymob has no payment" in row.pos_check_note
    assert res.json()["collection"]["pos_check_status"] == "not_found"


def test_block_mode_stops_an_unconfirmed_payment_and_lets_a_confirmed_one_through(
    client, db_session, paymob_transactions
):
    row, employee = _desk(db_session)
    admin = StaffUser(email="boss@example.com", name="Boss", role=ROLE_ADMIN,
                      password_hash=hash_password("secret1"), is_active=True)
    db_session.add(admin)
    db_session.commit()
    set_mode = client.put("/api/staff/admin/pos-verification", headers=_login(client, admin.email),
                          json={"mode": "block"})
    assert set_mode.json() == {"pos_verification_mode": "block"}
    assert client.put("/api/staff/admin/pos-verification", headers=_login(client, admin.email),
                      json={"mode": "nope"}).status_code == 400

    headers = _login(client, employee.email)
    stopped = _collect(client, headers, row.id, "404")
    assert stopped.status_code == 400 and "Paymob has no payment" in stopped.json()["detail"]
    db_session.refresh(row)
    assert row.status == STATUS_CLAIMED  # nothing was recorded

    paymob_transactions["111"] = _txn(100)
    done = _collect(client, headers, row.id, "111")
    assert done.status_code == 200, done.text
    db_session.refresh(row)
    assert (row.pos_transaction_id, row.pos_check_status) == ("111", "verified")
    assert db_session.scalar(select(CashCollection.status).where(CashCollection.id == row.id)) != STATUS_CLAIMED


def test_off_mode_skips_the_check(client, db_session):
    row, employee = _desk(db_session)
    admin = StaffUser(email="boss2@example.com", name="Boss", role=ROLE_ADMIN,
                      password_hash=hash_password("secret1"), is_active=True)
    db_session.add(admin)
    db_session.commit()
    client.put("/api/staff/admin/pos-verification", headers=_login(client, admin.email), json={"mode": "off"})
    res = _collect(client, _login(client, employee.email), row.id, "")
    assert res.status_code == 200, res.text
    db_session.refresh(row)
    assert row.pos_check_status == "not_checked"
