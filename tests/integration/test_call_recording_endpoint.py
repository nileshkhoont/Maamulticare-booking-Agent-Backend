"""GET /api/v1/calls/{id}/recording streams a Sarvam call's recording through our backend (plan D7),
and the old Edesy-only voice-agent settings endpoints are gone."""

from datetime import UTC, datetime

import pytest
from httpx import AsyncClient

from app.integrations.sarvam.client import sarvam_client
from app.models.call import Call
from app.models.call_schedule import CallSchedule


class FakeStream:
    media_type = "audio/wav"

    def __init__(self, body: bytes):
        self.body = body
        self.closed = False

    async def chunks(self):
        for i in range(0, len(self.body), 4):
            yield self.body[i : i + 4]

    async def aclose(self):
        self.closed = True


@pytest.fixture
def recordings(monkeypatch):
    """interaction_id -> FakeStream; records each (app_id, interaction_id) asked for."""
    state = {"streams": {}, "requests": []}

    async def open_recording(app_id, interaction_id):
        state["requests"].append((app_id, interaction_id))
        return state["streams"].get(interaction_id)

    monkeypatch.setattr(sarvam_client, "open_recording", open_recording)
    return state


async def _call(**overrides) -> Call:
    fields = dict(
        person_id="p1",
        call_type="outbound_admin_scheduled",
        direction="outbound",
        call_status="answered",
        provider="sarvam",
        provider_call_id="attempt-rec",
        provider_conversation_id="20261215/rec",
        start_time=datetime.now(UTC),
    )
    fields.update(overrides)
    call = Call(**fields)
    await call.insert()
    return call


@pytest.mark.asyncio
async def test_sarvam_recording_is_streamed_to_the_admin(client: AsyncClient, auth_headers: dict, recordings):
    stream = FakeStream(b"RIFF0000WAVEfmt data")
    recordings["streams"]["20261215/rec"] = stream
    call = await _call()

    response = await client.get(f"/api/v1/calls/{call.id}/recording", headers=auth_headers)

    assert response.status_code == 200
    assert response.content == b"RIFF0000WAVEfmt data"
    assert response.headers["content-type"].startswith("audio/wav")
    assert response.headers["cache-control"] == "private, no-store"
    assert recordings["requests"] == [("main-app", "20261215/rec")]
    assert stream.closed is True


@pytest.mark.parametrize(
    ("purpose", "app_id"),
    [
        ("appointment_reminder_morning", "morning-app"),
        ("appointment_reminder_day_before", "day-before-app"),
        ("web_enquiry", "web-app"),
        ("admin_scheduled", "main-app"),
    ],
)
@pytest.mark.asyncio
async def test_recording_is_read_from_the_agent_that_made_the_call(
    client: AsyncClient, auth_headers: dict, recordings, purpose: str, app_id: str
):
    schedule = CallSchedule(
        person_id="p1",
        scheduled_at=datetime.now(UTC),
        call_purpose=purpose,
        requested_by="system",
        status="completed",
    )
    await schedule.insert()
    recordings["streams"]["20261215/rec"] = FakeStream(b"RIFF")
    call = await _call(call_schedule_id=str(schedule.id))

    response = await client.get(f"/api/v1/calls/{call.id}/recording", headers=auth_headers)

    assert response.status_code == 200
    assert recordings["requests"] == [(app_id, "20261215/rec")]


@pytest.mark.asyncio
async def test_inbound_recording_comes_from_the_main_agent(client: AsyncClient, auth_headers: dict, recordings):
    recordings["streams"]["20261215/in"] = FakeStream(b"RIFF")
    call = await _call(call_type="inbound", direction="inbound", provider_call_id=None,
                       provider_conversation_id="20261215/in")

    response = await client.get(f"/api/v1/calls/{call.id}/recording", headers=auth_headers)

    assert response.status_code == 200
    assert recordings["requests"] == [("main-app", "20261215/in")]


@pytest.mark.asyncio
async def test_old_edesy_call_has_no_streamed_recording(client: AsyncClient, auth_headers: dict, recordings):
    """Old Edesy calls keep playing their stored recording_url in the frontend instead."""
    call = await _call(provider="edesy", provider_conversation_id="conv-old", recording_url="https://x/rec.mp3")

    response = await client.get(f"/api/v1/calls/{call.id}/recording", headers=auth_headers)

    assert response.status_code == 404
    assert recordings["requests"] == []


@pytest.mark.asyncio
async def test_unconnected_call_has_no_recording(client: AsyncClient, auth_headers: dict, recordings):
    call = await _call(call_status="no_answer", provider_conversation_id=None)

    response = await client.get(f"/api/v1/calls/{call.id}/recording", headers=auth_headers)

    assert response.status_code == 404
    assert recordings["requests"] == []


@pytest.mark.asyncio
async def test_recording_missing_at_sarvam_is_404(client: AsyncClient, auth_headers: dict, recordings):
    call = await _call()

    response = await client.get(f"/api/v1/calls/{call.id}/recording", headers=auth_headers)

    assert response.status_code == 404
    assert response.json() == {"detail": "No recording available for this call"}


@pytest.mark.asyncio
async def test_unknown_call_is_404(client: AsyncClient, auth_headers: dict, recordings):
    response = await client.get("/api/v1/calls/6a0000000000000000000000/recording", headers=auth_headers)
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_recording_requires_admin_login(client: AsyncClient, recordings):
    call = await _call()
    recordings["streams"]["20261215/rec"] = FakeStream(b"RIFF")

    response = await client.get(f"/api/v1/calls/{call.id}/recording")

    assert response.status_code == 401
    assert recordings["requests"] == []


@pytest.mark.asyncio
async def test_call_api_returns_the_provider_fields(client: AsyncClient, auth_headers: dict):
    call = await _call()

    body = (await client.get(f"/api/v1/calls/{call.id}", headers=auth_headers)).json()

    assert body["provider"] == "sarvam"
    assert body["provider_call_id"] == "attempt-rec"
    assert body["provider_conversation_id"] == "20261215/rec"
    assert "edesy_call_id" not in body


@pytest.mark.parametrize("method", ["get", "patch"])
@pytest.mark.asyncio
async def test_old_voice_agent_settings_endpoints_are_removed(client: AsyncClient, auth_headers: dict, method: str):
    response = await getattr(client, method)("/api/v1/voice-agent", headers=auth_headers)
    assert response.status_code == 404
