"""Applies MongoDB $jsonSchema validators (schema doc §9) as a database-level safeguard on top
of the Pydantic/Beanie validation the API already does. Safe to run repeatedly — uses collMod on
an existing collection, createCollection on a new one.
"""

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.logging import get_logger

logger = get_logger(__name__)

APPOINTMENTS_VALIDATOR = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": ["person_id", "appointment_datetime", "status", "booking_source", "created_at"],
        "properties": {
            "person_id": {"bsonType": "string"},
            "appointment_datetime": {"bsonType": "date"},
            "status": {"enum": ["booked", "rescheduled", "confirmed", "cancelled", "completed", "no_show"]},
            "booking_source": {"enum": ["inbound_call", "admin_scheduled_call", "web_enquiry_call", "whatsapp_chat"]},
        },
    }
}

CALL_SCHEDULES_VALIDATOR = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": ["person_id", "scheduled_at", "call_purpose", "requested_by", "status", "created_at"],
        "properties": {
            "person_id": {"bsonType": "string"},
            "scheduled_at": {"bsonType": "date"},
            "call_purpose": {
                "enum": [
                    "admin_scheduled",
                    "person_requested_callback",
                    "appointment_reminder_day_before",
                    "appointment_reminder_morning",
                    "web_enquiry",
                ]
            },
            "requested_by": {"enum": ["admin", "system", "person"]},
            "status": {"enum": ["pending", "in_progress", "completed", "missed", "no_response", "cancelled"]},
            # Voice platform of the latest attempt (migrated rows: edesy; new rows: sarvam).
            "provider": {"enum": ["edesy", "sarvam", None]},
        },
    }
}

CALLS_VALIDATOR = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": ["person_id", "call_type", "direction", "call_status", "created_at"],
        "properties": {
            "person_id": {"bsonType": "string"},
            "call_type": {
                "enum": ["inbound", "outbound_admin_scheduled", "outbound_reminder", "outbound_web_enquiry"]
            },
            "direction": {"enum": ["inbound", "outbound"]},
            "call_status": {"enum": ["answered", "missed", "failed", "busy", "no_answer", "line_busy"]},
            "provider": {"enum": ["edesy", "sarvam", None]},
            "is_emergency": {"bsonType": "bool"},
            "outcome": {
                "enum": [
                    "success",
                    "not_interested",
                    "callback_requested",
                    "no_decision",
                    "no_response",
                    "no_answer",
                    "voicemail",
                    "busy",
                    "failed",
                    "call_time_limit",
                    "wrong_number",
                    "do_not_call",
                    "transferred",
                    "other",
                    None,
                ]
            },
        },
    }
}

VALIDATORS = {
    "appointments": APPOINTMENTS_VALIDATOR,
    "call_schedules": CALL_SCHEDULES_VALIDATOR,
    "calls": CALLS_VALIDATOR,
}


async def apply_schema_validators(db: AsyncIOMotorDatabase) -> None:
    existing = set(await db.list_collection_names())

    for collection_name, validator in VALIDATORS.items():
        if collection_name in existing:
            await db.command(
                "collMod",
                collection_name,
                validator=validator,
                validationLevel="strict",
                validationAction="error",
            )
        else:
            await db.create_collection(
                collection_name,
                validator=validator,
                validationLevel="strict",
                validationAction="error",
            )
        logger.info("schema_validator_applied", collection=collection_name)
