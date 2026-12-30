from datetime import datetime

import pymongo

from app.core.constants import CallOutcome, CallStatus, CallType, Direction, VoiceProvider
from app.db.base import TimestampedDocument


class Call(TimestampedDocument):
    call_schedule_id: str | None = None  # ref call_schedules._id — null for inbound calls
    person_id: str  # ref persons._id
    appointment_id: str | None = None  # ref appointments._id
    call_type: CallType
    direction: Direction
    call_status: CallStatus
    start_time: datetime | None = None
    end_time: datetime | None = None
    duration_seconds: int | None = None
    transcript: str | None = None
    transcript_summary: str | None = None
    # Public recording link — only on calls made through Edesy (before the Sarvam switch). Sarvam
    # calls have none: their recording is streamed by GET /calls/{id}/recording.
    recording_url: str | None = None
    # Which voice platform handled the call: "edesy" (migrated old calls) or "sarvam".
    provider: VoiceProvider | None = None
    # The platform's id for this call attempt (Sarvam: attempt_id; Edesy: callSid).
    provider_call_id: str | None = None
    # The platform's id for the conversation (Sarvam: interaction_id — the key for its transcript
    # and recording; Edesy: conversationId). None for a call that never connected.
    provider_conversation_id: str | None = None
    outcome: CallOutcome | None = None
    # True when Sarvam's post-call `is_emergency` variable flagged an emergency, or (for a
    # web_enquiry call) when any linked WebEnquiry form had `red_flags` ticked.
    is_emergency: bool = False

    class Settings(TimestampedDocument.Settings):
        name = "calls"
        indexes = [
            pymongo.IndexModel([("person_id", pymongo.ASCENDING), ("start_time", pymongo.DESCENDING)]),
            pymongo.IndexModel([("call_type", pymongo.ASCENDING), ("start_time", pymongo.DESCENDING)]),
            pymongo.IndexModel([("call_status", pymongo.ASCENDING)]),
            pymongo.IndexModel([("appointment_id", pymongo.ASCENDING)]),
            pymongo.IndexModel([("provider_call_id", pymongo.ASCENDING)], sparse=True),
            pymongo.IndexModel([("provider_conversation_id", pymongo.ASCENDING)], sparse=True),
            pymongo.IndexModel([("is_emergency", pymongo.ASCENDING)]),
            # Supports the admin dashboard's date-wise view + status filters in one query
            pymongo.IndexModel(
                [
                    ("start_time", pymongo.DESCENDING),
                    ("call_status", pymongo.ASCENDING),
                    ("call_type", pymongo.ASCENDING),
                ]
            ),
        ]
