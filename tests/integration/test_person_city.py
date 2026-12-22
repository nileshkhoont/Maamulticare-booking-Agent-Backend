"""Tests for capturing, updating, searching, and exposing Person.address.city across flows."""

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.core.exceptions import EdesyIntegrationError
from app.core.web_enquiry_auth import compute_signature
from app.integrations.edesy.prompts.call_variables import (
    build_call_variables,
    build_web_enquiry_call_variables,
)
from app.integrations.edesy.schemas import EdesyCallDetail
from app.models.business_config import BusinessConfig
from app.models.call import Call
from app.models.person import Address, Person
from app.models.web_enquiry import WebEnquiry
from app.workers.tasks import recording_backfill_task

TOOL_HEADERS = {"X-Tool-Secret": settings.agent_tool_secret}


def _next_monday_9am() -> str:
    now = datetime.now(UTC)
    days_ahead = (0 - now.weekday()) % 7 or 7
    dt = (now + timedelta(days=days_ahead)).replace(hour=9, minute=0, second=0, microsecond=0)
    return dt.isoformat()


def _next_monday_10am() -> str:
    now = datetime.now(UTC)
    days_ahead = (0 - now.weekday()) % 7 or 7
    dt = (now + timedelta(days=days_ahead)).replace(hour=10, minute=0, second=0, microsecond=0)
    return dt.isoformat()


