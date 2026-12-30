"""Emergency red-flag marking (Sarvam `is_emergency` + web enquiry form `red_flags`) and
Calls-page location display/search/filter.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from tests.sarvam_helpers import (
    inbound_payload,
    outbound_payload,
    post_inbound_webhook,
    post_outbound_webhook,
)

from app.core.constants import (
    CallPurpose,
    CallStatus,
    CallType,
    Direction,
    WebEnquiryCallDecision,
    WebEnquiryFormType,
)
from app.integrations.sarvam.schemas import Attempt
from app.models.call import Call
from app.models.call_schedule import CallSchedule
from app.models.person import Person
from app.models.web_enquiry import WebEnquiry
from app.services.sarvam_call_service import parse_is_emergency
from app.workers.tasks.recording_backfill_task import backfill_missing_recordings_once

PHONE = "+919510211376"


async def _person(phone: str = PHONE, full_name: str = "Test Patient", location: str | None = None) -> Person:
    person = Person(phone_number=phone, full_name=full_name, current_location=location)
    await person.insert()
    return person


async def _schedule(person: Person, purpose: CallPurpose = CallPurpose.admin_scheduled) -> CallSchedule:
    schedule = CallSchedule(
        person_id=str(person.id),
        scheduled_at=datetime.now(UTC) - timedelta(minutes=5),
        call_purpose=purpose,
        requested_by="admin" if purpose == CallPurpose.admin_scheduled else "system",
        status="in_progress",
        attempt_number=1,
        dispatched_at=datetime.now(UTC) - timedelta(minutes=2),
        provider="sarvam",
        provider_call_id=f"attempt-{uuid.uuid4().hex[:8]}",
    )
    await schedule.insert()
    return schedule


async def _web_enquiry(person: Person, schedule: CallSchedule, red_flags: list[str]) -> WebEnquiry:
    enquiry = WebEnquiry(
        reference=f"WEB-{uuid.uuid4().hex[:6].upper()}",
        request_id=uuid.uuid4().hex,
        form_type=WebEnquiryFormType.international_enquiry,
        full_name=person.full_name or "Web Patient",
        phone_number=person.phone_number,
        red_flags=red_flags,
        consents={"consent_data": True, "consent_emergency": True},
        consent_at=datetime.now(UTC),
        person_id=str(person.id),
        person_created=False,
        call_decision=WebEnquiryCallDecision.scheduled,
        call_schedule_id=str(schedule.id),
    )
    await enquiry.insert()
    return enquiry


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (True, True),
        ("true", True),
        ("TRUE", True),
        ("  yes ", True),
        ("1", True),
        (False, False),
        ("false", False),
        ("no", False),
        ("0", False),
        ("", False),
        (None, False),
        ("maybe", False),
    ],
)
def test_parse_is_emergency(raw, expected):
    assert parse_is_emergency(raw) is expected


@pytest.mark.asyncio
async def test_inbound_webhook_reads_is_emergency_and_never_clears_on_duplicate(client: AsyncClient):
    payload = inbound_payload("20261230/in-emg-1", PHONE)
    payload["output_agent_variables"]["is_emergency"] = "true"
    response = await post_inbound_webhook(client, payload)
    assert response.status_code == 200

    call = await Call.find_one(Call.provider_conversation_id == "20261230/in-emg-1")
    assert call.is_emergency is True
    assert call.call_status == CallStatus.answered

    # Duplicate webhook omitting is_emergency must keep True.
    dup = inbound_payload("20261230/in-emg-1", PHONE)
    dup["output_agent_variables"].pop("is_emergency", None)
    assert (await post_inbound_webhook(client, dup)).status_code == 200
    assert (await Call.get(call.id)).is_emergency is True


@pytest.mark.asyncio
async def test_outbound_ignores_call_outcome_and_summary_uses_only_is_emergency(client: AsyncClient):
    person = await _person()
    schedule = await _schedule(person)
    payload = outbound_payload(schedule.provider_call_id, str(schedule.id))
    payload["final_agent_variables"]["call_outcome"] = "emergency_redirected"
    payload["final_agent_variables"]["call_summary"] = "outcome: emergency_redirected"
    payload["final_agent_variables"]["is_emergency"] = "false"

    assert (await post_outbound_webhook(client, payload)).status_code == 200
    call = await Call.find_one(Call.provider_call_id == schedule.provider_call_id)
    assert call.is_emergency is False
    assert call.call_status == CallStatus.answered
    assert call.outcome == "success"


@pytest.mark.asyncio
async def test_outbound_duplicate_webhook_keeps_true(client: AsyncClient):
    person = await _person()
    schedule = await _schedule(person)
    payload = outbound_payload(schedule.provider_call_id, str(schedule.id))
    payload["final_agent_variables"]["is_emergency"] = "true"
    assert (await post_outbound_webhook(client, payload)).status_code == 200

    call = await Call.find_one(Call.provider_call_id == schedule.provider_call_id)
    assert call.is_emergency is True

    dup = outbound_payload(schedule.provider_call_id, str(schedule.id))
    dup["final_agent_variables"]["is_emergency"] = "false"
    assert (await post_outbound_webhook(client, dup)).status_code == 200
    assert (await Call.get(call.id)).is_emergency is True


@pytest.mark.asyncio
async def test_web_enquiry_call_flags_if_any_linked_form_has_red_flags(client: AsyncClient):
    person = await _person()
    schedule = await _schedule(person, CallPurpose.web_enquiry)
    # First enquiry ticks a red flag; second (later) enquiry does not.
    await _web_enquiry(person, schedule, ["weakness"])
    await _web_enquiry(person, schedule, [])

    payload = outbound_payload(schedule.provider_call_id, str(schedule.id))
    payload["final_agent_variables"]["is_emergency"] = "false"
    assert (await post_outbound_webhook(client, payload)).status_code == 200

    call = await Call.find_one(Call.provider_call_id == schedule.provider_call_id)
    assert call.is_emergency is True


@pytest.mark.asyncio
async def test_web_enquiry_unconnected_call_still_flags_when_form_had_red_flags(client: AsyncClient):
    person = await _person()
    schedule = await _schedule(person, CallPurpose.web_enquiry)
    await _web_enquiry(person, schedule, ["fever"])

    payload = outbound_payload(schedule.provider_call_id, str(schedule.id), status="no_answer")
    assert (await post_outbound_webhook(client, payload)).status_code == 200

    call = await Call.find_one(Call.provider_call_id == schedule.provider_call_id)
    assert call.call_status == CallStatus.no_answer
    assert call.is_emergency is True


@pytest.mark.asyncio
async def test_web_enquiry_call_without_form_red_flags_follows_sarvam_variable(client: AsyncClient):
    person_a = await _person("+919510211301")
    sched_a = await _schedule(person_a, CallPurpose.web_enquiry)
    await _web_enquiry(person_a, sched_a, [])
    payload_a = outbound_payload(sched_a.provider_call_id, str(sched_a.id))
    payload_a["final_agent_variables"]["is_emergency"] = "true"
    assert (await post_outbound_webhook(client, payload_a)).status_code == 200
    assert (await Call.find_one(Call.provider_call_id == sched_a.provider_call_id)).is_emergency is True

    person_b = await _person("+919510211302")
    sched_b = await _schedule(person_b, CallPurpose.web_enquiry)
    await _web_enquiry(person_b, sched_b, [])
    payload_b = outbound_payload(sched_b.provider_call_id, str(sched_b.id))
    payload_b["final_agent_variables"]["is_emergency"] = "false"
    assert (await post_outbound_webhook(client, payload_b)).status_code == 200
    assert (await Call.find_one(Call.provider_call_id == sched_b.provider_call_id)).is_emergency is False


@pytest.mark.asyncio
async def test_backfill_fills_is_emergency_and_reuses_attempt_lookup(fake_sarvam):
    person = await _person()
    call = Call(
        person_id=str(person.id),
        call_type=CallType.outbound_admin_scheduled,
        direction=Direction.outbound,
        call_status=CallStatus.answered,
        provider="sarvam",
        provider_call_id="attempt-emg-bf",
        provider_conversation_id="20261230/emg-bf",
        transcript="agent: Hello\nuser: Emergency",
        outcome=None,
        is_emergency=False,
    )
    await call.insert()
    fake_sarvam.attempts["attempt-emg-bf"] = Attempt(
        attempt_id="attempt-emg-bf",
        agent_variables={"disposition": "SUCCESS", "is_emergency": "true"},
    )

    filled = await backfill_missing_recordings_once()
    assert filled == 2  # 1 outcome + 1 emergency
    assert fake_sarvam.attempt_lookups == ["attempt-emg-bf"]
    refreshed = await Call.get(call.id)
    assert refreshed.outcome == "success"
    assert refreshed.is_emergency is True


@pytest.mark.asyncio
async def test_calls_api_filters_emergency_and_location_and_dashboard_counts(
    client: AsyncClient, auth_headers
):
    ahmedabad_person = await _person("+919510211311", "Asha Patel", "Nikol, Ahmedabad")
    surat_person = await _person("+919510211312", "Ravi Shah", "Surat")

    c1 = Call(
        person_id=str(ahmedabad_person.id),
        call_type=CallType.inbound,
        direction=Direction.inbound,
        call_status=CallStatus.answered,
        start_time=datetime.now(UTC) - timedelta(minutes=2),
        is_emergency=True,
    )
    c2 = Call(
        person_id=str(surat_person.id),
        call_type=CallType.inbound,
        direction=Direction.inbound,
        call_status=CallStatus.answered,
        start_time=datetime.now(UTC) - timedelta(minutes=1),
        is_emergency=False,
    )
    deleted_emg = Call(
        person_id=str(surat_person.id),
        call_type=CallType.inbound,
        direction=Direction.inbound,
        call_status=CallStatus.answered,
        start_time=datetime.now(UTC) - timedelta(minutes=3),
        is_emergency=True,
        is_deleted=True,
    )
    await c1.insert()
    await c2.insert()
    await deleted_emg.insert()

    # List returns location + is_emergency
    listed = await client.get("/api/v1/calls", headers=auth_headers)
    assert listed.status_code == 200
    by_id = {row["id"]: row for row in listed.json()["items"]}
    assert by_id[str(c1.id)]["is_emergency"] is True
    assert by_id[str(c1.id)]["person_current_location"] == "Nikol, Ahmedabad"
    assert by_id[str(c2.id)]["is_emergency"] is False
    assert by_id[str(c2.id)]["person_current_location"] == "Surat"

    # Filter is_emergency=true
    emg_only = await client.get("/api/v1/calls?is_emergency=true", headers=auth_headers)
    assert emg_only.status_code == 200
    assert [row["id"] for row in emg_only.json()["items"]] == [str(c1.id)]

    # Search q matches location on /calls only
    q_loc = await client.get("/api/v1/calls?q=nikol", headers=auth_headers)
    assert q_loc.status_code == 200
    assert [row["id"] for row in q_loc.json()["items"]] == [str(c1.id)]

    # Filter location
    loc_only = await client.get("/api/v1/calls?location=surat", headers=auth_headers)
    assert loc_only.status_code == 200
    assert [row["id"] for row in loc_only.json()["items"]] == [str(c2.id)]

    # Intersect q + location (no match)
    mismatch = await client.get("/api/v1/calls?q=Asha&location=surat", headers=auth_headers)
    assert mismatch.status_code == 200
    assert mismatch.json()["items"] == []

    # /persons search remains name/phone only (does not match location)
    persons_q = await client.get("/api/v1/persons?q=nikol", headers=auth_headers)
    assert persons_q.status_code == 200
    assert persons_q.json()["items"] == []

    # Dashboard stats counts non-deleted emergency calls only
    stats = await client.get("/api/v1/dashboard/stats", headers=auth_headers)
    assert stats.status_code == 200
    assert stats.json()["red_flag_calls"] == 1
