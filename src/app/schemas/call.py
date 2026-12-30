from datetime import datetime
from typing import Any

from pydantic import BaseModel

from app.core.constants import CallOutcome, CallStatus, CallType, Direction, VoiceProvider


class CallOut(BaseModel):
    id: str
    call_schedule_id: str | None = None
    person_id: str
    person_full_name: str | None = None
    person_phone_number: str | None = None
    person_current_location: str | None = None
    appointment_id: str | None = None
    call_type: CallType
    direction: Direction
    call_status: CallStatus
    start_time: datetime | None = None
    end_time: datetime | None = None
    duration_seconds: int | None = None
    transcript: str | None = None
    transcript_summary: str | None = None
    # Old (Edesy) calls only — Sarvam calls are played through GET /calls/{id}/recording.
    recording_url: str | None = None
    provider: VoiceProvider | None = None
    provider_call_id: str | None = None
    provider_conversation_id: str | None = None
    outcome: CallOutcome | None = None
    is_emergency: bool = False
    created_at: datetime


class CallFilterParams(BaseModel):
    date_from: datetime | None = None
    date_to: datetime | None = None
    call_type: CallType | None = None
    call_status: CallStatus | None = None
    outcome: CallOutcome | None = None
    is_emergency: bool | None = None
    location: str | None = None
    person_id: str | None = None


class DashboardStats(BaseModel):
    booked_appointments: int
    rescheduled_appointments: int
    confirmed_appointments: int = 0
    cancelled_appointments: int
    inbound_calls: int
    outbound_calls: int
    admin_scheduled_calls: int
    agent_scheduled_calls: int
    missed_calls: int
    no_response_calls: int = 0
    red_flag_calls: int = 0


class ToolResponse(BaseModel):
    """Generic envelope every agent_tools endpoint returns — kept deliberately simple/flat since
    the voice agent reads this mid-conversation, not an admin UI.
    """

    success: bool
    data: dict[str, Any] | None = None
    message: str | None = None
