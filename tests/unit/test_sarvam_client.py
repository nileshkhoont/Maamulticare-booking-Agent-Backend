"""SarvamClient against a mocked HTTP transport — no request ever leaves the machine.

Pins the Instant Outbound request shape and plan D11: a call placement is sent exactly once and
is never retried; a failure is "not placed" (SarvamIntegrationError) only when Sarvam certainly
didn't place it, otherwise "maybe placed" (SarvamPlacementUncertainError).
"""

import json
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest

from app.core.config import settings
from app.core.exceptions import SarvamIntegrationError, SarvamPlacementUncertainError
from app.integrations.sarvam import client as client_module
from app.integrations.sarvam.client import SarvamClient

_RealAsyncClient = httpx.AsyncClient


class Recorder:
    """Answers each request with the next queued response (or raises the queued exception)."""

    def __init__(self, *responses):
        self.queue = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def transport(monkeypatch):
    """Routes every httpx.AsyncClient the Sarvam client opens through a Recorder."""
    holder: dict[str, Recorder] = {}

    def install(*responses) -> Recorder:
        recorder = Recorder(*responses)
        holder["r"] = recorder
        return recorder

    def make_client(**kwargs):
        return _RealAsyncClient(transport=httpx.MockTransport(lambda req: holder["r"](req)), **kwargs)

    monkeypatch.setattr(client_module.httpx, "AsyncClient", make_client)
    monkeypatch.setattr(client_module, "BASE_BACKOFF_SECONDS", 0)
    monkeypatch.setattr(settings, "sarvam_base_url", "https://sarvam.test/api/")
    return install


def _place_kwargs(**overrides):
    kwargs = dict(
        app_id="main-app",
        app_version=3,
        phone_number="+919510211376",
        agent_variables={"person_name": "Asha", "call_ref": "sched-1"},
        webhook_url="https://backend.test/api/v1/webhooks/sarvam/outbound?s=sched-1&t=tok",
        webhook_metadata={"call_schedule_id": "sched-1", "attempt_number": 1},
    )
    kwargs.update(overrides)
    return kwargs


# --- place_outbound_call ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_place_call_sends_the_documented_request_and_returns_the_attempt_id(transport):
    recorder = transport(httpx.Response(200, json={"attempt_id": "att-123"}))

    attempt_id = await SarvamClient().place_outbound_call(**_place_kwargs())

    assert attempt_id == "att-123"
    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert request.method == "POST"
    assert str(request.url) == (
        f"https://sarvam.test/api/outbounds/v1/orgs/{settings.sarvam_org_id}"
        f"/workspaces/{settings.sarvam_workspace_id}/outbounds"
    )
    assert request.headers["X-API-Key"] == settings.sarvam_api_key
    assert json.loads(request.content) == {
        "app_config": {
            "app_id": "main-app",
            "app_version": 3,
            "connection_config": {
                "connection_id": settings.sarvam_connection_id,
                "agent_phone_number": settings.sarvam_agent_phone_number,
            },
            "agent_variables": {"person_name": "Asha", "call_ref": "sched-1"},
        },
        "user_config": {"user_phone_number": "+919510211376"},
        "webhook_config": {
            "url": "https://backend.test/api/v1/webhooks/sarvam/outbound?s=sched-1&t=tok",
            "metadata": {"call_schedule_id": "sched-1", "attempt_number": 1},
        },
    }


@pytest.mark.asyncio
async def test_place_call_rejected_with_4xx_is_not_placed_and_not_retried(transport):
    recorder = transport(httpx.Response(422, json={"detail": "bad phone"}))

    with pytest.raises(SarvamIntegrationError) as info:
        await SarvamClient().place_outbound_call(**_place_kwargs())

    assert not isinstance(info.value, SarvamPlacementUncertainError)
    assert len(recorder.requests) == 1


@pytest.mark.parametrize("status", [500, 502, 503, 504])
@pytest.mark.asyncio
async def test_place_call_5xx_is_uncertain_and_never_retried(transport, status):
    recorder = transport(httpx.Response(status, text="upstream error"))

    with pytest.raises(SarvamPlacementUncertainError):
        await SarvamClient().place_outbound_call(**_place_kwargs())

    assert len(recorder.requests) == 1


@pytest.mark.asyncio
async def test_place_call_timeout_after_sending_is_uncertain_and_never_retried(transport):
    recorder = transport(httpx.ReadTimeout("no answer"))

    with pytest.raises(SarvamPlacementUncertainError):
        await SarvamClient().place_outbound_call(**_place_kwargs())

    assert len(recorder.requests) == 1


@pytest.mark.parametrize("error", [httpx.ConnectError("refused"), httpx.ConnectTimeout("no route")])
@pytest.mark.asyncio
async def test_place_call_that_never_reached_sarvam_is_not_placed(transport, error):
    recorder = transport(error)

    with pytest.raises(SarvamIntegrationError) as info:
        await SarvamClient().place_outbound_call(**_place_kwargs())

    assert not isinstance(info.value, SarvamPlacementUncertainError)
    assert len(recorder.requests) == 1


@pytest.mark.asyncio
async def test_place_call_accepted_with_unreadable_body_is_uncertain(transport):
    transport(httpx.Response(200, text="<html>ok</html>"))

    with pytest.raises(SarvamPlacementUncertainError):
        await SarvamClient().place_outbound_call(**_place_kwargs())


