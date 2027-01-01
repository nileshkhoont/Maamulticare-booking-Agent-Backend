"""What the WhatsApp chatbot may do with appointments, on top of the same slot and appointment
services the voice agent uses.

Two rules are enforced here rather than left to the prompt:
- The patient is always the WhatsApp number that sent the message. No tool takes a phone number,
  and an appointment id is accepted only if it is one of that patient's upcoming appointments.
- A change happens only after the patient has replied to it. The first call stores a pending
  action and asks for confirmation; the same call after the patient's next message carries it out.
"""

import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from beanie.operators import Push

from app.core.constants import BookingSource
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.appointment import Appointment, ChatEvent
from app.models.chatbot_message import ChatbotMessage
from app.models.person import Person
from app.repositories.person_repository import person_repository
from app.services.appointment_service import appointment_service
from app.services.slot_service import slot_service
from app.utils.datetime_utils import ensure_utc, format_ist_human

logger = get_logger(__name__)

_IST = ZoneInfo("Asia/Kolkata")
_PENDING_LIFETIME = timedelta(minutes=30)
_PLACEHOLDER_NAMES = ("not provided", "not known", "unknown", "n/a", "patient", "user")
_DATETIME_HELP = "India time with no timezone suffix, e.g. 2027-01-05T10:30:00"


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


_TEXT = {"type": "string"}
_WHEN = {"type": "string", "description": _DATETIME_HELP}

TOOLS = [
    _tool(
        "list_available_slots",
        "Real free appointment times on one date.",
        {"date": {"type": "string", "description": "YYYY-MM-DD"}},
        ["date"],
    ),
    _tool(
        "book_appointment",
        "Book a new appointment. Call as soon as the values are known: the first call changes nothing.",
        {
            "appointment_datetime": _WHEN,
            "full_name": {"type": "string", "description": "The patient's own name, in English letters"},
            "concern": {"type": "string", "description": "Concern, duration and reports, in English"},
        },
        ["appointment_datetime", "full_name"],
    ),
    _tool(
        "reschedule_appointment",
        "Move an appointment. Call as soon as the new time is chosen: the first call changes nothing.",
        {"appointment_id": _TEXT, "new_appointment_datetime": _WHEN},
        ["appointment_id", "new_appointment_datetime"],
    ),
    _tool(
        "cancel_appointment",
        "Cancel an appointment. Call as soon as the patient asks: the first call changes nothing.",
        {"appointment_id": _TEXT},
        ["appointment_id"],
    ),
]


def _parse_datetime(value: object) -> datetime:
    # ensure_utc reads a value with no offset as India time.
    return ensure_utc(datetime.fromisoformat(str(value)))


def _failed(message: str) -> dict:
    return {"success": False, "message": message}


