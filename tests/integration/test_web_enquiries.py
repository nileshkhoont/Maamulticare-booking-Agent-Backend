"""Website form -> backend integration (POST /api/v1/public/web-enquiries) and the admin views."""

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.core.web_enquiry_auth import compute_signature
from app.integrations.edesy.schemas import EdesyPlaceCallResponse
from app.models.appointment import Appointment
from app.models.call_schedule import CallSchedule
from app.models.person import Person
from app.models.web_enquiry import WebEnquiry
from app.workers.tasks.outbound_call_task import dispatch_due_calls_once

SECRET = "s" * 48
URL = "/api/v1/public/web-enquiries"
PLACE_CALL = "app.workers.tasks.outbound_call_task.edesy_client.place_call"
TOOL_HEADERS = {"X-Tool-Secret": settings.agent_tool_secret}


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(settings, "web_enquiry_signing_secret", SECRET)
    monkeypatch.setattr(settings, "web_enquiry_signing_secret_previous", None)


def _body(**overrides) -> dict:
    body = {
        "request_id": uuid.uuid4().hex,
        "form_type": "contact",
        "source_page": "/contact-us/",
        "full_name": "Asha Patel",
        "phone_number": "+919876543210",
        "consent": True,
    }
    body.update(overrides)
    return body


async def _post(client: AsyncClient, body: dict, secret: str = SECRET, timestamp: int | None = None):
    raw = json.dumps(body).encode()
    ts = str(timestamp if timestamp is not None else int(time.time()))
    return await client.post(
        URL,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Web-Timestamp": ts,
            "X-Web-Signature": compute_signature(secret, ts, raw),
        },
    )


# --- Security ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unsigned_or_wrongly_signed_requests_are_rejected(client: AsyncClient):
    raw = json.dumps(_body()).encode()
    unsigned = await client.post(URL, content=raw, headers={"Content-Type": "application/json"})
    assert unsigned.status_code == 401

    wrong_secret = await _post(client, _body(), secret="x" * 48)
    assert wrong_secret.status_code == 401

    # Body changed after signing.
    ts = str(int(time.time()))
    tampered = await client.post(
        URL,
        content=json.dumps(_body(full_name="Someone Else")).encode(),
        headers={"X-Web-Timestamp": ts, "X-Web-Signature": compute_signature(SECRET, ts, raw)},
    )
    assert tampered.status_code == 401
    assert await WebEnquiry.count() == 0


@pytest.mark.asyncio
async def test_old_timestamp_is_rejected(client: AsyncClient):
    response = await _post(client, _body(), timestamp=int(time.time()) - 3600)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_endpoint_disabled_without_secret(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "web_enquiry_signing_secret", None)
    response = await _post(client, _body())
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_previous_secret_still_accepted_during_rotation(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "web_enquiry_signing_secret", "n" * 48)
    monkeypatch.setattr(settings, "web_enquiry_signing_secret_previous", SECRET)
    response = await _post(client, _body())
    assert response.status_code == 201


@pytest.mark.asyncio
async def test_response_contains_only_a_reference(client: AsyncClient):
    response = await _post(client, _body())
    assert response.status_code == 201
    # No person data ever; the upload pass fields are empty when no files were announced.
    assert response.json() == {
        "success": True,
        "reference": response.json()["reference"],
        "upload_ticket": None,
        "upload_expires_at": None,
    }
    assert response.json()["reference"].startswith("WEB-")


@pytest.mark.asyncio
async def test_admin_jwt_cannot_be_replaced_by_signature(client: AsyncClient):
    """The website's signed request must not open any admin route."""
    response = await client.get("/api/v1/web-enquiries")
    assert response.status_code == 401


