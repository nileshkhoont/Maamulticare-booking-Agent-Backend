"""One-off data repair: until 2026-12, a person created from a phone number with no known name got
either the phone number copied into full_name (person_repository.get_or_create_by_phone) or the
word the agent sent when it didn't know the name ("none", as the main prompt tells it to send).
New persons now get an empty name instead; this script clears the old values so those records
match.

A record is changed only when its full_name is:
- exactly its own phone number (ignoring spaces, dashes and brackets, with or without the country
  code), or
- a placeholder that utils.validators.clean_person_name treats as "no name" ("none", "null",
  "unknown", "n/a", an unfilled {{token}}, blank text).
Real names are never touched. Only full_name is written (a targeted $set to null). Safe to re-run.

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
from app.utils.validators import clean_person_name, normalize_phone_number  # noqa: E402


def _name_is_own_phone(person: Person) -> bool:
    name = (person.full_name or "").strip()
    if not name or not re.fullmatch(r"[\d\s+\-()]+", name):
        return False
    return normalize_phone_number(name) == person.phone_number


def _name_is_placeholder(person: Person) -> bool:
    return person.full_name is not None and clean_person_name(person.full_name) is None


async def main() -> None:
    apply_changes = "--apply" in sys.argv

    await connect_db()
    try:
        persons = await Person.find(Person.is_deleted == False).to_list()  # noqa: E712
        phone_names = [p for p in persons if _name_is_own_phone(p)]
        placeholder_names = [p for p in persons if _name_is_placeholder(p)]

        for person in phone_names + placeholder_names:
            print(f"  {person.id}  {person.phone_number}  full_name {person.full_name!r} -> empty")
            if apply_changes:
                await Person.find_one(Person.id == person.id).update({"$set": {"full_name": None}})

        verb = "cleared" if apply_changes else "to clear"
        print()
        print(f"Persons checked: {len(persons)}")
        print(f"Persons {verb} (name was their own phone number): {len(phone_names)}")
        print(f"Persons {verb} (name was a placeholder like 'none'): {len(placeholder_names)}")
        if not apply_changes:
            print("\nDry run only — re-run with --apply to write these changes.")
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