@pytest.mark.asyncio
async def test_agent_tools_save_update_and_expose_city(
    client: AsyncClient, auth_headers: dict, business_config: BusinessConfig
):
    booked = await client.post(
        "/api/v1/agent-tools/book-appointment",
        json={
            "phone_number": "+919876543211",
            "requested_datetime": _next_monday_9am(),
            "full_name": "Kiran Patel",
            "city": "Ahmedabad",
        },
        headers=TOOL_HEADERS,
    )
    assert booked.status_code == 200
    assert booked.json()["success"] is True
    apt_id = booked.json()["data"]["appointment_id"]

    identified = await client.post(
        "/api/v1/agent-tools/identify-person",
        json={"phone_number": "+919876543211"},
        headers=TOOL_HEADERS,
    )
    assert identified.json()["data"]["city"] == "Ahmedabad"

    # Unresolved placeholders / "none" must never overwrite the saved city.
    rescheduled = await client.post(
        "/api/v1/agent-tools/reschedule-appointment",
        json={
            "phone_number": "+919876543211",
            "appointment_id": apt_id,
            "new_appointment_datetime": _next_monday_10am(),
            "city": "{{city}}",
        },
        headers=TOOL_HEADERS,
    )
    assert rescheduled.json()["success"] is True
    new_apt_id = rescheduled.json()["data"]["appointment_id"]

    person = await Person.find_one(Person.phone_number == "+919876543211")
    assert person is not None
    assert person.address is not None
    assert person.address.city == "Ahmedabad"

    # Explicit new city via callback updates Person.address.city.
    cb = await client.post(
        "/api/v1/agent-tools/log-callback-request",
        json={"phone_number": "+919876543211", "minutes_from_now": 10, "city": "Surat"},
        headers=TOOL_HEADERS,
    )
    assert cb.json()["success"] is True

    apts = await client.get(
        "/api/v1/appointments", params={"q": "Surat"}, headers=auth_headers
    )
    assert apts.status_code == 200
    assert apts.json()["total"] >= 1
    assert apts.json()["items"][0]["person_city"] == "Surat"

    detail = await client.get(f"/api/v1/appointments/{new_apt_id}", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["person_city"] == "Surat"

    schedules = await client.get(
        "/api/v1/call-schedules", params={"q": "Surat"}, headers=auth_headers
    )
    assert schedules.status_code == 200
    assert schedules.json()["total"] == 1
    assert schedules.json()["items"][0]["person_city"] == "Surat"


@pytest.mark.asyncio
async def test_call_ended_non_booking_extracts_city_from_data_and_summary(
    client: AsyncClient, auth_headers: dict
):
    payload_summary = {
        "event": "call.ended",
        "timestamp": datetime.now(UTC).isoformat(),
        "call": {
            "id": "conv-1",
            "callSid": "sid-city-summary",
            "direction": "inbound",
            "from": "+919876500001",
            "to": "",
            "duration": 25,
            "turnCount": 3,
        },
        "outcome": {"status": "completed", "disposition": "SUCCESS", "endReason": "USER_REQUEST"},
        "data": {},
        "call_summary": "outcome: info_only\ncity: Rajkot\nlanguage: gujarati",
        "transcript": [
            {"speaker": "agent", "text": "Tame haal kya thi vaat karo chho?"},
            {"speaker": "user", "text": "Rajkot"},
        ],
    }
    res1 = await client.post(
        "/api/v1/webhooks/edesy",
        content=json.dumps(payload_summary).encode(),
        headers={
            "Authorization": f"Bearer {settings.edesy_webhook_secret}",
            "Content-Type": "application/json",
        },
    )
    assert res1.status_code == 200

    calls1 = await client.get("/api/v1/calls", params={"q": "Rajkot"}, headers=auth_headers)
    assert calls1.status_code == 200
    assert calls1.json()["total"] == 1
    assert calls1.json()["items"][0]["person_city"] == "Rajkot"

    # Edesy Data Fields (`data.city`) overrides when caller updates their city on a later call.
    payload_data = {
        "event": "call.ended",
        "timestamp": datetime.now(UTC).isoformat(),
        "call": {
            "id": "conv-2",
            "callSid": "sid-city-data",
            "direction": "inbound",
            "from": "+919876500001",
            "to": "",
            "duration": 20,
            "turnCount": 2,
        },
        "outcome": {"status": "completed", "disposition": "SUCCESS", "endReason": "USER_REQUEST"},
        "data": {"city": "Vadodara"},
        "transcript": [{"speaker": "user", "text": "Vadodara"}],
    }
    res2 = await client.post(
        "/api/v1/webhooks/edesy",
        content=json.dumps(payload_data).encode(),
        headers={
            "Authorization": f"Bearer {settings.edesy_webhook_secret}",
            "Content-Type": "application/json",
        },
    )
    assert res2.status_code == 200

    calls2 = await client.get("/api/v1/calls", params={"q": "Vadodara"}, headers=auth_headers)
    assert calls2.status_code == 200
    assert calls2.json()["total"] == 2
    assert all(item["person_city"] == "Vadodara" for item in calls2.json()["items"])


@pytest.mark.asyncio
async def test_web_enquiry_saves_and_updates_person_city_and_search(
    client: AsyncClient, auth_headers: dict, monkeypatch
):
    secret = "s" * 48
    monkeypatch.setattr(settings, "web_enquiry_signing_secret", secret)
    monkeypatch.setattr(settings, "web_enquiry_signing_secret_previous", None)

    async def submit_form(location: str):
        body = {
            "request_id": uuid.uuid4().hex,
            "form_type": "contact",
            "source_page": "/contact-us/",
            "full_name": "Neha Shah",
            "phone_number": "+919876500002",
            "location": location,
            "consent": True,
        }
        raw = json.dumps(body).encode()
        ts = str(int(time.time()))
        return await client.post(
            "/api/v1/public/web-enquiries",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Web-Timestamp": ts,
                "X-Web-Signature": compute_signature(secret, ts, raw),
            },
        )

    assert (await submit_form("Gandhinagar")).status_code == 201
    assert (await submit_form("Bhavnagar")).status_code == 201

    person = await Person.find_one(Person.phone_number == "+919876500002")
    assert person is not None and person.address is not None
    assert person.address.city == "Bhavnagar"

    enquiries = await client.get(
        "/api/v1/web-enquiries", params={"q": "Bhavnagar"}, headers=auth_headers
    )
    assert enquiries.status_code == 200
    assert enquiries.json()["total"] == 2
    assert enquiries.json()["items"][0]["person_city"] == "Bhavnagar"


def test_build_call_variables_includes_person_city():
    person = Person(phone_number="+919876500003", full_name="Test", address=Address(city="Jamnagar"))
    vars_main = build_call_variables(person, [])
    assert vars_main["person_city"] == "Jamnagar"

    enquiry = WebEnquiry(
        reference="WEB-ABC123",
        request_id="req-1234567890123456",
        form_type="contact",
        full_name="Test",
        phone_number="+919876500003",
        consent_at=datetime.now(UTC),
        person_id="p1",
        person_created=False,
        call_decision="scheduled",
    )
    vars_web = build_web_enquiry_call_variables(person, [], enquiry=enquiry)
    assert vars_web["person_city"] == "Jamnagar"


