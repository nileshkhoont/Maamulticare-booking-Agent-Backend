"""Idempotent migration script to update the unique slot index on Appointments.

Replaces the partial unique index on appointment_datetime to include the "confirmed" status:
partialFilterExpression: {"status": {"$in": ["booked", "rescheduled", "confirmed"]}}

Usage:
    python scripts/migrate_confirmed_index.py
"""

import asyncio
import sys
from pathlib import Path

# Ensure app is in pythonpath
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ASCENDING, IndexModel

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


async def migrate_index() -> None:
    print(f"Connecting to MongoDB at {settings.mongodb_uri} (db: {settings.mongodb_db_name})...")
    client = AsyncIOMotorClient(settings.mongodb_uri)
    db = client[settings.mongodb_db_name]
    appointments_col = db["appointments"]

    # Inspect current indexes
    indexes = await appointments_col.index_information()
    target_index_name = "appointment_datetime_1"
    existing_index = indexes.get(target_index_name)

    needs_drop = False
    if existing_index:
        pfe = existing_index.get("partialFilterExpression", {})
        status_filter = pfe.get("status", {})
        status_in = status_filter.get("$in", []) if isinstance(status_filter, dict) else []
        print(f"Found existing index '{target_index_name}' with status in filter: {status_in}")
        if "confirmed" not in status_in:
            needs_drop = True
            print(f"Existing index lacks 'confirmed' status. Will drop and recreate.")
        else:
            print("Existing index already contains 'confirmed' in partialFilterExpression. No drop needed.")
    else:
        print(f"Index '{target_index_name}' does not exist yet. Will create.")

    if needs_drop:
        print(f"Dropping index '{target_index_name}'...")
        await appointments_col.drop_index(target_index_name)
        print(f"Successfully dropped index '{target_index_name}'.")

    # Create / ensure new index
    expected_pfe = {"status": {"$in": ["booked", "rescheduled", "confirmed"]}}
    print(f"Creating unique index '{target_index_name}' with partialFilterExpression: {expected_pfe}...")
    new_index = IndexModel(
        [("appointment_datetime", ASCENDING)],
        name=target_index_name,
        unique=True,
        partialFilterExpression=expected_pfe,
    )
    await appointments_col.create_indexes([new_index])
    print(f"Migration completed successfully! Index '{target_index_name}' is up to date.")
    client.close()


if __name__ == "__main__":
    asyncio.run(migrate_index())