# --- Saving, person and call --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_number_creates_person_enquiry_and_call_in_5_minutes(client: AsyncClient):
    before = datetime.now(UTC)
    response = await _post(client, _body(email="Asha@Example.com", topic="Knee pain", centre="ahmedabad"))
    assert response.status_code == 201

    person = await Person.find_one(Person.phone_number == "+919876543210")
    assert person.full_name == "Asha Patel"
    assert person.email == "asha@example.com"

    enquiry = await WebEnquiry.find_one(WebEnquiry.reference == response.json()["reference"])
    assert enquiry.person_id == str(person.id)
    assert enquiry.person_created is True
    assert enquiry.call_decision == "scheduled"
    assert enquiry.topic == "Knee pain"
    assert enquiry.consents == {"consent": True}

    schedule = await CallSchedule.get(enquiry.call_schedule_id)
    assert schedule.call_purpose == "web_enquiry"
    assert schedule.requested_by == "system"
    assert schedule.status == "pending"
    delay = schedule.scheduled_at - before
    assert timedelta(minutes=4, seconds=50) <= delay <= timedelta(minutes=5, seconds=10)


@pytest.mark.asyncio
async def test_existing_person_is_never_changed(client: AsyncClient):
    person = Person(full_name="Original Name", phone_number="+919876543210", email="old@example.com")
    await person.insert()

    response = await _post(client, _body(full_name="Different Name", email="new@example.com"))
    assert response.status_code == 201

    refreshed = await Person.get(person.id)
    assert refreshed.full_name == "Original Name"
    assert refreshed.email == "old@example.com"
    assert await Person.count() == 1

    enquiry = await WebEnquiry.find_one()
    assert enquiry.person_id == str(person.id)
    assert enquiry.person_created is False
    assert enquiry.full_name == "Different Name"  # what the form said is kept on the enquiry itself


@pytest.mark.asyncio
async def test_number_written_without_country_code_matches_existing_person(client: AsyncClient):
    person = Person(full_name="Harsh", phone_number="+917600181441")
    await person.insert()
    await _post(client, _body(phone_number="+91 76001 81441"))
    assert await Person.count() == 1


@pytest.mark.asyncio
async def test_replayed_request_saves_nothing_new(client: AsyncClient):
    body = _body()
    first = await _post(client, body)
    second = await _post(client, body)
    assert first.json()["reference"] == second.json()["reference"]
    assert await WebEnquiry.count() == 1
    assert await CallSchedule.count() == 1


@pytest.mark.asyncio
async def test_second_form_reuses_the_pending_web_call(client: AsyncClient):
    await _post(client, _body())
    second = await _post(client, _body(form_type="report_upload", notes="MRI ready", files_expected=1))
    assert second.status_code == 201
    assert await CallSchedule.count() == 1
    enquiry = await WebEnquiry.find_one(WebEnquiry.reference == second.json()["reference"])
    assert enquiry.call_decision == "existing_pending_call"


@pytest.mark.asyncio
async def test_international_number_is_saved_without_a_call(client: AsyncClient):
    response = await _post(
        client,
        _body(
            form_type="international_enquiry",
            phone_number="+447700900123",
            country="United Kingdom",
            consent=None,
            consent_data=True,
            consent_emergency=True,
            red_flags=["weakness"],
        ),
    )
    assert response.status_code == 201
    enquiry = await WebEnquiry.find_one()
    assert enquiry.call_decision == "international_number"
    assert enquiry.call_schedule_id is None
    assert await CallSchedule.count() == 0


@pytest.mark.asyncio
async def test_international_form_with_indian_number_is_called(client: AsyncClient):
    await _post(
        client,
        _body(form_type="international_enquiry", consent=None, consent_data=True, consent_emergency=True),
    )
    assert await CallSchedule.count() == 1


# --- Validation ---------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phone",
    ["+915876543210", "+9198765432", "+44770090012", "9876543210", "+91987654321O"],
)
async def test_non_international_forms_only_accept_indian_mobiles(client: AsyncClient, phone: str):
    response = await _post(client, _body(phone_number=phone))
    assert response.status_code == 422
    assert phone not in response.text  # submitted values are never echoed back


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"consent": None},
        {"consent": False},
        {"full_name": "A"},
        {"full_name": "Asha123"},
        {"email": "not-an-email"},
        {"centre": "mumbai"},
        {"age": 0},
        {"preferred_date1": "2001-01-01"},
        {"unexpected_field": "x"},
        {"red_flags": ["made-up"]},
    ],
)
async def test_invalid_fields_are_rejected(client: AsyncClient, overrides: dict):
    response = await _post(client, _body(**overrides))
    assert response.status_code == 422
    assert await WebEnquiry.count() == 0


