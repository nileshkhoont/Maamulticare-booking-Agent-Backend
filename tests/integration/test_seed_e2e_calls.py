"""scripts/seed_e2e_calls.py: the frontend e2e test records can be added, refreshed and removed
without touching anything else."""

import importlib.util
from pathlib import Path

import pytest
from httpx import AsyncClient

from app.models.call import Call
from app.models.person import Person

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "seed_e2e_calls.py"
_spec = importlib.util.spec_from_file_location("seed_e2e_calls", _SCRIPT)
seed_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed_script)


@pytest.mark.asyncio
async def test_seed_creates_one_sarvam_and_one_old_edesy_call(client: AsyncClient, auth_headers: dict):
    ids = await seed_script.seed()

    sarvam = (await client.get(f"/api/v1/calls/{ids['sarvam_call']}", headers=auth_headers)).json()
    assert sarvam["provider"] == "sarvam"
    assert sarvam["outcome"] == "success"
    assert sarvam["recording_url"] is None
    assert "નમસ્તે" in sarvam["transcript"]
    edesy = (await client.get(f"/api/v1/calls/{ids['edesy_call']}", headers=auth_headers)).json()
    assert edesy["provider"] == "edesy"
    assert edesy["recording_url"] == seed_script.EDESY_RECORDING_URL

    person = await Person.get(ids["person"])
    assert person.phone_number == "+919510211376"


@pytest.mark.asyncio
async def test_seed_twice_keeps_one_copy_and_remove_deletes_only_its_records():
    other = Call(person_id="someone", call_type="inbound", direction="inbound", call_status="answered")
    await other.insert()

    await seed_script.seed()
    await seed_script.seed()
    assert await Call.find(Call.person_id == str(seed_script.E2E_PERSON_ID)).count() == 2

    assert await seed_script.remove() == 3  # 2 calls + the person it created
    assert await Call.get(seed_script.E2E_SARVAM_CALL_ID) is None
    assert await Person.get(seed_script.E2E_PERSON_ID) is None
    assert await Call.get(other.id) is not None


@pytest.mark.asyncio
async def test_an_existing_person_with_the_test_number_is_used_and_never_removed():
    existing = Person(phone_number="+919510211376", full_name="Real Test Person")
    await existing.insert()

    ids = await seed_script.seed()
    assert ids["person"] == str(existing.id)

    await seed_script.remove()
    kept = await Person.get(existing.id)
    assert kept is not None and kept.full_name == "Real Test Person"