@pytest.mark.asyncio
async def test_call_ended_extracts_city_from_webhook_extraction_field(
    client: AsyncClient, auth_headers: dict
):
    payload = {
        "event": "call.ended",
        "timestamp": datetime.now(UTC).isoformat(),
        "call": {
            "id": "conv-extract-1",
            "callSid": "sid-extract-1",
            "direction": "outbound",
            "from": "",
            "to": "+919876500004",
            "duration": 69,
            "turnCount": 5,
        },
        "outcome": {"status": "completed", "disposition": "QUALIFIED", "endReason": "SUCCESS"},
        "data": {},
        "extraction": {"city": "Ahmedabad"},
        "call_summary": "Caller asked about clinic expertise. language: gujarati",
    }
    person = Person(phone_number="+919876500004", full_name="Dhaval Test")
    await person.insert()

    from app.core.constants import CallPurpose, CallScheduleStatus, RequestedBy
    from app.models.call_schedule import CallSchedule

    sched = CallSchedule(
        person_id=str(person.id),
        scheduled_at=datetime.now(UTC),
        call_purpose=CallPurpose.admin_scheduled,
        requested_by=RequestedBy.admin,
        status=CallScheduleStatus.in_progress,
        edesy_call_id="sid-extract-1",
        edesy_conversation_id="conv-extract-1",
    )
    await sched.insert()

    res = await client.post(
        "/api/v1/webhooks/edesy",
        content=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {settings.edesy_webhook_secret}",
            "Content-Type": "application/json",
        },
    )
    assert res.status_code == 200

    calls = await client.get("/api/v1/calls", params={"q": "Ahmedabad"}, headers=auth_headers)
    assert calls.status_code == 200
    assert calls.json()["total"] == 1
    assert calls.json()["items"][0]["person_city"] == "Ahmedabad"


@pytest.mark.asyncio
async def test_call_ended_falls_back_to_edesy_get_call_extraction_and_handles_errors(
    client: AsyncClient, auth_headers: dict
):
    payload = {
        "event": "call.ended",
        "timestamp": datetime.now(UTC).isoformat(),
        "call": {
            "id": "conv-get-detail-1",
            "callSid": "sid-get-detail-1",
            "direction": "inbound",
            "from": "+919876500005",
            "to": "",
            "duration": 45,
            "turnCount": 4,
        },
        "outcome": {"status": "completed", "disposition": "SUCCESS", "endReason": "USER_REQUEST"},
        "data": {},
        "call_summary": "Caller asked about consultation fees. language: gujarati",
        "transcript": [{"speaker": "user", "text": "Hu Ahmedabad thi vaat karu chhu"}],
    }
    detail = EdesyCallDetail(
        conversationId="conv-get-detail-1",
        callSid="sid-get-detail-1",
        status="completed",
        answered=True,
        extraction={"city": "Ahmedabad"},
    )
    with (
        patch("app.services.call_service.edesy_client.list_calls", AsyncMock(return_value=[])),
        patch("app.services.call_service.edesy_client.get_call", AsyncMock(return_value=detail)),
    ):
        res = await client.post(
            "/api/v1/webhooks/edesy",
            content=json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {settings.edesy_webhook_secret}",
                "Content-Type": "application/json",
            },
        )
    assert res.status_code == 200

    calls = await client.get("/api/v1/calls", params={"q": "Ahmedabad"}, headers=auth_headers)
    assert calls.status_code == 200
    assert calls.json()["total"] == 1
    assert calls.json()["items"][0]["person_city"] == "Ahmedabad"

    # Edesy lookup failure must never break webhook ingestion.
    err_payload = {
        "event": "call.ended",
        "timestamp": datetime.now(UTC).isoformat(),
        "call": {
            "id": "conv-err-1",
            "callSid": "sid-err-1",
            "direction": "inbound",
            "from": "+919876500006",
            "to": "",
            "duration": 30,
            "turnCount": 2,
        },
        "outcome": {"status": "completed", "disposition": "SUCCESS", "endReason": "USER_REQUEST"},
        "transcript": [{"speaker": "user", "text": "Hello"}],
    }
    with (
        patch("app.services.call_service.edesy_client.list_calls", AsyncMock(return_value=[])),
        patch(
            "app.services.call_service.edesy_client.get_call",
            AsyncMock(side_effect=EdesyIntegrationError("timeout")),
        ),
    ):
        err_res = await client.post(
            "/api/v1/webhooks/edesy",
            content=json.dumps(err_payload).encode(),
            headers={
                "Authorization": f"Bearer {settings.edesy_webhook_secret}",
                "Content-Type": "application/json",
            },
        )
    assert err_res.status_code == 200


