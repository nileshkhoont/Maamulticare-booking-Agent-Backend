"""scripts/migrate_edesy_fields.py: moving the Edesy-named fields to the provider-neutral ones (plan
D10) and back for a rollback — run here against the test database with the app's own validators."""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest
from bson import ObjectId

from app.core.config import settings
from app.db.init_db import apply_schema_validators
from app.db.mongodb import get_database

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "migrate_edesy_fields.py"
_spec = importlib.util.spec_from_file_location("migrate_edesy_fields", _SCRIPT)
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)


async def _seed(db):
    """Records as the Edesy version left them, plus one already written by the Sarvam version."""
    await apply_schema_validators(db)
    await db["calls"].create_index("edesy_call_id", name="edesy_call_id_1")
    ids = {name: ObjectId() for name in ("call", "call_no_conv", "schedule", "sarvam_call", "apt", "apt_plain")}
    await db["calls"].insert_many(
        [
            {
                "_id": ids["call"],
                "person_id": "p1",
                "call_type": "outbound_admin_scheduled",
                "direction": "outbound",
                "call_status": "answered",
                "created_at": NOW,
                "edesy_call_id": "sid-1",
                "edesy_conversation_id": "conv-1",
                "recording_url": "https://edesy.example/rec-1.mp3",
            },
            {
                "_id": ids["call_no_conv"],
                "person_id": "p1",
                "call_type": "inbound",
                "direction": "inbound",
                "call_status": "answered",
                "created_at": NOW,
                "edesy_call_id": "sid-2",
            },
            {
                "_id": ids["sarvam_call"],
                "person_id": "p2",
                "call_type": "inbound",
                "direction": "inbound",
                "call_status": "answered",
                "created_at": NOW,
                "provider": "sarvam",
                "provider_call_id": None,
                "provider_conversation_id": "20261215/abc",
            },
        ]
    )
    await db["call_schedules"].insert_one(
        {
            "_id": ids["schedule"],
            "person_id": "p1",
            "scheduled_at": NOW,
            "call_purpose": "admin_scheduled",
            "requested_by": "admin",
            "status": "completed",
            "created_at": NOW,
            "edesy_call_id": "sid-1",
            "edesy_conversation_id": "conv-1",
        }
    )
    await db["appointments"].insert_many(
        [
            {
                "_id": ids["apt"],
                "person_id": "p1",
                "appointment_datetime": NOW,
                "status": "booked",
                "booking_source": "inbound_call",
                "created_at": NOW,
                "pending_edesy_call_id": "sid-1",
            },
            {
                "_id": ids["apt_plain"],
                "person_id": "p1",
                "appointment_datetime": NOW,
                "status": "cancelled",
                "booking_source": "inbound_call",
                "created_at": NOW,
            },
        ]
    )
    return ids


async def _snapshot(db) -> dict:
    return {
        name: sorted([doc async for doc in db[name].find()], key=lambda d: str(d["_id"]))
        for name in ("calls", "call_schedules", "appointments")
    }


