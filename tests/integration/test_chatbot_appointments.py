"""Booking, rescheduling and cancelling through the chatbot's tools."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.models.appointment import Appointment
from app.models.business_config import BusinessConfig
from app.models.chatbot_message import ChatbotMessage
from app.models.person import Person
from app.repositories.person_repository import person_repository
from app.services.chatbot_tools import ChatbotTools

PHONE = "+919876543210"


def _next_weekday_at(hour: int) -> str:
    day = datetime.now(UTC) + timedelta(days=2)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    # The fixture's business hours are in UTC; the chatbot speaks India time (+05:30).
    return f"{day:%Y-%m-%d}T{hour + 5:02d}:30:00"


def _turn() -> ChatbotTools:
    """Tools for one incoming patient message, received now."""
    return ChatbotTools(PHONE, datetime.now(UTC))


async def _confirmed(name: str, arguments: dict) -> dict:
    first = await _turn().run(name, arguments)
    assert first.get("needs_confirmation"), first
    await asyncio.sleep(0.01)  # the patient's "yes" arrives later
    return await _turn().run(name, arguments)


@pytest.mark.asyncio
async def test_nothing_changes_until_the_patient_replies(business_config: BusinessConfig):
    arguments = {"appointment_datetime": _next_weekday_at(10), "full_name": "Priya Shah"}
    one_turn = _turn()

    assert (await one_turn.run("book_appointment", arguments))["needs_confirmation"]
    # The model calling again in the same turn is not a confirmation.
    assert (await one_turn.run("book_appointment", arguments))["needs_confirmation"]

    assert await Appointment.count() == 0


@pytest.mark.asyncio
async def test_book_reschedule_cancel(business_config: BusinessConfig):
    booked = await _confirmed(
        "book_appointment",
        {"appointment_datetime": _next_weekday_at(10), "full_name": "Priya Shah", "concern": "knee pain"},
    )
    assert booked["success"], booked
    appointment = await Appointment.find_one({})
    assert "knee pain" in appointment.notes
    assert (await person_repository.get_by_phone(PHONE)).full_name == "Priya Shah"

    moved = await _confirmed(
        "reschedule_appointment",
        {"appointment_id": str(appointment.id), "new_appointment_datetime": _next_weekday_at(11)},
    )
    assert moved["success"], moved

    old = await Appointment.get(appointment.id)
    current = (await _turn()._upcoming())[0]
    assert appointment.booking_source == current.booking_source == "whatsapp_chat"
    assert [e.action for e in old.chat_events] == ["booked", "rescheduled"]
    assert old.chat_events[0].concern == "knee pain"
    assert [e.action for e in current.chat_events] == ["rescheduled"]
    assert current.chat_events[0].from_datetime == old.appointment_datetime
    cancelled = await _confirmed("cancel_appointment", {"appointment_id": str(current.id)})
    assert cancelled["success"], cancelled
    assert await _turn()._upcoming() == []
    assert [e.action for e in (await Appointment.get(current.id)).chat_events] == ["rescheduled", "cancelled"]


@pytest.mark.asyncio
async def test_a_different_time_needs_a_new_confirmation(business_config: BusinessConfig):
    await _turn().run("book_appointment", {"appointment_datetime": _next_weekday_at(10), "full_name": "P"})

    result = await _turn().run(
        "book_appointment", {"appointment_datetime": _next_weekday_at(11), "full_name": "P"}
    )

    assert result["needs_confirmation"]
    assert await Appointment.count() == 0


@pytest.mark.asyncio
async def test_cannot_touch_another_patients_appointment(business_config: BusinessConfig):
    other = Person(phone_number="+919800000000", full_name="Someone Else")
    await other.insert()
    theirs = Appointment(
        person_id=str(other.id),
        appointment_datetime=datetime.now(UTC) + timedelta(days=3),
        status="booked",
        booking_source="inbound_call",
    )
    await theirs.insert()

    result = await _turn().run("cancel_appointment", {"appointment_id": str(theirs.id)})

    assert result["success"] is False
    assert (await Appointment.get(theirs.id)).status == "booked"
    assert await ChatbotMessage.count() == 0


@pytest.mark.asyncio
async def test_bad_values_are_reported_not_raised(business_config: BusinessConfig):
    for name, arguments in [("list_available_slots", {"date": "tomorrow"}), ("book_appointment", {})]:
        assert (await _turn().run(name, arguments))["success"] is False


@pytest.mark.asyncio
async def test_current_details_lists_only_this_patient(business_config: BusinessConfig):
    assert "Upcoming appointments: none" in await _turn().current_details()


@pytest.mark.asyncio
async def test_a_placeholder_name_is_refused(business_config: BusinessConfig):
    arguments = {"appointment_datetime": _next_weekday_at(10), "full_name": "Not provided yet"}

    result = await _turn().run("book_appointment", arguments)

    assert result["success"] is False
    assert await ChatbotMessage.count() == 0


@pytest.mark.asyncio
async def test_booking_the_same_time_again_is_not_an_error(business_config: BusinessConfig):
    arguments = {"appointment_datetime": _next_weekday_at(10), "full_name": "Priya Shah"}
    await _confirmed("book_appointment", arguments)

    again = await _turn().run("book_appointment", arguments)

    assert again["success"], again
    assert await Appointment.count() == 1
