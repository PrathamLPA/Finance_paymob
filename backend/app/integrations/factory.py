"""Integration factory — selects mock or real implementations."""

from app.config import Settings, get_settings
from app.integrations.bitrix import MockBitrixClient, RealBitrixClient
from app.integrations.email import MockEmailClient, RealEmailClient
from app.integrations.paymob import MockPaymobClient, RealPaymobClient
from app.integrations.tabby import MockTabbyClient, RealTabbyClient
from app.integrations.tamara import MockTamaraClient, RealTamaraClient
from app.integrations.zoho import MockZohoBooksClient, RealZohoBooksClient

_mock_bitrix_singleton: MockBitrixClient | None = None
_mock_email_singleton: MockEmailClient | None = None
_mock_tabby_singleton: MockTabbyClient | None = None
_mock_tamara_singleton: MockTamaraClient | None = None


def get_bitrix_client(settings: Settings | None = None):
    global _mock_bitrix_singleton
    settings = settings or get_settings()
    if settings.use_mock_integrations or not settings.bitrix24_webhook_url:
        if _mock_bitrix_singleton is None:
            _mock_bitrix_singleton = MockBitrixClient(settings)
        return _mock_bitrix_singleton
    return RealBitrixClient(settings)


def get_paymob_client(settings: Settings | None = None):
    settings = settings or get_settings()
    if settings.use_mock_integrations or not settings.paymob_secret_key:
        return MockPaymobClient(settings)
    return RealPaymobClient(settings)


def get_tabby_client(settings: Settings | None = None):
    global _mock_tabby_singleton
    settings = settings or get_settings()
    if settings.use_mock_integrations or not settings.tabby_secret_key:
        if _mock_tabby_singleton is None:
            _mock_tabby_singleton = MockTabbyClient(settings)
        return _mock_tabby_singleton
    return RealTabbyClient(settings)


def get_tamara_client(settings: Settings | None = None):
    global _mock_tamara_singleton
    settings = settings or get_settings()
    # Mock only when explicitly requested. A missing token must fail loudly in
    # RealTamaraClient, never fall back to a fake "success" checkout.
    if settings.use_mock_integrations:
        if _mock_tamara_singleton is None:
            _mock_tamara_singleton = MockTamaraClient(settings)
        return _mock_tamara_singleton
    return RealTamaraClient(settings)


def get_zoho_client(settings: Settings | None = None):
    settings = settings or get_settings()
    if settings.use_mock_integrations:
        return MockZohoBooksClient(settings)
    # Real client even without refresh token so OAuth setup endpoints work.
    if settings.zoho_client_id or settings.zoho_refresh_token:
        return RealZohoBooksClient(settings)
    return MockZohoBooksClient(settings)


def get_email_client(settings: Settings | None = None):
    global _mock_email_singleton
    settings = settings or get_settings()
    if settings.use_mock_integrations or not settings.real_email_configured:
        if _mock_email_singleton is None:
            _mock_email_singleton = MockEmailClient(settings)
        return _mock_email_singleton
    return RealEmailClient(settings)
