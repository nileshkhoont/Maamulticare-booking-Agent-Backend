"""Adds the call records the frontend e2e tests (booking-Agent-Frontend/tests/e2e/calls.spec.ts)
look at — clearly marked test data, with fixed ids so the spec can open them directly:

- E2E_SARVAM_CALL_ID: a Sarvam call (provider "sarvam", Gujarati transcript, outcome, summary).
  Its recording is fetched through GET /calls/{id}/recording; the e2e test answers that request
  itself, so no real Sarvam API is ever called.
- E2E_EDESY_CALL_ID: an old Edesy call as the migration leaves it (provider "edesy", stored
  recording_url).

Both belong to the person with the agreed test number (+919510211376). If no person has that
number yet, one is created (E2E_PERSON_ID) and removed again with --remove; an existing person is
used as is and never changed or removed.

Usage (from the backend folder, against the database the e2e backend uses):
    python scripts/seed_e2e_calls.py            # add (running it again just refreshes them)
    python scripts/seed_e2e_calls.py --remove   # delete them again
"""

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from beanie import PydanticObjectId  # noqa: E402

from app.core.constants import CallOutcome, CallStatus, CallType, Direction, VoiceProvider  # noqa: E402
from app.db.mongodb import close_db, connect_db  # noqa: E402
from app.models.call import Call  # noqa: E402
from app.models.person import Person  # noqa: E402

TEST_PHONE = "+919510211376"
E2E_PERSON_ID = PydanticObjectId("e2e000000000000000000a00")
E2E_SARVAM_CALL_ID = PydanticObjectId("e2e000000000000000000a01")
E2E_EDESY_CALL_ID = PydanticObjectId("e2e000000000000000000a02")
E2E_PERSON_NAME = "E2E Test Patient"

SARVAM_TRANSCRIPT = "\n".join(
    [
        "agent: નમસ્તે! હું મા મલ્ટીકેર હોસ્પિટલથી બોલું છું.",
        "user: હા, બોલો.",
        "agent: તમારી એપોઇન્ટમેન્ટ સોમવારે સવારે 10 વાગ્યે બુક થઈ ગઈ છે.",
    ]
)
SARVAM_SUMMARY = "E2E test record: patient booked an appointment for Monday 10:00."
EDESY_TRANSCRIPT = "agent: Hello! This is Maa MultiCare Hospital.\nuser: Hi, I want to cancel."
EDESY_SUMMARY = "E2E test record: old Edesy call, patient cancelled."
EDESY_RECORDING_URL = "https://e2e-recordings.invalid/edesy-old-call.mp3"


async def seed() -> dict[str, str]:
    person = await Person.find_one(Person.phone_number == TEST_PHONE)
    if person is None:
        person = Person(id=E2E_PERSON_ID, phone_number=TEST_PHONE, full_name=E2E_PERSON_NAME)
        await person.insert()

    started = datetime.now(UTC) - timedelta(hours=1)
    calls = [
        Call(
            id=E2E_SARVAM_CALL_ID,
            person_id=str(person.id),
            call_type=CallType.outbound_admin_scheduled,
            direction=Direction.outbound,
            call_status=CallStatus.answered,
            start_time=started,
            end_time=started + timedelta(seconds=95),
            duration_seconds=95,
            transcript=SARVAM_TRANSCRIPT,
            transcript_summary=SARVAM_SUMMARY,
            provider=VoiceProvider.sarvam,
            provider_call_id="e2e-attempt",
            provider_conversation_id="20261215/e2e-interaction",
            outcome=CallOutcome.success,
        ),
        Call(
            id=E2E_EDESY_CALL_ID,
            person_id=str(person.id),
            call_type=CallType.inbound,
            direction=Direction.inbound,
            call_status=CallStatus.answered,
            start_time=started - timedelta(days=1),
            end_time=started - timedelta(days=1) + timedelta(seconds=40),
            duration_seconds=40,
            transcript=EDESY_TRANSCRIPT,
            transcript_summary=EDESY_SUMMARY,
            recording_url=EDESY_RECORDING_URL,
            provider=VoiceProvider.edesy,
            provider_call_id="e2e-edesy-sid",
            provider_conversation_id="e2e-edesy-conv",
            outcome=CallOutcome.not_interested,
        ),
    ]
    for call in calls:
        await Call.find_one(Call.id == call.id).delete()
        await call.insert()
    return {"person": str(person.id), "sarvam_call": str(E2E_SARVAM_CALL_ID), "edesy_call": str(E2E_EDESY_CALL_ID)}


async def remove() -> int:
    removed = 0
    for call_id in (E2E_SARVAM_CALL_ID, E2E_EDESY_CALL_ID):
        result = await Call.find_one(Call.id == call_id).delete()
        removed += result.deleted_count if result else 0
    # Only the person this script created itself (fixed id), never an existing one.
    if await Call.find(Call.person_id == str(E2E_PERSON_ID)).count() == 0:
        result = await Person.find_one(Person.id == E2E_PERSON_ID).delete()
        removed += result.deleted_count if result else 0
    return removed


async def main(remove_records: bool) -> None:
    await connect_db()
    try:
        if remove_records:
            print(f"Removed {await remove()} e2e test record(s).")
        else:
            for name, record_id in (await seed()).items():
                print(f"{name}: {record_id}")
    finally:
        await close_db()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--remove", action="store_true", help="delete the e2e test records again")
    asyncio.run(main(parser.parse_args().remove))