@pytest.mark.asyncio
async def test_only_name_phone_and_consent_are_required(client: AsyncClient):
    for index, (form, consents) in enumerate(
        (
            ("contact", {"consent": True}),
            ("report_upload", {"consent": True, "files_expected": 1}),
            ("teleconsult_booking", {"consent_tele": True, "consent_data": True}),
            ("international_enquiry", {"consent_data": True, "consent_emergency": True}),
        )
    ):
        body = {
            "request_id": uuid.uuid4().hex,
            "form_type": form,
            "full_name": "ભાવેશ પટેલ",  # Gujarati script with vowel signs is a valid name
            "phone_number": f"+91987654321{index}",
            **consents,
        }
        response = await _post(client, body)
        assert response.status_code == 201, (form, response.text)


@pytest.mark.asyncio
async def test_per_phone_daily_limit(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "web_enquiry_max_per_phone_per_day", 2)
    assert (await _post(client, _body())).status_code == 201
    assert (await _post(client, _body())).status_code == 201
    assert (await _post(client, _body())).status_code == 429


@pytest.mark.asyncio
async def test_per_ip_hourly_limit_without_storing_the_ip(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "web_enquiry_max_per_ip_per_hour", 1)
    assert (await _post(client, _body(client_ip="203.0.113.5"))).status_code == 201
    blocked = await _post(client, _body(client_ip="203.0.113.5", phone_number="+919811111111"))
    assert blocked.status_code == 429
    enquiry = await WebEnquiry.find_one()
    assert enquiry.ip_hash and "203.0.113.5" not in enquiry.ip_hash


# --- The call itself and the "web" labels -------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_sends_web_enquiry_variables(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "edesy_agent_id", "agent-main")
    monkeypatch.setattr(settings, "edesy_web_enquiry_agent_id", "agent-web-test")
    await _post(
        client,
        _body(
            topic="Knee pain",
            centre="ahmedabad",
            location="Ahmedabad, India",
            message="Pain since 3 months",
        ),
    )
    schedule = await CallSchedule.find_one()
    await schedule.set({CallSchedule.scheduled_at: datetime.now(UTC) - timedelta(seconds=1)})

    place_call = AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-web-1"))
    with patch(PLACE_CALL, place_call):
        assert await dispatch_due_calls_once() == 1

    assert place_call.call_args.kwargs["agent_id"] == "agent-web-test"
    variables = place_call.call_args.kwargs["variables"]
    assert variables["web_enquiry_topic"] == "Knee pain"
    assert variables["web_enquiry_form"] == "appointment request"
    assert variables["web_enquiry_form_type"] == "contact"
    assert variables["web_enquiry_intro"] == "Tame amaari website par Knee pain mate request mokli hati."
    assert variables["web_enquiry_location"] == "Ahmedabad, India"
    assert variables["web_enquiry_centre"] == "Ahmedabad — Maa MultiCare Hospital"
    assert variables["web_enquiry_message"] == "Pain since 3 months"
    assert variables["web_enquiry_country"] == ""
    assert variables["web_enquiry_red_flags"] == ""
    assert variables["web_enquiry_reports_submitted"] == "false"
    assert variables["has_active_appointment"] == "false"
    assert variables["upcoming_appointments_count"] == "0"
    assert variables["upcoming_appointments"] == "[]"
    assert variables["person_name"] == "Asha Patel"


