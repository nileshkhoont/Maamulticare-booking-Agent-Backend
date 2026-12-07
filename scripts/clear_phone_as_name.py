"""One-off data repair: until 2026-12, a person created from a phone number with no known name got
the phone number copied into full_name (person_repository.get_or_create_by_phone). New persons now
get an empty name instead; this script clears the old copies so those records match.

A record is changed only when its full_name, ignoring spaces, dashes and brackets, is exactly its
own phone number (with or without the country code). Real names are never touched. Only
full_name is written (a targeted $set to null). Safe to re-run.

Usage: python scripts/clear_phone_as_name.py [--apply]
(dry-run by default — prints what it would change; pass --apply to actually write)
"""

import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app.db.mongodb import close_db, connect_db  # noqa: E402
from app.models.person import Person  # noqa: E402
from app.utils.validators import normalize_phone_number  # noqa: E402


def _name_is_own_phone(person: Person) -> bool:
    name = (person.full_name or "").strip()
    if not name or not re.fullmatch(r"[\d\s+\-()]+", name):
        return False
    return normalize_phone_number(name) == person.phone_number


async def main() -> None:
    apply_changes = "--apply" in sys.argv

    await connect_db()
    try:
        persons = await Person.find(Person.is_deleted == False).to_list()  # noqa: E712
        to_fix = [p for p in persons if _name_is_own_phone(p)]

        for person in to_fix:
            print(f"  {person.id}  {person.phone_number}  full_name {person.full_name!r} -> empty")
            if apply_changes:
                await Person.find_one(Person.id == person.id).update({"$set": {"full_name": None}})

        print()
        print(f"Persons checked: {len(persons)}")
        print(f"Persons {'cleared' if apply_changes else 'to clear'} (name was their own phone number): {len(to_fix)}")
        if not apply_changes:
            print("\nDry run only — re-run with --apply to write these changes.")
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
