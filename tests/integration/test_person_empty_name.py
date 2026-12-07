"""A person whose name isn't known yet is stored with an empty name (full_name None), never with
the phone number copied into full_name. With the phone number as the name, identify_person
reported the name as already known, so the agent skipped asking for it and booked under the
phone number.
"""

import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.models.person import Person
from app.repositories.person_repository import person_repository
from app.utils.validators import clean_person_name

TOOL_HEADERS = {"X-Tool-Secret": settings.agent_tool_secret}


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", "none", "None", " NONE ", "null", "unknown", "n/a", "{{full_name}}"],
)
def test_clean_person_name_treats_placeholders_as_no_name(value):
    assert clean_person_name(value) is None


def test_clean_person_name_keeps_a_real_name():
    assert clean_person_name("  Harsh ") == "Harsh"
    assert clean_person_name("Nonee") == "Nonee"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phone_number", "body_name"),
    [
        ("+919800000101", "none"),  # what the main prompt tells the agent to send
        ("+919800000102", ""),
        ("+919800000103", "{{full_name}}"),  # Edesy's unfilled-parameter token
        ("+919800000104", None),  # key left out entirely
    ],
)
async def test_identify_person_new_caller_gets_an_empty_name(
    client: AsyncClient, phone_number: str, body_name: str | None
):
    body = {"phone_number": phone_number}
    if body_name is not None:
        body["full_name"] = body_name
    response = await client.post("/api/v1/agent-tools/identify-person", json=body, headers=TOOL_HEADERS)

    assert response.status_code == 200
    assert response.json()["data"]["full_name"] is None
    person = await Person.find_one(Person.phone_number == phone_number)
    assert person is not None
    assert person.full_name is None


@pytest.mark.asyncio
async def test_identify_person_new_caller_with_a_real_name_keeps_it(client: AsyncClient):
    response = await client.post(
        "/api/v1/agent-tools/identify-person",
        json={"phone_number": "+919800000105", "full_name": "Asha"},
        headers=TOOL_HEADERS,
    )
    assert response.json()["data"]["full_name"] == "Asha"


@pytest.mark.asyncio
async def test_webhook_style_creation_without_a_name_stores_no_name():
    """The inbound call.ended webhook creates the person with the phone number only."""
    person = await person_repository.get_or_create_by_phone("9800000106")
    assert person.phone_number == "+919800000106"
    assert person.full_name is None


@pytest.mark.asyncio
async def test_placeholder_never_overwrites_a_real_name():
    person = Person(phone_number="+919800000107", full_name="Harsh")
    await person.insert()

    for placeholder in ("none", "", "{{full_name}}", "null"):
        await person_repository.apply_name_if_given(person, placeholder)

    assert (await Person.get(person.id)).full_name == "Harsh"


@pytest.mark.asyncio
async def test_a_real_name_fills_an_empty_name_later():
    """What happens when the caller gives their name and the agent books."""
    person = await person_repository.get_or_create_by_phone("+919800000108", "none")
    assert person.full_name is None

    await person_repository.apply_name_if_given(person, "Meera")

    assert (await Person.get(person.id)).full_name == "Meera"
