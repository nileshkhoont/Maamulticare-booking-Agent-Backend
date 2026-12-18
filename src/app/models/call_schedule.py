from datetime import datetime

import pymongo

from app.core.constants import CallPurpose, CallScheduleStatus, RequestedBy, VoiceProvider
from app.db.base import TimestampedDocument


class CallSchedule(TimestampedDocument):
    person_id: str  # ref persons._id
    appointment_id: str | None = None  # ref appointments._id
    appointment_datetime: datetime | None = None  # denormalized copy for queue ordering
    scheduled_at: datetime
    call_purpose: CallPurpose
    requested_by: RequestedBy
    source_call_id: str | None = None  # ref calls._id — person-requested callback origin
    admin_instructions: str | None = None
    # Free-text note for the ADMIN's own reference (the dashboard's "Notes" field). Never sent to
    # the AI agent — unlike admin_instructions above, which is fed into the call context.
    notes: str | None = None
    status: CallScheduleStatus = CallScheduleStatus.pending
    attempt_number: int = 1
    created_by: str | None = None  # ref admins._id, null if system/agent-generated
    # Which voice platform placed the latest attempt: "edesy" (migrated) or "sarvam".
    provider: VoiceProvider | None = None
    # The platform's id for the latest attempt (Sarvam: attempt_id), set once the call is placed —
    # how workers/tasks/call_status_check_task.py finds it in Sarvam's attempts list.
    provider_call_id: str | None = None
    # The platform's conversation id (Sarvam: interaction_id), once known from the call's result.
    provider_conversation_id: str | None = None
    # When outbound_call_task claimed this row (pending -> in_progress). The stuck-schedule sweep
    # measures "in progress too long" from THIS, not from updated_at — updated_at is only ever set
    # at creation (nothing bumps it on save), so a call scheduled hours ahead looked "stuck" the
    # moment it was dispatched and got swept to missed while the patient was still on the line.
    dispatched_at: datetime | None = None

    class Settings(TimestampedDocument.Settings):
        name = "call_schedules"
        indexes = [
            # Core queue-worker index — "give me all pending calls due now"
            pymongo.IndexModel([("status", pymongo.ASCENDING), ("scheduled_at", pymongo.ASCENDING)]),
            pymongo.IndexModel([("person_id", pymongo.ASCENDING)]),
            pymongo.IndexModel([("source_call_id", pymongo.ASCENDING)], sparse=True),
            pymongo.IndexModel([("provider_call_id", pymongo.ASCENDING)], sparse=True),
            # Unique partial index for reminder schedules to prevent duplicate attempts
            pymongo.IndexModel(
                [
                    ("appointment_id", pymongo.ASCENDING),
                    ("call_purpose", pymongo.ASCENDING),
                    ("attempt_number", pymongo.ASCENDING),
                ],
                unique=True,
                partialFilterExpression={
                    "call_purpose": {
                        "$in": [
                            "appointment_reminder_day_before",
                            "appointment_reminder_morning",
                        ]
                    }
                },
            ),
        ]
