"""Sign in with Google for staff: only registered people, only the allowed domain."""

import time

import httpx
import pytest

from app.config import get_settings
from app.models.staff_user import ROLE_ADMIN, ROLE_EMPLOYEE, ROLE_MANAGER, StaffUser
from app.services import google_login
from app.services.staff_auth import hash_password

CLIENT_ID = "123-abc.apps.googleusercontent.com"


@pytest.fixture(autouse=True)
def google_on(monkeypatch):
    monkeypatch.setenv("GOOGLE_LOGIN_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GOOGLE_LOGIN_ALLOWED_DOMAIN", "learnerspoint.org")
    monkeypatch.setenv("STAFF_JWT_SECRET", "test-secret-test-secret-test-secret")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _google_says(monkeypatch, status=200, **fields):
    info = {"aud": CLIENT_ID, "iss": "https://accounts.google.com", "exp": str(int(time.time()) + 600),
            "email": "asha@learnerspoint.org", "email_verified": "true", "name": "Asha"}
    info.update(fields)
    monkeypatch.setattr(google_login.httpx, "get",
                        lambda *a, **k: httpx.Response(status, json=info, request=httpx.Request("GET", "x")))


def _person(db, email="asha@learnerspoint.org", role=ROLE_MANAGER, active=True):
    db.add(StaffUser(email=email, name="Asha", role=role, is_active=active,
                     password_hash=hash_password("secret1")))
    db.commit()


def _login(client, credential="x" * 30):
    return client.post("/api/staff/google-login", json={"credential": credential})


def test_a_registered_person_signs_in_with_google_and_gets_their_role(client, db_session, monkeypatch):
    _person(db_session)
    _google_says(monkeypatch)
    res = _login(client)
    assert res.status_code == 200, res.text
    assert res.json()["user"]["email"] == "asha@learnerspoint.org"
    assert res.json()["user"]["role"] == ROLE_MANAGER
    me = client.get("/api/staff/me", headers={"Authorization": f"Bearer {res.json()['token']}"})
    assert me.status_code == 200


def test_someone_not_added_in_people_is_refused_with_a_clear_message(client, db_session, monkeypatch):
    _google_says(monkeypatch, email="new@learnerspoint.org")
    res = _login(client)
    assert res.status_code == 403
    assert "new@learnerspoint.org" in res.json()["detail"] and "People" in res.json()["detail"]


def test_a_switched_off_person_cannot_sign_in(client, db_session, monkeypatch):
    _person(db_session, active=False)
    _google_says(monkeypatch)
    assert _login(client).status_code == 403


@pytest.mark.parametrize("bad", [
    {"aud": "someone-elses-app"},
    {"email": "asha@gmail.com"},  # only learnerspoint.org is allowed in these tests
    {"email": "asha@learnerspoint.org.evil.com"},
    {"email_verified": "false"},
    {"exp": "1000"},
    {"iss": "https://evil.example"},
])
def test_tokens_that_are_not_ours_or_not_allowed_are_refused(client, db_session, monkeypatch, bad):
    _person(db_session)
    _person(db_session, email="asha@gmail.com")
    _google_says(monkeypatch, **bad)
    assert _login(client).status_code == 401


def test_google_rejecting_the_token_is_a_refusal(client, db_session, monkeypatch):
    _person(db_session)
    _google_says(monkeypatch, status=400)
    assert _login(client).status_code == 401


def test_the_button_config_is_public_and_off_when_not_set_up(client, monkeypatch):
    on = client.get("/api/staff/google-config").json()
    assert on == {"enabled": True, "client_id": CLIENT_ID, "domains": ["learnerspoint.org"]}
    monkeypatch.setenv("GOOGLE_LOGIN_CLIENT_ID", "")
    get_settings.cache_clear()
    assert client.get("/api/staff/google-config").json()["enabled"] is False
    assert _login(client).status_code == 401  # nothing to check against


def test_people_can_be_added_without_a_password_and_still_use_a_password_if_given(client, db_session, monkeypatch):
    db_session.add(StaffUser(email="boss@example.com", name="Boss", role=ROLE_ADMIN, is_active=True,
                             password_hash=hash_password("secret1")))
    db_session.commit()
    token = client.post("/api/staff/login", json={"email": "boss@example.com", "password": "secret1"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    made = client.post("/api/staff/admin/people", headers=headers,
                       json={"name": "Google Only", "email": "g@learnerspoint.org", "role": "employee"})
    assert made.status_code == 200, made.text
    # No password was set, so nobody can guess their way in with one.
    assert client.post("/api/staff/login", json={"email": "g@learnerspoint.org", "password": ""}).status_code == 422
    assert client.post("/api/staff/login", json={"email": "g@learnerspoint.org", "password": "anything"}).status_code == 401
    _google_says(monkeypatch, email="g@learnerspoint.org")
    assert _login(client).json()["user"]["role"] == ROLE_EMPLOYEE

    both = client.post("/api/staff/admin/people", headers=headers,
                       json={"name": "Both", "email": "b@learnerspoint.org", "password": "secret22", "role": "manager"})
    assert both.status_code == 200
    assert client.post("/api/staff/login", json={"email": "b@learnerspoint.org", "password": "secret22"}).status_code == 200


def test_it_reuses_the_gmail_or_drive_google_client_when_no_login_client_is_set(client, monkeypatch):
    monkeypatch.setenv("GOOGLE_LOGIN_CLIENT_ID", "")
    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_ID", "drive-client.apps.googleusercontent.com")
    get_settings.cache_clear()
    assert client.get("/api/staff/google-config").json()["client_id"] == "drive-client.apps.googleusercontent.com"
    monkeypatch.setenv("GMAIL_CLIENT_ID", "gmail-client.apps.googleusercontent.com")
    get_settings.cache_clear()
    assert client.get("/api/staff/google-config").json()["client_id"] == "gmail-client.apps.googleusercontent.com"


def test_several_domains_can_be_allowed_and_each_person_still_has_to_be_added(client, db_session, monkeypatch):
    monkeypatch.setenv("GOOGLE_LOGIN_ALLOWED_DOMAIN", "learnerspoint.org, gmail.com")
    get_settings.cache_clear()
    assert client.get("/api/staff/google-config").json()["domains"] == ["learnerspoint.org", "gmail.com"]
    _person(db_session, email="ravi@gmail.com", role=ROLE_EMPLOYEE)
    _google_says(monkeypatch, email="ravi@gmail.com")
    assert _login(client).json()["user"]["role"] == ROLE_EMPLOYEE
    _google_says(monkeypatch, email="stranger@gmail.com")  # right domain, but never added
    assert _login(client).status_code == 403
    _google_says(monkeypatch, email="x@yahoo.com")  # wrong domain
    refused = _login(client)
    assert refused.status_code == 401 and "@learnerspoint.org or @gmail.com" in refused.json()["detail"]
    assert _default_domains() == ["learnerspoint.org", "gmail.com"]


def _default_domains():
    from app.config import Settings

    return google_login.allowed_domains(Settings(_env_file=None, google_login_allowed_domain=Settings.model_fields[
        "google_login_allowed_domain"].default))
