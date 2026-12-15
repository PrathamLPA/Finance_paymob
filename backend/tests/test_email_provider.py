"""Email can go out through Gmail instead of SendGrid (EMAIL_PROVIDER=gmail)."""

import base64
from email import message_from_bytes, policy

import pytest

from app.config import get_settings
from app.integrations import gmail
from app.integrations.email import MockEmailClient, RealEmailClient
from app.integrations.factory import get_email_client


class _Reply:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.content, self.text = data, status, b"x", str(data)

    def json(self):
        return self._data


class _FakeGoogle:
    """Stands in for Google: records every call."""

    def __init__(self, send_status=200):
        self.calls, self.send_status = [], send_status

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url.endswith("/token"):
            return _Reply({"access_token": "tok", "refresh_token": "ref"})
        return _Reply({"id": "msg-1"} if self.send_status < 400 else {"error": "bad"}, self.send_status)

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _Reply({"email": "finance@learnerspoint.org"})


@pytest.fixture
def gmail_settings():
    settings = get_settings().model_copy(update={
        "use_mock_integrations": False,
        "email_provider": "gmail",
        "gmail_client_id": "cid", "gmail_client_secret": "secret", "gmail_refresh_token": "refresh",
        "sendgrid_api_key": "",
        "sendgrid_from_email": "finance@learnerspoint.org", "sendgrid_from_name": "Learners Point Finance",
        "public_base_url": "https://api.example.com",
    })
    gmail._token_cache.update(token="", exp=0.0, key="")
    return settings


def test_gmail_is_used_only_when_chosen_and_complete(gmail_settings):
    assert isinstance(get_email_client(gmail_settings), RealEmailClient)
    half = gmail_settings.model_copy(update={"gmail_refresh_token": ""})
    assert isinstance(get_email_client(half), MockEmailClient)
    assert not isinstance(get_email_client(half), RealEmailClient)
    # SendGrid stays the default.
    default = get_settings().model_copy(update={"use_mock_integrations": False, "sendgrid_api_key": "k"})
    assert default.email_provider == "sendgrid" and default.real_email_configured


def test_the_google_drive_client_is_reused_when_gmail_has_none(gmail_settings):
    shared = gmail_settings.model_copy(update={
        "gmail_client_id": "", "gmail_client_secret": "",
        "google_drive_client_id": "drive-id", "google_drive_client_secret": "drive-secret",
    })
    assert shared.gmail_oauth_client_id == "drive-id" and shared.real_email_configured


def test_one_google_sign_in_can_serve_drive_and_gmail(gmail_settings):
    from app.integrations.google_drive import GoogleDriveClient

    shared = gmail_settings.model_copy(update={
        "gmail_client_id": "", "gmail_client_secret": "", "gmail_refresh_token": "",
        "google_drive_client_id": "drive-id", "google_drive_client_secret": "drive-secret",
        "google_drive_refresh_token": "drive-refresh",
    })
    assert shared.real_email_configured and gmail.GmailClient(shared).configured
    # The Drive sign-in link asks for both permissions only when Gmail is the provider.
    both = GoogleDriveClient(shared).build_authorization_url()
    assert "drive.file" in both and "gmail.send" in both
    drive_only = shared.model_copy(update={"email_provider": "sendgrid"})
    assert "gmail.send" not in GoogleDriveClient(drive_only).build_authorization_url()


def test_a_message_is_sent_as_the_finance_mailbox(gmail_settings, monkeypatch, tmp_path):
    google = _FakeGoogle()
    monkeypatch.setattr(gmail, "_http", lambda: google)
    pdf = tmp_path / "terms.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")

    sent = RealEmailClient(gmail_settings)._send_mail(
        to_email="sam@example.com", subject="Payment Request", body="Pay here: https://x/y",
        attachment_path=str(pdf),
    )

    assert sent is True
    url, kwargs = google.calls[-1]
    assert url.endswith("/messages/send") and kwargs["headers"] == {"Authorization": "Bearer tok"}
    message = message_from_bytes(base64.urlsafe_b64decode(kwargs["json"]["raw"]), policy=policy.default)
    assert message["To"] == "sam@example.com" and message["Subject"] == "Payment Request"
    assert "finance@learnerspoint.org" in message["From"] and "Learners Point Finance" in message["From"]
    assert "Pay here" in message.get_body().get_content()
    assert [a.get_filename() for a in message.iter_attachments()] == ["terms.pdf"]


def test_a_refused_message_is_reported_not_raised(gmail_settings, monkeypatch):
    monkeypatch.setattr(gmail, "_http", lambda: _FakeGoogle(send_status=403))
    assert RealEmailClient(gmail_settings)._send_mail(
        to_email="sam@example.com", subject="s", body="b"
    ) is False


def test_the_sign_in_link_asks_only_to_send(gmail_settings):
    url = gmail.GmailClient(gmail_settings).build_authorization_url()
    assert "gmail.send" in url and "gmail.readonly" not in url and "gmail.modify" not in url
    assert "api.example.com%2Fapi%2Fdev%2Fgmail%2Foauth-callback" in url
    assert "access_type=offline" in url and "login_hint=finance%40learnerspoint.org" in url


def test_the_connect_page_and_status_work(client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "gmail_client_id", "cid")
    monkeypatch.setattr(settings, "public_base_url", "https://api.example.com")
    redirect = client.get("/api/dev/gmail/connect", follow_redirects=False)
    assert redirect.status_code in (302, 307) and "accounts.google.com" in redirect.headers["location"]
    status = client.get("/api/dev/gmail/status").json()
    assert status["configured"] is False and "GMAIL_REFRESH_TOKEN" in status["message"]
