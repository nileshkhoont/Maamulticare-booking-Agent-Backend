from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.core.constants import AppointmentStatus
from app.models.appointment import Appointment
from app.models.business_config import BusinessConfig
from app.services.appointment_service import appointment_service

TOOL_HEADERS = {"X-Tool-Secret": settings.agent_tool_secret}


def _next_tuesday_10am() -> datetime:
    now = datetime.now(UTC)
    days_ahead = (1 - now.weekday()) % 7 or 7
    return (now + timedelta(days=days_ahead)).replace(hour=10, minute=0, second=0, microsecond=0)


@pytest.mark.asyncio
async def test_confirmed_appointment_blocks_double_booking(
    client: AsyncClient, auth_headers: dict, business_config: BusinessConfig
):
    dt = _next_tuesday_10am()
    person = await client.post(
        "/api/v1/persons",
        json={"full_name": "Confirmed Person", "phone_number": "+919876543210"},
        headers=auth_headers,
    )
    person_id = person.json()["id"]

    # Book an appointment
    booked = await client.post(
        "/api/v1/appointments",
        json={
            "person_id": person_id,
            "appointment_datetime": dt.isoformat(),
            "booking_source": "inbound_call",
        },
        headers=auth_headers,
    )
    assert booked.status_code == 201
    apt_id = booked.json()["id"]

    # Update status to confirmed
    apt = await Appointment.get(apt_id)
    assert apt is not None
    apt.status = AppointmentStatus.confirmed
    apt.confirmed_at = datetime.now(UTC)
    await apt.save()

    # Slot check should report slot unavailable
    slot_check = await client.post(
        "/api/v1/appointments/check-slot",
        json={"requested_datetime": dt.isoformat()},
        headers=auth_headers,
    )
    assert slot_check.json()["available"] is False

    # Attempting to book the same slot should fail
    second_book = await client.post(
        "/api/v1/appointments",
        json={
            "person_id": person_id,
            "appointment_datetime": dt.isoformat(),
            "booking_source": "inbound_call",
        },
        headers=auth_headers,
    )
    assert second_book.status_code == 409


@pytest.mark.asyncio
async def test_confirmed_appointment_active_queries_and_identify(
    client: AsyncClient, auth_headers: dict, business_config: BusinessConfig
):
    dt = _next_tuesday_10am() + timedelta(days=1)
    person = await client.post(
        "/api/v1/persons",
        json={"full_name": "Identify Confirmed", "phone_number": "+919876543211"},
        headers=auth_headers,
    )
    person_id = person.json()["id"]

    # Book and mark confirmed
    apt = Appointment(
        person_id=person_id,
        appointment_datetime=dt,
        status=AppointmentStatus.confirmed,
        booking_source="inbound_call",
        confirmed_at=datetime.now(UTC),
    )
    await apt.insert()

    # Service queries
    active = await appointment_service.get_active_for_person(person_id)
    assert active is not None
    assert active.id == apt.id
    assert active.status == AppointmentStatus.confirmed

    upcoming = await appointment_service.list_upcoming_for_person(person_id)
    assert any(u.id == apt.id for u in upcoming)

    # Agent tool: identify-person
    identify_resp = await client.post(
        "/api/v1/agent-tools/identify-person",
        json={"phone_number": "+919876543211"},
        headers=TOOL_HEADERS,
    )
    assert identify_resp.status_code == 200
    body = identify_resp.json()
    assert body["success"] is True
    data = body["data"]
    assert data["has_active_appointment"] is True
    assert data["appointment_id"] == str(apt.id)
    assert data["appointment_datetime"] is not None


@pytest.mark.asyncio
async def test_reschedule_confirmed_appointment(
    client: AsyncClient, auth_headers: dict, business_config: BusinessConfig
):
    dt = _next_tuesday_10am() + timedelta(days=2)
    person = await client.post(
        "/api/v1/persons",
        json={"full_name": "Reschedule Confirmed", "phone_number": "+919876543212"},
        headers=auth_headers,
    )
    person_id = person.json()["id"]

    apt = Appointment(
        person_id=person_id,
        appointment_datetime=dt,
        status=AppointmentStatus.confirmed,
        booking_source="inbound_call",
        confirmed_at=datetime.now(UTC),
    )
    await apt.insert()

    # Reschedule to 30 mins later
    new_dt = dt + timedelta(minutes=30)
    rescheduled = await client.post(
        f"/api/v1/appointments/{apt.id}/reschedule",
        json={"new_appointment_datetime": new_dt.isoformat()},
        headers=auth_headers,
    )
    assert rescheduled.status_code == 200
    res_data = rescheduled.json()
    assert res_data["status"] == "rescheduled"
    assert res_data["original_appointment_id"] == str(apt.id)

    # Check that old row was cancelled
    old_apt = await Appointment.get(apt.id)
    assert old_apt is not None
    assert old_apt.status == AppointmentStatus.cancelled


@pytest.mark.asyncio
async def test_cancel_confirmed_appointment(
    client: AsyncClient, auth_headers: dict, business_config: BusinessConfig
):
    dt = _next_tuesday_10am() + timedelta(days=3)
    person = await client.post(
        "/api/v1/persons",
        json={"full_name": "Cancel Confirmed", "phone_number": "+919876543213"},
        headers=auth_headers,
    )
    person_id = person.json()["id"]

    apt = Appointment(
        person_id=person_id,
        appointment_datetime=dt,
        status=AppointmentStatus.confirmed,
        booking_source="inbound_call",
        confirmed_at=datetime.now(UTC),
    )
    await apt.insert()

    # Cancel
    cancelled = await client.post(
        f"/api/v1/appointments/{apt.id}/cancel",
        json={"reason": "Cannot make it"},
        headers=auth_headers,
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    # Cancelling again should fail with 422 (AppointmentNotActiveError)
    cancel_again = await client.post(
        f"/api/v1/appointments/{apt.id}/cancel",
        headers=auth_headers,
    )
    assert cancel_again.status_code == 422
