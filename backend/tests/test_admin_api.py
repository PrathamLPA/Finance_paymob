"""Developer admin API: sign in, see counts, manage people, flip the finance check."""

import os

import pytest

from app.config import get_settings
from app.models.staff_user import ROLE_ADMIN, ROLE_MANAGER, StaffUser
from app.services.staff_auth import hash_password


@pytest.fixture(autouse=True)
def _jwt_secret(monkeypatch):
    monkeypatch.setitem(os.environ, "STAFF_JWT_SECRET", "test-secret-for-admin")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _make_user(db, *, email: str, role: str, password: str = "secret1") -> StaffUser:
    user = StaffUser(
        email=email,
        name=email.split("@")[0].title(),
        password_hash=hash_password(password),
        role=role,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _login(client, email: str, password: str = "secret1") -> dict:
    res = client.post("/api/staff/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    token = res.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_admin_full_flow(client, db_session):
    _make_user(db_session, email="admin@example.com", role=ROLE_ADMIN)
    admin = _login(client, "admin@example.com")

    # Lands with the admin role and sees the control numbers.
    me = client.get("/api/staff/me", headers=admin).json()
    assert me["role"] == "admin"
    overview = client.get("/api/staff/admin/overview", headers=admin)
    assert overview.status_code == 200
    body = overview.json()
    assert body["finance_manager_verification"] is False
    assert body["staff"]["admin"] == 1
    assert body["transactions"] == 0

    # Can add a finance manager and an employee.
    created = client.post(
        "/api/staff/admin/people",
        headers=admin,
        json={"email": "fin@example.com", "name": "Fin", "password": "secret1", "role": "manager"},
    )
    assert created.status_code == 200, created.text
    emp = client.post(
        "/api/staff/admin/people",
        headers=admin,
        json={"email": "emp@example.com", "name": "Emp", "password": "secret1", "role": "employee"},
    )
    assert emp.status_code == 200
    people = client.get("/api/staff/admin/people", headers=admin).json()["items"]
    assert {p["email"] for p in people} == {"admin@example.com", "fin@example.com", "emp@example.com"}

    # Can reset a password and deactivate, but never lock themselves out.
    emp_id = emp.json()["id"]
    patched = client.patch(
        f"/api/staff/admin/people/{emp_id}",
        headers=admin,
        json={"password": "newpass1", "is_active": False},
    )
    assert patched.status_code == 200 and patched.json()["is_active"] is False
    assert client.post(
        "/api/staff/login", json={"email": "emp@example.com", "password": "newpass1"}
    ).status_code == 401  # inactive
    self_lock = client.patch(
        f"/api/staff/admin/people/{me['id']}", headers=admin, json={"is_active": False}
    )
    assert self_lock.status_code == 400

    # Can switch the finance check on and off; manager screens still open for admin.
    assert client.put(
        "/api/staff/admin/verification", headers=admin, json={"enabled": True}
    ).json()["finance_manager_verification"] is True
    assert client.get("/api/staff/admin/overview", headers=admin).json()[
        "finance_manager_verification"
    ] is True
    assert client.get("/api/staff/dashboard", headers=admin).status_code == 200
    assert client.get("/api/staff/admin/verifications", headers=admin).status_code == 200
    assert client.put(
        "/api/staff/admin/verification", headers=admin, json={"enabled": False}
    ).json()["finance_manager_verification"] is False


def test_manager_cannot_use_admin_routes_but_can_review(client, db_session):
    _make_user(db_session, email="fin@example.com", role=ROLE_MANAGER)
    manager = _login(client, "fin@example.com")
    assert client.get("/api/staff/admin/overview", headers=manager).status_code == 403
    assert client.get("/api/staff/admin/people", headers=manager).status_code == 403
    assert client.put(
        "/api/staff/admin/verification", headers=manager, json={"enabled": True}
    ).status_code == 403
    # The finance-check queue is for managers.
    assert client.get("/api/staff/admin/verifications", headers=manager).status_code == 200


def test_payment_links_page_lists_links_emails_and_mode(client, db_session):
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal

    from app.models.customer_workflow import CustomerWorkflow
    from app.models.email_log import EmailLog
    from app.models.payment_session import PaymentSession

    _make_user(db_session, email="admin@example.com", role=ROLE_ADMIN)
    manager = _login(client, "admin@example.com")

    workflow = CustomerWorkflow(
        bitrix_lead_id=777, customer_name="Sam", customer_email="sam@example.com"
    )
    db_session.add(workflow)
    db_session.commit()
    session = PaymentSession(
        workflow_id=workflow.id,
        token="tok-abc-123",
        source_type="lead",
        source_id=777,
        charge_amount=Decimal("2.10"),
        merchant_reference="WF-1",
        customer_payment_mode="tabby",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db_session.add(session)
    db_session.add(
        EmailLog(
            to_email="sam@example.com",
            subject="Payment Request",
            body="Pay here: https://x/payment/tok-abc-123",
            status="sent",
        )
    )
    db_session.add(
        EmailLog(to_email="other@example.com", subject="Other", body="no link", status="sent")
    )
    db_session.commit()

    res = client.get("/api/staff/admin/payment-links", headers=manager)
    assert res.status_code == 200, res.text
    body = res.json()
    assert len(body["links"]) == 1
    link = body["links"][0]
    assert link["lead_id"] == 777
    assert link["chosen_mode"] == "tabby"
    assert link["payment_url"].endswith("/payment/tok-abc-123")
    assert [m["to"] for m in link["emails"]] == ["sam@example.com"]
    assert len(body["emails"]) == 2
    assert body["pending_approvals"] == []
    assert body["price_approvals"] == []

    from app.models.price_approval import PriceApproval

    db_session.add(
        PriceApproval(
            workflow_id=workflow.id,
            bitrix_lead_id=777,
            token="appr-tok-9",
            manager_name="Mona Manager",
            manager_email="mona@example.com",
            notified_via="sendgrid",
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )
    )
    db_session.add(
        EmailLog(
            to_email="mona@example.com",
            subject="Price approval needed",
            body="Review: https://x/approvals/appr-tok-9",
            status="sent",
        )
    )
    db_session.commit()
    approvals = client.get("/api/staff/admin/payment-links", headers=manager).json()["price_approvals"]
    assert len(approvals) == 1
    assert approvals[0]["manager_name"] == "Mona Manager"
    assert approvals[0]["manager_email"] == "mona@example.com"
    assert approvals[0]["approval_url"].endswith("/approvals/appr-tok-9")
    assert [m["to"] for m in approvals[0]["emails"]] == ["mona@example.com"]


def test_data_mode_separates_test_and_live_and_clear_only_touches_active_mode(client, db_session):
    from decimal import Decimal

    from app.models.customer_workflow import CustomerWorkflow
    from app.models.email_log import EmailLog
    from app.models.payment_transaction import PaymentTransaction

    _make_user(db_session, email="admin@example.com", role=ROLE_ADMIN)
    admin = _login(client, "admin@example.com")

    # Fresh installs behave like today: test mode.
    assert client.get("/api/staff/admin/overview", headers=admin).json()["data_mode"] == "test"

    def add_payment(lead_id: int, txn_id: str) -> None:
        wf = CustomerWorkflow(bitrix_lead_id=lead_id, customer_name=f"Lead {lead_id}")
        db_session.add(wf)
        db_session.commit()
        db_session.add(
            PaymentTransaction(
                workflow_id=wf.id,
                transaction_id=txn_id,
                amount=Decimal("10.00"),
                remaining_balance=Decimal("0.00"),
            )
        )
        db_session.commit()

    add_payment(1, "TEST-1")  # stamped test
    assert client.get("/api/staff/admin/overview", headers=admin).json()["transactions"] == 1

    # Switch to production: the test payment disappears from the staff view.
    res = client.put("/api/staff/admin/data-mode", headers=admin, json={"mode": "live"})
    assert res.json()["data_mode"] == "live"
    assert client.get("/api/staff/admin/overview", headers=admin).json()["transactions"] == 0

    add_payment(2, "LIVE-1")  # stamped live
    assert client.get("/api/staff/admin/overview", headers=admin).json()["transactions"] == 1
    db_session.add(EmailLog(to_email="a@b.c", subject="live mail", status="sent"))
    db_session.commit()

    # Clear needs the exact phrase, and only deletes the active (live) mode.
    assert client.post("/api/staff/admin/clear-data", headers=admin, json={"confirm": "yes"}).status_code == 400
    assert client.post(
        "/api/staff/admin/clear-data", headers=admin, json={"confirm": "DELETE LIVE DATA"}
    ).status_code == 200
    assert client.get("/api/staff/admin/overview", headers=admin).json()["transactions"] == 0

    # Back in test mode the test payment is still there.
    client.put("/api/staff/admin/data-mode", headers=admin, json={"mode": "test"})
    assert client.get("/api/staff/admin/overview", headers=admin).json()["transactions"] == 1
    cleared = client.post(
        "/api/staff/admin/clear-data", headers=admin, json={"confirm": "CLEAR TEST DATA"}
    ).json()
    assert cleared["deleted"]["payment_transactions"] == 1
    assert cleared["deleted"]["customer_workflows"] == 1
    assert client.get("/api/staff/admin/overview", headers=admin).json()["transactions"] == 0


def test_data_mode_routes_are_admin_only(client, db_session):
    _make_user(db_session, email="fin@example.com", role=ROLE_MANAGER)
    manager = _login(client, "fin@example.com")
    assert client.put("/api/staff/admin/data-mode", headers=manager, json={"mode": "live"}).status_code == 403
    assert client.post("/api/staff/admin/clear-data", headers=manager, json={"confirm": "x"}).status_code == 403


def test_payment_links_page_is_developer_only(client, db_session):
    _make_user(db_session, email="fin@example.com", role=ROLE_MANAGER)
    manager = _login(client, "fin@example.com")
    assert client.get("/api/staff/admin/payment-links", headers=manager).status_code == 403


def test_approved_manager_request_shows_the_payment_link_and_who_got_it(client, db_session):
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal

    from app.models.customer_workflow import CustomerWorkflow
    from app.models.email_log import EmailLog
    from app.models.payment_session import PaymentSession
    from app.models.price_approval import PriceApproval

    _make_user(db_session, email="admin@example.com", role=ROLE_ADMIN)
    admin = _login(client, "admin@example.com")
    now = datetime.now(timezone.utc)
    workflow = CustomerWorkflow(
        bitrix_lead_id=888,
        customer_name="Noor Customer",
        customer_email="noor@example.com",
        customer_phone="+971500000001",
    )
    db_session.add(workflow)
    db_session.commit()
    db_session.add(
        PriceApproval(
            workflow_id=workflow.id,
            bitrix_lead_id=888,
            token="appr-linked",
            status="approved",
            manager_name="Mona Manager",
            manager_email="mona@example.com",
            decided_at=now - timedelta(minutes=2),
            expires_at=now + timedelta(days=1),
        )
    )
    db_session.add(
        PaymentSession(
            workflow_id=workflow.id,
            token="link-token-1",
            source_type="lead",
            source_id=888,
            charge_amount=Decimal("10.00"),
            merchant_reference="WF-L-1",
            link_commented_at=now - timedelta(minutes=1),
            expires_at=now + timedelta(days=1),
        )
    )
    db_session.add(
        EmailLog(
            to_email="noor@example.com",
            subject="Payment Request",
            body="Pay: https://x/payment/link-token-1",
            status="sent",
        )
    )
    db_session.commit()

    body = client.get("/api/staff/admin/payment-links", headers=admin).json()
    approval = body["price_approvals"][0]
    assert approval["customer_email"] == "noor@example.com"
    link = approval["payment_link"]
    assert link["url"].endswith("/payment/link-token-1")
    assert link["bitrix_posted_at"] is not None
    assert [m["to"] for m in link["emails"]] == ["noor@example.com"]
    row = body["links"][0]
    assert row["customer_email"] == "noor@example.com"
    assert row["customer_phone"] == "+971500000001"
    assert row["bitrix_posted_at"] is not None


def test_admin_alone_is_enough_to_set_up_the_whole_team(client, db_session, monkeypatch):
    """Only the admin variables are set. The admin adds a finance manager, who adds a cash desk user."""
    from app.services.staff_auth import (
        bootstrap_manager_if_needed,
        sync_bootstrap_admin_credentials,
    )

    settings = get_settings()
    monkeypatch.setattr(settings, "staff_bootstrap_manager_email", "")
    monkeypatch.setattr(settings, "staff_bootstrap_manager_password", "")
    monkeypatch.setattr(settings, "developer_admin_email", "boss@example.com")
    monkeypatch.setattr(settings, "developer_admin_password", "a-strong-pass-1")

    assert bootstrap_manager_if_needed(db_session, settings) is None  # no manager variables: nothing made
    admin_user = sync_bootstrap_admin_credentials(db_session, settings)
    assert admin_user is not None and admin_user.role == ROLE_ADMIN

    admin = _login(client, "boss@example.com", "a-strong-pass-1")
    made = client.post(
        "/api/staff/admin/people", headers=admin,
        json={"email": "fin@example.com", "name": "Fin", "password": "secret1", "role": "manager"},
    )
    assert made.status_code == 200 and made.json()["role"] == "manager"

    manager = _login(client, "fin@example.com")
    desk = client.post(
        "/api/staff/employees", headers=manager,
        json={"email": "desk@example.com", "name": "Desk", "password": "secret1"},
    )
    assert desk.status_code == 200 and desk.json()["role"] == "employee"

    # A cash desk user cannot add anyone.
    employee = _login(client, "desk@example.com")
    blocked = client.post(
        "/api/staff/employees", headers=employee,
        json={"email": "x@example.com", "name": "X", "password": "secret1"},
    )
    assert blocked.status_code == 403


def test_delete_people_only_when_they_have_no_history(client, db_session):
    from app.models.app_setting import AppSetting

    admin_user = _make_user(db_session, email="admin@example.com", role=ROLE_ADMIN)
    manager_user = _make_user(db_session, email="fin@example.com", role=ROLE_MANAGER)
    fresh = _make_user(db_session, email="new@example.com", role="employee")
    used = _make_user(db_session, email="used@example.com", role="employee")
    db_session.add(AppSetting(key="demo", value="x", updated_by_id=used.id))  # has history
    db_session.commit()
    admin = _login(client, "admin@example.com")

    # An account that was never used can be deleted.
    gone = client.delete(f"/api/staff/admin/people/{fresh.id}", headers=admin)
    assert gone.status_code == 200 and gone.json()["deleted"] is True
    assert db_session.get(StaffUser, fresh.id) is None

    # One with history is refused and kept (deactivate instead).
    kept = client.delete(f"/api/staff/admin/people/{used.id}", headers=admin)
    assert kept.status_code == 409 and "Deactivate" in kept.json()["detail"]
    assert db_session.get(StaffUser, used.id) is not None

    # Not yourself, not someone who does not exist, and only the admin may do it.
    assert client.delete(f"/api/staff/admin/people/{admin_user.id}", headers=admin).status_code == 400
    assert client.delete("/api/staff/admin/people/99999", headers=admin).status_code == 404
    manager = _login(client, "fin@example.com")
    assert client.delete(f"/api/staff/admin/people/{manager_user.id}", headers=manager).status_code == 403


def test_a_manager_can_delete_only_cash_desk_people(client, db_session):
    _make_user(db_session, email="fin@example.com", role=ROLE_MANAGER)
    other_manager = _make_user(db_session, email="fin2@example.com", role=ROLE_MANAGER)
    desk = _make_user(db_session, email="desk@example.com", role="employee")
    manager = _login(client, "fin@example.com")

    assert client.delete(f"/api/staff/employees/{other_manager.id}", headers=manager).status_code == 404
    assert db_session.get(StaffUser, other_manager.id) is not None
    assert client.delete(f"/api/staff/employees/{desk.id}", headers=manager).status_code == 200
    assert db_session.get(StaffUser, desk.id) is None

    employee = _make_user(db_session, email="d2@example.com", role="employee")
    token = _login(client, "d2@example.com")
    assert client.delete(f"/api/staff/employees/{employee.id}", headers=token).status_code == 403


def test_admin_can_set_the_finance_check_for_each_payment_type(client, db_session):
    _make_user(db_session, email="admin@example.com", role=ROLE_ADMIN)
    _make_user(db_session, email="fin@example.com", role=ROLE_MANAGER)
    admin = _login(client, "admin@example.com")

    overview = client.get("/api/staff/admin/overview", headers=admin).json()
    channels = {c["channel"]: c["enabled"] for c in overview["verification_channels"]}
    assert set(channels) == {"online", "tabby", "tamara", "bank_transfer", "cash", "pos"}
    assert not any(channels.values()) and overview["finance_manager_verification"] is False

    res = client.put("/api/staff/admin/verification/channels/cash", headers=admin, json={"enabled": True})
    assert res.status_code == 200
    state = {c["channel"]: c["enabled"] for c in res.json()["channels"]}
    assert state["cash"] is True and state["online"] is False
    assert res.json()["finance_manager_verification"] is True

    assert client.put("/api/staff/admin/verification/channels/crypto", headers=admin,
                      json={"enabled": True}).status_code == 404
    # Only the admin may change it.
    manager = _login(client, "fin@example.com")
    assert client.put("/api/staff/admin/verification/channels/cash", headers=manager,
                      json={"enabled": False}).status_code == 403
    # The finance manager can see the state on the Finance check page.
    listing = client.get("/api/staff/admin/verifications", headers=manager).json()
    assert {c["channel"]: c["enabled"] for c in listing["channels"]}["cash"] is True

    # The all-payments switch sets every type.
    allon = client.put("/api/staff/admin/verification", headers=admin, json={"enabled": True}).json()
    assert all(c["enabled"] for c in allon["channels"])