@pytest.mark.asyncio
async def test_web_enquiry_call_skipped_when_web_agent_id_unset(client: AsyncClient, monkeypatch):
    """Web enquiry calls must NOT fall back to EDESY_AGENT_ID when EDESY_WEB_ENQUIRY_AGENT_ID is unset."""
    monkeypatch.setattr(settings, "edesy_agent_id", "agent-main")
    monkeypatch.setattr(settings, "edesy_web_enquiry_agent_id", None)
    await _post(client, _body(topic="Knee pain"))
    schedule = await CallSchedule.find_one()
    await schedule.set({CallSchedule.scheduled_at: datetime.now(UTC) - timedelta(seconds=1)})

    place_call = AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-never"))
    with patch(PLACE_CALL, place_call):
        assert await dispatch_due_calls_once() == 0

    place_call.assert_not_awaited()
    assert (await CallSchedule.get(schedule.id)).status == "pending"


@pytest.mark.asyncio
async def test_web_enquiry_variables_use_enquiry_name_and_appointment_context(
    client: AsyncClient, monkeypatch
):
    monkeypatch.setattr(settings, "edesy_web_enquiry_agent_id", "agent-web-test")
    person = Person(full_name="Old Name", phone_number="+919876543210")
    await person.insert()
    upcoming_dt = datetime.now(UTC) + timedelta(days=2)
    apt = Appointment(
        person_id=str(person.id),
        appointment_datetime=upcoming_dt,
        status="booked",
        booking_source="inbound_call",
    )
    await apt.insert()

    await _post(
        client,
        _body(
            form_type="teleconsult_booking",
            full_name="New Web Name",
            patient_type="domestic",
            problem="Low back pain",
            duration="6 months",
            reports_available="yes",
            preferred_date1=(datetime.now(UTC) + timedelta(days=3)).date().isoformat(),
            time_window="morning",
            consent=None,
            consent_tele=True,
            consent_data=True,
        ),
    )
    schedule = await CallSchedule.find_one()
    await schedule.set({CallSchedule.scheduled_at: datetime.now(UTC) - timedelta(seconds=1)})

    place_call = AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-web-ctx"))
    with patch(PLACE_CALL, place_call):
        assert await dispatch_due_calls_once() == 1

    variables = place_call.call_args.kwargs["variables"]
    assert variables["person_name"] == "New Web Name"
    assert variables["has_active_appointment"] == "true"
    assert variables["appointment_id"] == str(apt.id)
    assert variables["upcoming_appointments_count"] == "1"
    upcoming_list = json.loads(variables["upcoming_appointments"])
    assert upcoming_list[0]["appointment_id"] == str(apt.id)
    assert variables["web_enquiry_form_type"] == "teleconsult_booking"
    assert variables["web_enquiry_patient_type"] == "domestic"
    assert variables["web_enquiry_topic"] == "Low back pain"
    assert variables["web_enquiry_duration"] == "6 months"
    assert variables["web_enquiry_reports_available"] == "yes"
    assert variables["web_enquiry_time_window"] == "morning"
    assert variables["web_enquiry_country"] == ""


@pytest.mark.asyncio
async def test_non_web_calls_send_no_web_intro(client: AsyncClient, monkeypatch):
    """Admin-scheduled calls must keep their exact variables, so the prompt's {web_enquiry_intro}
    falls back to Edesy's empty default and Turn 1 stays unchanged."""
    monkeypatch.setattr(settings, "edesy_agent_id", "agent-test")
    person = Person(full_name="Asha", phone_number="+919800000009")
    await person.insert()
    await CallSchedule(
        person_id=str(person.id),
        scheduled_at=datetime.now(UTC) - timedelta(minutes=1),
        call_purpose="admin_scheduled",
        requested_by="admin",
        status="pending",
    ).insert()
    place_call = AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-admin-1"))
    with patch(PLACE_CALL, place_call):
        await dispatch_due_calls_once()
    assert not any(k.startswith("web_enquiry") for k in place_call.call_args.kwargs["variables"])


