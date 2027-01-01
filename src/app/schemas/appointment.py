from datetime import datetime

from pydantic import BaseModel

from app.core.constants import AppointmentStatus, BookingSource
from app.models.appointment import ChatEvent


class AppointmentCreate(BaseModel):
    person_id: str
    appointment_datetime: datetime
    duration_minutes: int | None = None
    booking_source: BookingSource
    notes: str | None = None
    created_by_call_id: str | None = None


class AppointmentReschedule(BaseModel):
    new_appointment_datetime: datetime
    notes: str | None = None
    created_by_call_id: str | None = None


class AppointmentCancel(BaseModel):
    reason: str | None = None


class AppointmentOut(BaseModel):
    id: str
    person_id: str
    person_full_name: str | None = None
    person_phone_number: str | None = None
    appointment_datetime: datetime
    duration_minutes: int | None = None
    status: AppointmentStatus
    booking_source: BookingSource
    original_appointment_id: str | None = None
    notes: str | None = None
    chat_events: list[ChatEvent] = []
    created_by_call_id: str | None = None
    day_before_response: str | None = None
    day_before_responded_at: datetime | None = None
    morning_response: str | None = None
    morning_responded_at: datetime | None = None
    confirmed_at: datetime | None = None
    confirmed_by_call_id: str | None = None
    needs_followup: bool = False
    created_at: datetime
    updated_at: datetime


class SlotCheckRequest(BaseModel):
    requested_datetime: datetime
    duration_minutes: int | None = None
    exclude_appointment_id: str | None = None


class SlotCheckResponse(BaseModel):
    available: bool
    reason: str | None = None
