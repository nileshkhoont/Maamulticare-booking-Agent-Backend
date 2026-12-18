"""The caller's location is remembered across calls (Person.current_location):

- saved from Sarvam's after-call `current_location` variable (outbound + inbound webhooks, and the
  status-check backup when no webhook came) — the latest location wins, an empty / "none" value
  never clears a saved one;
- filled from a website form's location/country only while still empty (the form is public);
- sent back to the agents: `known_location` on outbound calls (main + web agents, not reminders)
  and in identify_person's response on inbound calls.
"""

import json
import time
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

from app.core.config import settings
from app.core.web_enquiry_auth import compute_signature
from app.integrations.sarvam.schemas import Attempt
from app.integrations.sarvam.variables import (
    build_call_variables,
    build_reminder_variables,
    build_web_enquiry_call_variables,
)
from app.models.call_schedule import CallSchedule
from app.models.person import Person
from app.utils.validators import clean_location
from app.workers.tasks.call_status_check_task import check_in_progress_calls_once

PHONE = "+919510211376"
TOOL_HEADERS = {"X-Tool-Secret": settings.agent_tool_secret}
WEB_SECRET = "s" * 48


async def _person(location: str | None = None, phone: str = PHONE) -> Person:
    person = Person(phone_number=phone, full_name="Location Test", current_location=location)
    await person.insert()
    return person


async def _schedule(person: Person, purpose: str = "admin_scheduled", **extra) -> CallSchedule:
    fields = dict(
        person_id=str(person.id),
        scheduled_at=datetime.now(UTC) - timedelta(minutes=10),
        call_purpose=purpose,
        requested_by="admin",
        status="in_progress",
        provider="sarvam",
        provider_call_id=f"attempt-loc-{uuid.uuid4().hex[:8]}",
        dispatched_at=datetime.now(UTC) - timedelta(minutes=3),
    )
    fields.update(extra)
    schedule = CallSchedule(**fields)
    await schedule.insert()
    return schedule


async def _outbound_webhook(client: AsyncClient, schedule: CallSchedule, location: str | None, status="connected"):
    payload = outbound_payload(schedule.provider_call_id, str(schedule.id), status=status)
    if location is not None and payload["final_agent_variables"] is not None:
        payload["final_agent_variables"]["current_location"] = location
    response = await post_outbound_webhook(client, payload)
    assert response.status_code == 200, response.text


# --- clean_location ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Nikol,   Ahmedabad. ", "Nikol, Ahmedabad"),
        ('"London, UK"', "London, UK"),
        ("none", None),
        ("Not mentioned", None),
        ("N/A", None),
        ("{{current_location}}", None),
        ("", None),
        (None, None),
        ("x" * 200, "x" * 120),
    ],
)
def test_clean_location(raw, expected):
    assert clean_location(raw) == expected


# --- Outbound webhook ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_outbound_webhook_saves_the_location(client: AsyncClient):
    person = await _person()
    await _outbound_webhook(client, await _schedule(person), "Nikol, Ahmedabad")
    assert (await Person.get(person.id)).current_location == "Nikol, Ahmedabad"


@pytest.mark.asyncio
async def test_a_newly_stated_location_replaces_the_saved_one(client: AsyncClient):
    person = await _person("Surat")
    await _outbound_webhook(client, await _schedule(person), "London, UK")
    assert (await Person.get(person.id)).current_location == "London, UK"


@pytest.mark.parametrize("location", [None, "", "none", "Not mentioned", "{{current_location}}"])
@pytest.mark.asyncio
async def test_no_location_in_the_call_keeps_the_saved_one(client: AsyncClient, location):
    person = await _person("Surat")
    await _outbound_webhook(client, await _schedule(person), location)
    refreshed = await Person.get(person.id)
    assert refreshed.current_location == "Surat"
    assert refreshed.full_name == "Location Test"


@pytest.mark.asyncio
async def test_unconnected_call_saves_nothing(client: AsyncClient):
    person = await _person()
    await _outbound_webhook(client, await _schedule(person), "Ahmedabad", status="no_answer")
    assert (await Person.get(person.id)).current_location is None


# --- Inbound webhook -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inbound_webhook_saves_the_location_on_the_caller(client: AsyncClient):
    payload = inbound_payload("20261218/in-loc", "07600181441")
    payload["output_agent_variables"]["current_location"] = "Bopal, Ahmedabad"
    response = await post_inbound_webhook(client, payload)
    assert response.status_code == 200, response.text

    person = await Person.find_one(Person.phone_number == "+917600181441")
    assert person.current_location == "Bopal, Ahmedabad"


@pytest.mark.asyncio
async def test_inbound_webhook_without_a_location_keeps_the_saved_one(client: AsyncClient):
    person = await _person("Surat")
    response = await post_inbound_webhook(client, inbound_payload("20261218/in-noloc", PHONE))
    assert response.status_code == 200, response.text
    assert (await Person.get(person.id)).current_location == "Surat"