@pytest.mark.asyncio
async def test_delayed_extraction_backfill_fills_recent_call_and_skips_old_calls():
    recent_person = Person(phone_number="+919876500007", full_name="Recent Caller")
    await recent_person.insert()
    old_person = Person(phone_number="+919876500008", full_name="Old Caller")
    await old_person.insert()

    recent_call = Call(
        person_id=str(recent_person.id),
        call_type="inbound",
        direction="inbound",
        call_status="answered",
        edesy_call_id="sid-recent",
        edesy_conversation_id="conv-recent",
    )
    await recent_call.insert()

    old_call = Call(
        person_id=str(old_person.id),
        call_type="inbound",
        direction="inbound",
        call_status="answered",
        edesy_call_id="sid-old",
        edesy_conversation_id="conv-old",
    )
    await old_call.insert()
    old_call.created_at = datetime.now(UTC) - timedelta(hours=1)
    await old_call.save()

    get_call = AsyncMock(
        return_value=EdesyCallDetail(
            conversationId="conv-recent",
            status="completed",
            extraction={"city": "Surat"},
        )
    )
    with patch("app.workers.tasks.recording_backfill_task.edesy_client.get_call", get_call):
        filled = await recording_backfill_task.fill_missing_extracted_cities()

    assert filled == 1
    get_call.assert_awaited_once_with("conv-recent")
    assert (await Person.get(recent_person.id)).address.city == "Surat"
    assert (await Person.get(old_person.id)).address is None


@pytest.mark.asyncio
async def test_delayed_extraction_updates_existing_city_once_and_respects_newer_calls(
    client: AsyncClient,
):
    person = Person(
        phone_number="+919876500009",
        full_name="Dhaval",
        address=Address(city="Bhes"),
    )
    await person.insert()

    # Call #1: webhook omits extraction and call_summary carries a stale/misheard city ("Bhes");
    # immediate get_call also sees extraction=None.
    payload = {
        "event": "call.ended",
        "timestamp": datetime.now(UTC).isoformat(),
        "call": {
            "id": "conv-correct-1",
            "callSid": "sid-correct-1",
            "direction": "inbound",
            "from": "+919876500009",
            "to": "",
            "duration": 126,
            "turnCount": 11,
        },
        "outcome": {"status": "completed", "disposition": "NOT_INTERESTED", "endReason": "USER_REQUEST"},
        "data": {},
        "call_summary": "No new appointment booked. language: gujarati, city: Bhes",
        "transcript": [{"speaker": "user", "text": "Bhesathan"}],
    }
    with (
        patch("app.services.call_service.edesy_client.list_calls", AsyncMock(return_value=[])),
        patch(
            "app.services.call_service.edesy_client.get_call",
            AsyncMock(return_value=EdesyCallDetail(conversationId="conv-correct-1", extraction=None)),
        ),
    ):
        res = await client.post(
            "/api/v1/webhooks/edesy",
            content=json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {settings.edesy_webhook_secret}",
                "Content-Type": "application/json",
            },
        )
    assert res.status_code == 200
    assert (await Person.get(person.id)).address.city == "Bhes"
    call_doc = await Call.find_one(Call.edesy_call_id == "sid-correct-1")
    assert call_doc is not None and call_doc.city_extraction_synced is False

    # Later sweep: Edesy Post-Call Extraction now holds "Bhesathan" -> updates even though "Bhes" was set.
    get_call = AsyncMock(
        return_value=EdesyCallDetail(
            conversationId="conv-correct-1",
            status="completed",
            extraction={"city": "Bhesathan"},
        )
    )
    with patch("app.workers.tasks.recording_backfill_task.edesy_client.get_call", get_call):
        assert await recording_backfill_task.fill_missing_extracted_cities() == 1
        # Second sweep must NOT re-call get_call once synced.
        assert await recording_backfill_task.fill_missing_extracted_cities() == 0

    get_call.assert_awaited_once_with("conv-correct-1")
    assert (await Person.get(person.id)).address.city == "Bhesathan"
    assert (await Call.get(call_doc.id)).city_extraction_synced is True