@pytest.mark.asyncio
async def test_general_enquiry_topic_is_left_empty(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "edesy_web_enquiry_agent_id", "agent-web-test")
    await _post(client, _body(topic="General enquiry"))
    schedule = await CallSchedule.find_one()
    await schedule.set({CallSchedule.scheduled_at: datetime.now(UTC) - timedelta(seconds=1)})
    place_call = AsyncMock(return_value=EdesyPlaceCallResponse(call_id="sid-web-2"))
    with patch(PLACE_CALL, place_call):
        await dispatch_due_calls_once()
    variables = place_call.call_args.kwargs["variables"]
    assert variables["web_enquiry_topic"] == ""
    assert variables["web_enquiry_intro"] == "Tame amaari website par request mokli hati."


@pytest.mark.asyncio
async def test_booking_during_web_call_is_marked_web(client: AsyncClient, business_config):
    await _post(client, _body())
    schedule = await CallSchedule.find_one()
    await schedule.set({CallSchedule.edesy_call_id: "sid-web-book"})

    now = datetime.now(UTC)
    monday = (now + timedelta(days=(0 - now.weekday()) % 7 or 7)).replace(
        hour=9, minute=0, second=0, microsecond=0
    )
    booked = await client.post(
        "/api/v1/agent-tools/book-appointment",
        json={
            "phone_number": "+919876543210",
            "requested_datetime": monday.isoformat(),
            "edesy_call_id": "sid-web-book",
        },
        headers=TOOL_HEADERS,
    )
    assert booked.json()["success"] is True
    appointment = await Appointment.find_one()
    assert appointment.booking_source == "web_enquiry_call"


@pytest.mark.asyncio
async def test_call_ended_webhook_marks_call_as_web(client: AsyncClient):
    await _post(client, _body())
    schedule = await CallSchedule.find_one()
    await schedule.set({CallSchedule.edesy_call_id: "sid-web-end", CallSchedule.status: "in_progress"})

    payload = {
        "event": "call.ended",
        "timestamp": datetime.now(UTC).isoformat(),
        "call": {"callSid": "sid-web-end", "direction": "outbound", "from": "+919876543210", "duration": 60},
        "outcome": {"status": "completed", "disposition": "CALLBACK", "endReason": "USER_REQUEST"},
        "transcript": [{"speaker": "agent", "text": "Hello!"}],
    }
    response = await client.post(
        "/api/v1/webhooks/edesy",
        content=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {settings.edesy_webhook_secret}"},
    )
    assert response.status_code == 200

    from app.models.call import Call

    call = await Call.find_one(Call.edesy_call_id == "sid-web-end")
    assert call.call_type == "outbound_web_enquiry"


# --- Admin views --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_list_and_detail(client: AsyncClient, auth_headers: dict):
    await _post(client, _body(full_name="Asha Patel", topic="Knee pain"))
    await _post(
        client,
        _body(
            form_type="international_enquiry",
            full_name="John Smith",
            phone_number="+447700900123",
            consent=None,
            consent_data=True,
            consent_emergency=True,
        ),
    )

    listing = await client.get("/api/v1/web-enquiries", headers=auth_headers)
    assert listing.status_code == 200
    data = listing.json()
    assert data["total"] == 2
    assert "request_id" not in data["items"][0] and "ip_hash" not in data["items"][0]

    searched = await client.get("/api/v1/web-enquiries", params={"q": "asha"}, headers=auth_headers)
    assert [i["full_name"] for i in searched.json()["items"]] == ["Asha Patel"]
    assert searched.json()["items"][0]["call_status"] == "pending"

    filtered = await client.get(
        "/api/v1/web-enquiries", params={"form_type": "international_enquiry"}, headers=auth_headers
    )
    assert filtered.json()["total"] == 1
    assert filtered.json()["items"][0]["call_status"] is None

    enquiry_id = searched.json()["items"][0]["id"]
    detail = await client.get(f"/api/v1/web-enquiries/{enquiry_id}", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["topic"] == "Knee pain"

    missing = await client.get("/api/v1/web-enquiries/000000000000000000000000", headers=auth_headers)
    assert missing.status_code == 404