# --- Status-check backup (no webhook) --------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_check_saves_the_location_when_no_webhook_came(fake_sarvam, monkeypatch, business_config):
    monkeypatch.setattr(settings, "call_status_check_after_minutes", 2)
    person = await _person()
    schedule = await _schedule(person)
    fake_sarvam.attempts[schedule.provider_call_id] = Attempt(
        attempt_id=schedule.provider_call_id,
        interaction_id="20261218/check-loc",
        connectivity_status="connected",
        end_datetime=(datetime.now(UTC) - timedelta(minutes=6)).replace(tzinfo=None),
        agent_variables={"disposition": "SUCCESS", "current_location": "Vadodara"},
    )
    fake_sarvam.add_transcript("20261218/check-loc", [("assistant", "Namaste!"), ("user", "Vadodara thi.")])

    await check_in_progress_calls_once()

    assert (await Person.get(person.id)).current_location == "Vadodara"
    assert (await CallSchedule.get(schedule.id)).status == "completed"


# --- Shown in the admin panel (Persons table, "View more" dialog) ----------------------------------


@pytest.mark.asyncio
async def test_persons_api_returns_current_location(client: AsyncClient, auth_headers):
    person = await _person("Nikol, Ahmedabad")

    one = await client.get(f"/api/v1/persons/{person.id}", headers=auth_headers)
    assert one.status_code == 200
    assert one.json()["current_location"] == "Nikol, Ahmedabad"

    listed = await client.get("/api/v1/persons", headers=auth_headers)
    assert listed.status_code == 200
    assert listed.json()["items"][0]["current_location"] == "Nikol, Ahmedabad"


# --- Sent back to the agents ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_identify_person_returns_known_location(client: AsyncClient):
    await _person("Nikol, Ahmedabad")
    response = await client.post(
        "/api/v1/agent-tools/identify-person", json={"phone_number": PHONE}, headers=TOOL_HEADERS
    )
    assert response.status_code == 200
    assert response.json()["data"]["known_location"] == "Nikol, Ahmedabad"


@pytest.mark.asyncio
async def test_identify_person_known_location_is_null_when_unknown(client: AsyncClient):
    response = await client.post(
        "/api/v1/agent-tools/identify-person", json={"phone_number": PHONE}, headers=TOOL_HEADERS
    )
    assert response.status_code == 200
    assert response.json()["data"]["known_location"] is None


def test_outbound_variables_carry_known_location_for_main_and_web_agents_only():
    known = Person(phone_number=PHONE, current_location="London, UK")
    unknown = Person(phone_number=PHONE)

    assert build_call_variables(known, [])["known_location"] == "London, UK"
    assert build_call_variables(unknown, [])["known_location"] == ""
    assert build_web_enquiry_call_variables(known, [])["known_location"] == "London, UK"

    reminder = build_reminder_variables(
        known, "day_before", datetime.now(UTC), "apt-1", datetime.now(UTC)
    )
    assert "known_location" not in reminder  # the reminder agents don't declare it (422 otherwise)


# --- Website form ----------------------------------------------------------------------------------


@pytest.fixture
def _web_secret(monkeypatch):
    monkeypatch.setattr(settings, "web_enquiry_signing_secret", WEB_SECRET)
    monkeypatch.setattr(settings, "web_enquiry_signing_secret_previous", None)


async def _post_form(client: AsyncClient, **fields):
    body = {
        "request_id": uuid.uuid4().hex,
        "form_type": "contact",
        "full_name": "Asha Patel",
        "phone_number": PHONE,
        "consent": True,
        **fields,
    }
    raw = json.dumps(body).encode()
    ts = str(int(time.time()))
    response = await client.post(
        "/api/v1/public/web-enquiries",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Web-Timestamp": ts,
            "X-Web-Signature": compute_signature(WEB_SECRET, ts, raw),
        },
    )
    assert response.status_code == 201, response.text


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"location": "Ahmedabad"}, "Ahmedabad"),
        ({"country": "USA"}, "USA"),
        ({"location": "London", "country": "UK"}, "London, UK"),
        ({"location": "Toronto, Canada", "country": "Canada"}, "Toronto, Canada"),
        ({}, None),
    ],
)
@pytest.mark.asyncio
async def test_form_location_fills_a_new_person(client: AsyncClient, _web_secret, fields, expected):
    await _post_form(client, **fields)
    person = await Person.find_one(Person.phone_number == PHONE)
    assert person.current_location == expected


@pytest.mark.asyncio
async def test_form_location_fills_an_existing_person_without_one_and_changes_nothing_else(
    client: AsyncClient, _web_secret
):
    person = await _person()
    await _post_form(client, full_name="Different Name", location="Rajkot")
    refreshed = await Person.get(person.id)
    assert refreshed.current_location == "Rajkot"
    assert refreshed.full_name == "Location Test"


@pytest.mark.asyncio
async def test_form_never_overwrites_a_saved_location(client: AsyncClient, _web_secret):
    person = await _person("Surat")
    await _post_form(client, location="Rajkot")
    assert (await Person.get(person.id)).current_location == "Surat"
