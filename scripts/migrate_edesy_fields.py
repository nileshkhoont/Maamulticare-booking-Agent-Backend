"""Moves the old Edesy-named database fields to the provider-neutral ones (plan D10), and back.

Forward (run once, right after deploying the Sarvam version):
- calls, call_schedules: edesy_call_id -> provider_call_id, edesy_conversation_id ->
  provider_conversation_id, and provider = "edesy" on every record that has no provider yet;
  the edesy_* fields are removed.
- appointments: pending_edesy_call_id -> pending_call_ref.
- indexes: the old calls.edesy_call_id index is dropped; the provider_call_id /
  provider_conversation_id indexes are created (the app creates them too at start-up).
A value already in a new field is never overwritten, so running it twice changes nothing.

Reverse (--reverse, for a rollback to the last Edesy version — plan 11.3):
- records with provider = "edesy" get their edesy_* fields back and lose the new ones;
- appointments' pending_call_ref goes back to pending_edesy_call_id;
- records created on Sarvam (provider = "sarvam") are left in place and listed.

Counts are printed before and after. The database's jsonSchema validators are applied by the app
itself at start-up (db/init_db.py), so they are not touched here.

Usage (from the backend folder, with the same .env as the app):
    python scripts/migrate_edesy_fields.py            # forward
    python scripts/migrate_edesy_fields.py --reverse  # rollback
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase  # noqa: E402
from pymongo import ASCENDING  # noqa: E402

from app.core.config import settings  # noqa: E402

CALL_COLLECTIONS = ("calls", "call_schedules")
OLD_INDEX = ("calls", "edesy_call_id_1")
NEW_INDEXES = (
    ("calls", "provider_call_id"),
    ("calls", "provider_conversation_id"),
    ("call_schedules", "provider_call_id"),
)


async def counts(db: AsyncIOMotorDatabase) -> dict[str, int]:
    result: dict[str, int] = {}
    for name in CALL_COLLECTIONS:
        col = db[name]
        result[f"{name}.edesy_call_id"] = await col.count_documents({"edesy_call_id": {"$exists": True}})
        result[f"{name}.edesy_conversation_id"] = await col.count_documents(
            {"edesy_conversation_id": {"$exists": True}}
        )
        result[f"{name}.provider=edesy"] = await col.count_documents({"provider": "edesy"})
        result[f"{name}.provider=sarvam"] = await col.count_documents({"provider": "sarvam"})
        result[f"{name}.no_provider"] = await col.count_documents({"provider": None})
    appointments = db["appointments"]
    result["appointments.pending_edesy_call_id"] = await appointments.count_documents(
        {"pending_edesy_call_id": {"$exists": True}}
    )
    result["appointments.pending_call_ref"] = await appointments.count_documents(
        {"pending_call_ref": {"$exists": True}}
    )
    return result


async def migrate_forward(db: AsyncIOMotorDatabase) -> dict[str, int]:
    changed: dict[str, int] = {}
    for name in CALL_COLLECTIONS:
        result = await db[name].update_many(
            # No provider yet = every record written before the switch.
            {"provider": None},
            [
                {
                    "$set": {
                        "provider": "edesy",
                        "provider_call_id": {"$ifNull": ["$provider_call_id", "$edesy_call_id"]},
                        "provider_conversation_id": {
                            "$ifNull": ["$provider_conversation_id", "$edesy_conversation_id"]
                        },
                    }
                },
                {"$unset": ["edesy_call_id", "edesy_conversation_id"]},
            ],
        )
        changed[name] = result.modified_count
        # Any record that already had a provider but still carries old fields (e.g. a partial run).
        leftover = await db[name].update_many(
            {
                "provider": {"$ne": None},
                "$or": [{"edesy_call_id": {"$exists": True}}, {"edesy_conversation_id": {"$exists": True}}],
            },
            [
                {
                    "$set": {
                        "provider_call_id": {"$ifNull": ["$provider_call_id", "$edesy_call_id"]},
                        "provider_conversation_id": {
                            "$ifNull": ["$provider_conversation_id", "$edesy_conversation_id"]
                        },
                    }
                },
                {"$unset": ["edesy_call_id", "edesy_conversation_id"]},
            ],
        )
        changed[name] += leftover.modified_count

    result = await db["appointments"].update_many(
        {"pending_edesy_call_id": {"$exists": True}},
        [
            {"$set": {"pending_call_ref": {"$ifNull": ["$pending_call_ref", "$pending_edesy_call_id"]}}},
            {"$unset": "pending_edesy_call_id"},
        ],
    )
    changed["appointments"] = result.modified_count

    collection, index_name = OLD_INDEX
    if index_name in await db[collection].index_information():
        await db[collection].drop_index(index_name)
    for collection, field in NEW_INDEXES:
        await db[collection].create_index([(field, ASCENDING)], sparse=True)
    return changed


async def migrate_reverse(db: AsyncIOMotorDatabase) -> tuple[dict[str, int], dict[str, list[str]]]:
    changed: dict[str, int] = {}
    sarvam_ids: dict[str, list[str]] = {}
    for name in CALL_COLLECTIONS:
        result = await db[name].update_many(
            {"provider": "edesy"},
            [
                {
                    "$set": {
                        "edesy_call_id": {"$ifNull": ["$edesy_call_id", "$provider_call_id"]},
                        "edesy_conversation_id": {
                            "$ifNull": ["$edesy_conversation_id", "$provider_conversation_id"]
                        },
                    }
                },
                {"$unset": ["provider", "provider_call_id", "provider_conversation_id"]},
            ],
        )
        changed[name] = result.modified_count
        sarvam_ids[name] = [str(doc["_id"]) async for doc in db[name].find({"provider": "sarvam"}, {"_id": 1})]

    result = await db["appointments"].update_many(
        {"pending_call_ref": {"$exists": True}},
        [
            {"$set": {"pending_edesy_call_id": {"$ifNull": ["$pending_edesy_call_id", "$pending_call_ref"]}}},
            {"$unset": "pending_call_ref"},
        ],
    )
    changed["appointments"] = result.modified_count

    # The previous version creates its own edesy_call_id index at start-up.
    for collection, field in NEW_INDEXES:
        index_name = f"{field}_1"
        if index_name in await db[collection].index_information():
            await db[collection].drop_index(index_name)
    return changed, sarvam_ids


def _print_counts(title: str, values: dict[str, int]) -> None:
    print(title)
    for key, value in values.items():
        print(f"  {key}: {value}")


async def main(reverse: bool) -> None:
    # Only the database name is printed — the connection string can contain credentials.
    print(f"Database: {settings.mongodb_db_name}")
    client = AsyncIOMotorClient(settings.mongodb_uri)
    db = client[settings.mongodb_db_name]
    try:
        _print_counts("Before:", await counts(db))
        if reverse:
            changed, sarvam_ids = await migrate_reverse(db)
            _print_counts("Records changed (reverse):", changed)
            for name, ids in sarvam_ids.items():
                print(f"Left in place, made on Sarvam ({name}): {len(ids)}")
                for record_id in ids:
                    print(f"  {record_id}")
        else:
            _print_counts("Records changed (forward):", await migrate_forward(db))
        _print_counts("After:", await counts(db))
    finally:
        client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reverse", action="store_true", help="move the values back to the edesy_* fields")
    asyncio.run(main(parser.parse_args().reverse))