@pytest.mark.parametrize("missing", ["sarvam_connection_id", "sarvam_agent_phone_number", "sarvam_api_key"])
@pytest.mark.asyncio
async def test_place_call_without_configuration_sends_nothing(transport, monkeypatch, missing):
    recorder = transport()
    monkeypatch.setattr(settings, missing, None)

    with pytest.raises(SarvamIntegrationError) as info:
        await SarvamClient().place_outbound_call(**_place_kwargs())

    assert not isinstance(info.value, SarvamPlacementUncertainError)
    assert recorder.requests == []


# --- Reads ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_attempt_filters_by_attempt_id_with_offset_datetimes(transport):
    recorder = transport(
        httpx.Response(
            200,
            json={
                "items": [
                    {
                        "attempt_id": "att-9",
                        "interaction_id": "20261215/abc",
                        "connectivity_status": "connected",
                        "duration_in_seconds": 42,
                        "end_datetime": "2026-12-15T06:01:00",
                        "agent_variables": {"disposition": "SUCCESS"},
                    }
                ]
            },
        )
    )
    ist = timezone(timedelta(hours=5, minutes=30))
    start = datetime(2026, 12, 15, 11, 0, tzinfo=ist)
    end = datetime(2026, 12, 15, 6, 30)  # naive = UTC

    attempt = await SarvamClient().get_attempt("main-app", "att-9", start, end)

    assert attempt.interaction_id == "20261215/abc"
    assert attempt.agent_variables == {"disposition": "SUCCESS"}
    request = recorder.requests[0]
    assert request.url.path == (
        f"/api/analytics/v1/{settings.sarvam_org_id}/{settings.sarvam_workspace_id}/main-app/attempts"
    )
    params = request.url.params
    assert params["start_datetime"] == "2026-12-15T05:30:00+00:00"
    assert params["end_datetime"] == "2026-12-15T06:30:00+00:00"
    assert json.loads(params["filter_conditions"]) == [
        {"field": "attempt_id", "operator": "equals", "value": "att-9"}
    ]


@pytest.mark.asyncio
async def test_get_attempt_returns_none_when_not_listed(transport):
    transport(httpx.Response(200, json={"items": []}))
    now = datetime.now(UTC)
    assert await SarvamClient().get_attempt("main-app", "att-x", now - timedelta(hours=1), now) is None


@pytest.mark.asyncio
async def test_reads_are_retried_on_503_then_succeed(transport):
    recorder = transport(
        httpx.Response(503),
        httpx.Response(429),
        httpx.Response(200, json={"messages": [{"turn_id": 1, "role": "assistant", "content": "નમસ્તે"}]}),
    )

    messages = await SarvamClient().get_transcript("main-app", "20261215/abc")

    assert [m.content for m in messages] == ["નમસ્તે"]
    assert len(recorder.requests) == 3
    # The interaction id's "/" is kept as a path separator, as Sarvam's ids contain one.
    assert recorder.requests[0].url.path.endswith("/main-app/transcripts/20261215/abc")


@pytest.mark.asyncio
async def test_reads_give_up_after_the_retry_limit(transport):
    recorder = transport(*[httpx.Response(503) for _ in range(client_module.MAX_READ_RETRIES + 1)])

    with pytest.raises(SarvamIntegrationError):
        await SarvamClient().get_transcript("main-app", "20261215/abc")

    assert len(recorder.requests) == client_module.MAX_READ_RETRIES + 1


@pytest.mark.asyncio
async def test_read_rejected_with_400_is_not_retried(transport):
    recorder = transport(httpx.Response(400, json={"detail": "bad filter"}))
    now = datetime.now(UTC)

    with pytest.raises(SarvamIntegrationError):
        await SarvamClient().list_attempts("main-app", now - timedelta(hours=1), now)

    assert len(recorder.requests) == 1


@pytest.mark.asyncio
async def test_unknown_transcript_is_an_empty_list(transport):
    transport(httpx.Response(404))
    assert await SarvamClient().get_transcript("main-app", "20261215/missing") == []


@pytest.mark.asyncio
async def test_open_recording_streams_the_audio(transport):
    recorder = transport(httpx.Response(200, content=b"RIFF....WAVE", headers={"content-type": "audio/wav"}))

    stream = await SarvamClient().open_recording("main-app", "20261215/abc")
    try:
        body = b"".join([chunk async for chunk in stream.chunks()])
    finally:
        await stream.aclose()

    assert body == b"RIFF....WAVE"
    assert stream.media_type == "audio/wav"
    assert recorder.requests[0].url.path.endswith("/main-app/recordings/20261215/abc")
    assert recorder.requests[0].headers["X-API-Key"] == settings.sarvam_api_key


@pytest.mark.asyncio
async def test_open_recording_without_a_recording_is_none(transport):
    transport(httpx.Response(404))
    assert await SarvamClient().open_recording("main-app", "20261215/none") is None


@pytest.mark.asyncio
async def test_open_recording_error_raises(transport):
    transport(httpx.Response(500))
    with pytest.raises(SarvamIntegrationError):
        await SarvamClient().open_recording("main-app", "20261215/abc")