@pytest.mark.asyncio
async def test_forward_moves_every_edesy_field_to_the_new_names():
    db = get_database()
    ids = await _seed(db)

    changed = await migration.migrate_forward(db)

    assert changed == {"calls": 2, "call_schedules": 1, "appointments": 1}
    call = await db["calls"].find_one({"_id": ids["call"]})
    assert call["provider"] == "edesy"
    assert call["provider_call_id"] == "sid-1"
    assert call["provider_conversation_id"] == "conv-1"
    assert call["recording_url"] == "https://edesy.example/rec-1.mp3"  # old recordings stay playable
    assert "edesy_call_id" not in call and "edesy_conversation_id" not in call

    no_conv = await db["calls"].find_one({"_id": ids["call_no_conv"]})
    assert no_conv["provider_call_id"] == "sid-2"
    assert no_conv.get("provider_conversation_id") is None

    schedule = await db["call_schedules"].find_one({"_id": ids["schedule"]})
    assert (schedule["provider"], schedule["provider_call_id"], schedule["provider_conversation_id"]) == (
        "edesy",
        "sid-1",
        "conv-1",
    )
    assert "edesy_call_id" not in schedule

    apt = await db["appointments"].find_one({"_id": ids["apt"]})
    assert apt["pending_call_ref"] == "sid-1"
    assert "pending_edesy_call_id" not in apt
    assert "pending_call_ref" not in await db["appointments"].find_one({"_id": ids["apt_plain"]})

    sarvam = await db["calls"].find_one({"_id": ids["sarvam_call"]})
    assert sarvam["provider"] == "sarvam"
    assert sarvam["provider_conversation_id"] == "20261215/abc"

    call_indexes = await db["calls"].index_information()
    assert "edesy_call_id_1" not in call_indexes
    assert call_indexes["provider_call_id_1"].get("sparse") is True
    assert call_indexes["provider_conversation_id_1"].get("sparse") is True
    assert "provider_call_id_1" in await db["call_schedules"].index_information()

    after = await migration.counts(db)
    assert after["calls.edesy_call_id"] == 0
    assert after["call_schedules.edesy_conversation_id"] == 0
    assert after["calls.no_provider"] == 0
    assert after["appointments.pending_edesy_call_id"] == 0


@pytest.mark.asyncio
async def test_running_forward_twice_changes_nothing_the_second_time():
    db = get_database()
    await _seed(db)
    await migration.migrate_forward(db)
    once = await _snapshot(db)

    changed = await migration.migrate_forward(db)

    assert changed == {"calls": 0, "call_schedules": 0, "appointments": 0}
    assert await _snapshot(db) == once


@pytest.mark.asyncio
async def test_forward_never_overwrites_a_value_already_in_a_new_field():
    """A partly migrated record keeps its new value; only the leftover old field is removed."""
    db = get_database()
    await apply_schema_validators(db)
    _id = ObjectId()
    await db["call_schedules"].insert_one(
        {
            "_id": _id,
            "person_id": "p1",
            "scheduled_at": NOW,
            "call_purpose": "admin_scheduled",
            "requested_by": "admin",
            "status": "completed",
            "created_at": NOW,
            "provider": "edesy",
            "provider_call_id": "kept",
            "edesy_call_id": "old",
            "edesy_conversation_id": "conv-old",
        }
    )

    await migration.migrate_forward(db)

    doc = await db["call_schedules"].find_one({"_id": _id})
    assert doc["provider_call_id"] == "kept"
    assert doc["provider_conversation_id"] == "conv-old"
    assert "edesy_call_id" not in doc and "edesy_conversation_id" not in doc


@pytest.mark.asyncio
async def test_reverse_restores_the_edesy_records_exactly_and_leaves_sarvam_ones():
    db = get_database()
    ids = await _seed(db)
    before = await _snapshot(db)
    await migration.migrate_forward(db)

    changed, sarvam_ids = await migration.migrate_reverse(db)

    assert changed == {"calls": 2, "call_schedules": 1, "appointments": 1}
    assert sarvam_ids == {"calls": [str(ids["sarvam_call"])], "call_schedules": []}
    after = await _snapshot(db)
    for name in ("call_schedules", "appointments"):
        assert after[name] == before[name]
    assert after["calls"] == before["calls"]
    assert "provider_call_id_1" not in await db["calls"].index_information()


@pytest.mark.asyncio
async def test_main_prints_counts_and_never_the_connection_string(capsys):
    db = get_database()
    await _seed(db)

    await migration.main(reverse=False)

    out = capsys.readouterr().out
    assert f"Database: {settings.mongodb_db_name}" in out
    assert settings.mongodb_uri not in out
    assert "calls.edesy_call_id: 2" in out  # before
    assert "calls.edesy_call_id: 0" in out  # after