class ChatbotTools:
    def __init__(self, phone_number: str, turn_started_at: datetime) -> None:
        self.phone_number = phone_number
        # When the patient's message being answered arrived. Cut to milliseconds, as MongoDB stores
        # times: otherwise a change prepared in this same turn could look older than the message.
        self.turn_started_at = turn_started_at.replace(microsecond=turn_started_at.microsecond // 1000 * 1000)

    async def _person(self) -> Person | None:
        return await person_repository.get_by_phone(self.phone_number)

    async def _upcoming(self) -> list[Appointment]:
        person = await self._person()
        if person is None:
            return []
        appointments = await appointment_service.list_upcoming_for_person(str(person.id))
        return sorted(appointments, key=lambda a: a.appointment_datetime)

    async def _pending(self) -> ChatbotMessage | None:
        return (
            await ChatbotMessage.find(
                ChatbotMessage.phone_number == self.phone_number,
                ChatbotMessage.role == "pending",
                ChatbotMessage.created_at >= utcnow() - _PENDING_LIFETIME,
            )
            .sort(-ChatbotMessage.created_at)
            .first_or_none()
        )

    async def _clear_pending(self) -> None:
        await ChatbotMessage.find(
            ChatbotMessage.phone_number == self.phone_number, ChatbotMessage.role == "pending"
        ).delete()

    async def current_details(self) -> str:
        """Added to the instructions on every message: the model keeps no memory of tool results."""
        now = utcnow().astimezone(_IST)
        person = await self._person()
        try:
            working_days = ", ".join(await slot_service.get_working_days())
        except ValueError:
            # Clinic hours not set up: questions can still be answered; booking will refuse.
            working_days = "not known"
        lines = [
            "CURRENT DETAILS",
            f"Now (India): {now:%A %Y-%m-%d %H:%M}",
            "Next days: " + ", ".join(f"{now + timedelta(days=n):%a %Y-%m-%d}" for n in range(15)),
            f"Working days: {working_days}",
            f"Patient name: {(person.full_name if person else None) or 'not known'}",
        ]
        upcoming = await self._upcoming()
        lines.append("Upcoming appointments: " + ("none" if not upcoming else ""))
        lines += [f"- id {a.id}: {format_ist_human(a.appointment_datetime)}" for a in upcoming]
        pending = await self._pending()
        if pending:
            action = json.loads(pending.text)
            lines.append(
                f"Waiting for the patient's confirmation: {action['name']} with {json.dumps(action['arguments'])}. "
                "If their latest message agrees, call it again with exactly these values."
            )
        return "\n".join(lines)

    async def run(self, name: str, arguments: dict) -> dict:
        try:
            if name == "list_available_slots":
                return await self._list_slots(arguments)
            if name in ("book_appointment", "reschedule_appointment", "cancel_appointment"):
                return await self._change(name, arguments)
            return _failed(f"Unknown tool {name}")
        except AppError as exc:
            return _failed(exc.message)
        except (KeyError, ValueError, TypeError) as exc:
            return _failed(f"Missing or unreadable value: {exc}")

    async def _list_slots(self, arguments: dict) -> dict:
        day = await slot_service.describe_day(date.fromisoformat(str(arguments["date"])))
        return {
            "success": True,
            "is_working_day": day.is_working_day,
            "working_days": day.working_days,
            "slots": [f"{slot.astimezone(_IST):%Y-%m-%dT%H:%M:00}" for slot in day.slots],
        }

    async def _change(self, name: str, arguments: dict) -> dict:
        # Normalised first, so the stored action and the confirming call compare equal.
        if name == "book_appointment":
            when = _parse_datetime(arguments["appointment_datetime"])
            key = {"appointment_datetime": f"{when.astimezone(_IST):%Y-%m-%dT%H:%M:00}"}
            if any(a.appointment_datetime and ensure_utc(a.appointment_datetime) == when for a in await self._upcoming()):
                return {"success": True, "message": "This appointment is already booked. Nothing else to do."}
            person = await self._person()
            if person is None or not person.full_name:
                full_name = " ".join(str(arguments.get("full_name") or "").split())
                if not full_name or any(word in full_name.casefold() for word in _PLACEHOLDER_NAMES):
                    return _failed("Ask the patient for their name first.")
                # Part of what is confirmed: a different name is a different booking.
                key["full_name"] = full_name
        else:
            appointment_id = str(arguments["appointment_id"])
            current = {str(a.id): a for a in await self._upcoming()}
            if appointment_id not in current:
                return _failed("That is not one of this patient's upcoming appointments.")
            existing = current[appointment_id]
            key = {"appointment_id": appointment_id}
            if name == "reschedule_appointment":
                when = _parse_datetime(arguments["new_appointment_datetime"])
                key["new_appointment_datetime"] = f"{when.astimezone(_IST):%Y-%m-%dT%H:%M:00}"

        if name != "cancel_appointment":
            slot = await slot_service.check_availability(
                when, exclude_appointment_id=key.get("appointment_id")
            )
            if not slot.available:
                return _failed(slot.reason)

        pending = await self._pending()
        confirmed = False
        if pending and pending.created_at < self.turn_started_at:
            action = json.loads(pending.text)
            confirmed = action["name"] == name and action["key"] == key
        if not confirmed:
            await self._clear_pending()
            stored = {"name": name, "key": key, "arguments": {**arguments, **key}}
            await ChatbotMessage(phone_number=self.phone_number, role="pending", text=json.dumps(stored)).insert()
            return {
                "success": False,
                "needs_confirmation": True,
                "message": "Nothing has changed yet. Tell the patient these details and ask for yes or no.",
                "details": key,
            }

        await self._clear_pending()
        if name == "book_appointment":
            appointment = await self._book(when, json.loads(pending.text)["arguments"])
        elif name == "reschedule_appointment":
            appointment = await appointment_service.reschedule_existing(
                appointment_id=key["appointment_id"],
                new_appointment_datetime=when,
                booking_source=BookingSource.whatsapp_chat,
            )
            event = ChatEvent(
                action="rescheduled", at=utcnow(), from_datetime=existing.appointment_datetime, to_datetime=when
            )
            # Both rows: the old one says where it went, the new one where it came from.
            await self._record(existing, event)
            await self._record(appointment, event)
        else:
            appointment = await appointment_service.cancel(key["appointment_id"], reason="WhatsApp chat")
            await self._record(appointment, ChatEvent(action="cancelled", at=utcnow()))
        logger.info("chatbot_appointment_changed", action=name, appointment_id=str(appointment.id))
        return {"success": True, "appointment": format_ist_human(appointment.appointment_datetime)}

    async def _record(self, appointment: Appointment, event: ChatEvent) -> None:
        # A $push only, so it cannot overwrite what the push sweeps write to the same row.
        await Appointment.find_one(Appointment.id == appointment.id).update(
            Push({Appointment.chat_events: event.model_dump()})
        )

    async def _book(self, when: datetime, arguments: dict) -> Appointment:
        person = await self._person()
        if person is None or not person.full_name:
            # Only ever fills in a missing name, never renames a known patient.
            person = await person_repository.get_or_create_by_phone(self.phone_number, arguments.get("full_name"))
        concern = str(arguments.get("concern") or "").strip()[:500]
        appointment = await appointment_service.book_first_time(
            person_id=str(person.id),
            appointment_datetime=when,
            booking_source=BookingSource.whatsapp_chat,
            notes=f"Booked via WhatsApp chat. {concern}".strip(),
        )
        await self._record(appointment, ChatEvent(action="booked", at=utcnow(), concern=concern or None))
        return appointment
