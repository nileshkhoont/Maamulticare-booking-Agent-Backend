from datetime import datetime
from typing import Literal

import pymongo
from beanie import Indexed
from pydantic import BaseModel

from app.core.constants import (
    AppointmentStatus,
    BookingSource,
    GoogleCalendarSyncStatus,
    WhatsAppNotificationStatus,
    WhatsAppNotificationType,
)
from app.db.base import TimestampedDocument


class ChatEvent(BaseModel):
    """Something the patient did to this appointment in the WhatsApp chat, for the admin to see."""

    action: Literal["booked", "rescheduled", "cancelled"]
    at: datetime
    from_datetime: datetime | None = None  # rescheduled only
    to_datetime: datetime | None = None  # rescheduled only
    concern: str | None = None  # booked only


class Appointment(TimestampedDocument):
    person_id: Indexed(str)  # ref persons._id
    appointment_datetime: Indexed(datetime)  # combined date+time, stored in UTC
    duration_minutes: int | None = None
    status: AppointmentStatus
    booking_source: BookingSource
    original_appointment_id: str | None = None  # self-ref — reschedule chain
    notes: str | None = None
    chat_events: list[ChatEvent] = []
    created_by_call_id: str | None = None  # ref calls._id — which call resulted in this booking
    # Which call booked this, captured at booking time from values the voice platform fills in —
    # never LLM-supplied: the call's Interaction ID when the agent's tool sends it (main agent),
    # otherwise the call_ref variable (the call_schedules id). Purely an internal breadcrumb:
    # call_service.link_appointment_created_during_call uses it for an exact-match link to this
    # appointment's real created_by_call_id once the call's webhook creates that Call document.
    pending_call_ref: str | None = None

    # --- Google Calendar sync (one-way, outbound-only — see
    # services/google_calendar_sync_service.py). No inbound direction exists at all, so unlike a
    # two-way sync there is no loop-prevention signal needed here — nothing ever creates or
    # changes an Appointment from the Google Calendar side.
    google_calendar_event_id: str | None = None
    google_calendar_sync_status: GoogleCalendarSyncStatus | None = None
    google_calendar_sync_error: str | None = None  # last push failure message, for admin visibility
    google_calendar_last_synced_at: datetime | None = None
    # When the push sweep claimed this row (pending -> syncing). The reconciliation sweep's
    # "stuck syncing" check measures from THIS, never from updated_at (which is only set at
    # creation) — otherwise any appointment older than the threshold looked stuck the instant a
    # push started, and got reset and pushed a second time while the first was still in flight.
    google_calendar_sync_started_at: datetime | None = None

    # --- WhatsApp notification (one-way, outbound-only — see
    # services/whatsapp_notification_service.py). Set once at creation/mutation time by
    # appointment_service.py; `whatsapp_notification_type` never changes after that for a given
    # row (reschedule/cancel both create or mutate a DIFFERENT row, never flip an existing row's
    # already-assigned type).
    whatsapp_notification_type: WhatsAppNotificationType | None = None
    whatsapp_notification_status: WhatsAppNotificationStatus | None = None
    whatsapp_message_id: str | None = None  # Meta's wamid — correlates inbound status webhooks
    whatsapp_notification_error: str | None = None  # last send failure message, for admin visibility
    whatsapp_notification_attempt_count: int = 0  # bounds the reconciliation sweep's retries
    whatsapp_notification_last_event_at: datetime | None = None  # last send OR status-webhook update
    # When the push sweep claimed this row (pending -> sending) — same reasoning as
    # google_calendar_sync_started_at above. Also identifies WHICH claim a send result belongs
    # to: the send's own success/failure write only applies if the row is still in that exact
    # claim, so a cancel that re-queues the row mid-send is never overwritten.
    whatsapp_send_started_at: datetime | None = None

    # --- Reminder & Confirmation tracking
    day_before_response: str | None = None
    day_before_responded_at: datetime | None = None
    morning_response: str | None = None
    morning_responded_at: datetime | None = None
    confirmed_at: datetime | None = None
    confirmed_by_call_id: str | None = None
    needs_followup: bool = False

    class Settings(TimestampedDocument.Settings):
        name = "appointments"
        indexes = [
            pymongo.IndexModel(
                [("person_id", pymongo.ASCENDING), ("appointment_datetime", pymongo.DESCENDING)]
            ),
            pymongo.IndexModel([("status", pymongo.ASCENDING)]),
            # DB-level double-booking guard: only one active (booked/rescheduled/confirmed) appointment per slot.
            # Booking is confirmed NOT doctor-wise, so this is a single business-wide slot lock.
            pymongo.IndexModel(
                [("appointment_datetime", pymongo.ASCENDING)],
                unique=True,
                partialFilterExpression={"status": {"$in": ["booked", "rescheduled", "confirmed"]}},
            ),
            # Speeds up google_calendar_push_task's sweep query for pending/failed rows.
            pymongo.IndexModel([("google_calendar_sync_status", pymongo.ASCENDING)], sparse=True),
            # Speeds up whatsapp_push_task's sweep query for pending/failed rows.
            pymongo.IndexModel([("whatsapp_notification_status", pymongo.ASCENDING)], sparse=True),
            # Speeds up the WhatsApp status webhook's lookup-by-message-id query.
            pymongo.IndexModel([("whatsapp_message_id", pymongo.ASCENDING)], sparse=True),
        ]
