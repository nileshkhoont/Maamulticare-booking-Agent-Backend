import os

os.environ.setdefault("MONGODB_URI", "mongodb://127.0.0.1:27017")
os.environ.setdefault("MONGODB_DB_NAME", "ai_calling_agent_test")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret")
os.environ.setdefault("AGENT_TOOL_SECRET", "test-tool-secret")
# Sarvam: test values only — every Sarvam HTTP call is faked (tests/sarvam_helpers.py).
os.environ.setdefault("SARVAM_ORG_ID", "test-org")
os.environ.setdefault("SARVAM_WORKSPACE_ID", "test-workspace")
os.environ.setdefault("SARVAM_API_KEY", "test-sarvam-key")
os.environ.setdefault("SARVAM_CONNECTION_ID", "test-connection")
os.environ.setdefault("SARVAM_AGENT_PHONE_NUMBER", "test-agent-number")
os.environ.setdefault("SARVAM_MAIN_APP_ID", "main-app")
os.environ.setdefault("SARVAM_MAIN_APP_VERSION", "3")
os.environ.setdefault("SARVAM_WEB_ENQUIRY_APP_ID", "web-app")
os.environ.setdefault("SARVAM_WEB_ENQUIRY_APP_VERSION", "3")
os.environ.setdefault("SARVAM_DAY_BEFORE_APP_ID", "day-before-app")
os.environ.setdefault("SARVAM_DAY_BEFORE_APP_VERSION", "3")
os.environ.setdefault("SARVAM_MORNING_APP_ID", "morning-app")
os.environ.setdefault("SARVAM_MORNING_APP_VERSION", "3")
os.environ.setdefault("SARVAM_INBOUND_WEBHOOK_SIGNING_SECRET", "whsec_test-inbound-secret")
os.environ.setdefault("SARVAM_OUTBOUND_WEBHOOK_TOKEN_SECRET", "test-outbound-token-secret")
os.environ.setdefault("GOOGLE_SERVICE_ACCOUNT_JSON", "")
os.environ.setdefault("GOOGLE_CALENDAR_ID", "test-calendar-id@group.calendar.google.com")
# Pinned so the tests never follow a developer's .env to the real Interakt account.
os.environ["WHATSAPP_PROVIDER"] = "meta"
os.environ["INTERAKT_API_KEY"] = "test-interakt-key"
os.environ["INTERAKT_WEBHOOK_SECRET"] = "test-interakt-secret"
os.environ["INTERAKT_TEMPLATE_LANGUAGE_CODE"] = "en"
os.environ["CHATBOT_ENABLED"] = "false"
os.environ["SARVAM_CHAT_API_KEY"] = "test-sarvam-chat-key"
os.environ.setdefault("META_WHATSAPP_ACCESS_TOKEN", "test-whatsapp-token")
os.environ.setdefault("META_WHATSAPP_PHONE_NUMBER_ID", "test-phone-number-id")
os.environ.setdefault("META_WHATSAPP_APP_SECRET", "test-whatsapp-app-secret")
os.environ.setdefault("META_WHATSAPP_WEBHOOK_VERIFY_TOKEN", "test-whatsapp-verify-token")

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.security import hash_password
from app.db.mongodb import close_db, connect_db, get_database
from app.models.admin import Admin
from app.models.business_config import BusinessConfig, WorkingHours


@pytest_asyncio.fixture(autouse=True)
async def _db():
    if "host.docker.internal" in settings.mongodb_uri:
        settings.mongodb_uri = "mongodb://127.0.0.1:27018"
    await connect_db()
    db = get_database()
    yield
    # Wipe every collection between tests so they stay independent.
    for name in await db.list_collection_names():
        await db.drop_collection(name)
    await close_db()


@pytest_asyncio.fixture
async def business_config() -> BusinessConfig:
    config = BusinessConfig(
        working_days=["monday", "tuesday", "wednesday", "thursday", "friday"],
        working_hours=[WorkingHours(start="09:00", end="17:00")],
        slot_duration_minutes=30,
        buffer_minutes=0,
        holidays=[],
        max_advance_booking_days=30,
        timezone="UTC",
    )
    await config.insert()
    return config


@pytest_asyncio.fixture
async def admin() -> Admin:
    admin = Admin(
        name="Test Admin",
        email="admin@example.com",
        password_hash=hash_password("test-password-123"),
        role="super_admin",
    )
    await admin.insert()
    return admin


@pytest.fixture(autouse=True)
def fake_sarvam(monkeypatch):
    """Replaces every Sarvam API call of the shared client with an in-memory fake (see
    tests/sarvam_helpers.py) — autouse, so no test can ever reach the real Sarvam API. Tests of
    the client itself build their own SarvamClient on a mocked HTTP transport."""
    from tests.sarvam_helpers import FakeSarvam

    return FakeSarvam.install(monkeypatch)


@pytest_asyncio.fixture
async def client():
    from app.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest_asyncio.fixture
async def auth_headers(client: AsyncClient, admin: Admin) -> dict:
    response = await client.post(
        "/api/v1/auth/login", json={"email": admin.email, "password": "test-password-123"}
    )
    token = response.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}
