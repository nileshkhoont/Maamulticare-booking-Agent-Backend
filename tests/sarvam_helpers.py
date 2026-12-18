"""Test doubles for Sarvam: no test ever calls the real Sarvam API.

- FakeSarvam replaces the methods of the shared `sarvam_client` and records what was asked.
- outbound_payload / post_outbound_webhook build and send an Instant Outbound webhook exactly as
  Sarvam would deliver it to the URL our dispatch code generated (with a valid token).
- post_inbound_webhook signs an inbound (deployment) webhook the way Sarvam does.
"""

import hashlib
import hmac
import itertools
import json
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from httpx import AsyncClient

from app.core.config import settings
from app.core.exceptions import SarvamIntegrationError
from app.integrations.sarvam.client import sarvam_client
from app.integrations.sarvam.schemas import Attempt, TranscriptMessage
from app.integrations.sarvam.webhook_security import make_outbound_token

_attempt_ids = itertools.count(1)


@dataclass
class PlacedCall:
    app_id: str
    app_version: int
    phone_number: str
    agent_variables: dict[str, Any]
    webhook_url: str
    webhook_metadata: dict[str, Any]
    attempt_id: str = ""


@dataclass
class FakeSarvam:
    placed: list[PlacedCall] = field(default_factory=list)
    # Set to an exception instance to make the next placements fail with it.
    place_error: Exception | None = None
    # interaction_id -> transcript messages; attempt_id -> Attempt
    transcripts: dict[str, list[TranscriptMessage]] = field(default_factory=dict)
    attempts: dict[str, Attempt] = field(default_factory=dict)
    transcript_error: bool = False
    attempt_lookups: list[str] = field(default_factory=list)

    @classmethod
    def install(cls, monkeypatch) -> "FakeSarvam":
        fake = cls()
        monkeypatch.setattr(sarvam_client, "place_outbound_call", fake.place_outbound_call)
        monkeypatch.setattr(sarvam_client, "get_attempt", fake.get_attempt)
        monkeypatch.setattr(sarvam_client, "get_transcript", fake.get_transcript)
        return fake

    async def place_outbound_call(self, **kwargs) -> str:
        if self.place_error is not None:
            raise self.place_error
        attempt_id = f"attempt-{next(_attempt_ids)}"
        self.placed.append(PlacedCall(**kwargs, attempt_id=attempt_id))
        return attempt_id

    async def get_attempt(self, app_id, attempt_id, start, end):
        self.attempt_lookups.append(attempt_id)
        return self.attempts.get(attempt_id)

    async def get_transcript(self, app_id, interaction_id):
        if self.transcript_error:
            raise SarvamIntegrationError("transcript lookup failed")
        return self.transcripts.get(interaction_id, [])

    def add_transcript(self, interaction_id: str, lines: list[tuple[str, str]]) -> None:
        """lines: (role, content) with Sarvam's roles ("assistant" / "user")."""
        self.transcripts[interaction_id] = [
            TranscriptMessage(turn_id=i, role=role, content=content) for i, (role, content) in enumerate(lines)
        ]


def outbound_payload(
    attempt_id: str,
    schedule_id: str,
    attempt_number: int = 1,
    status: str = "connected",
    disposition: str | None = "SUCCESS",
    call_summary: str | None = "outcome: appointment_booked. Patient booked a visit.",
    interaction_id: str | None = None,
    duration: float | None = 45,
    transcript: list[tuple[str, str]] | None = None,
    app_id: str = "main-app",
) -> dict:
    connected = status == "connected"
    variables = None
    if connected:
        variables = {"call_ref": schedule_id}
        if disposition is not None:
            variables["disposition"] = disposition
        if call_summary is not None:
            variables["call_summary"] = call_summary
    turns = transcript if transcript is not None else [("agent", "Namaste!"), ("user", "Haa, boliye.")]
    return {
        "attempt_id": attempt_id,
        "status": status,
        "channel_info": {"channel_type": "v2v", "channel_provider": "plivo", "agent_phone_number": "test-agent-number"},
        "app_id": app_id,
        "app_version": 3,
        "duration": duration if connected else None,
        "interaction_id": (interaction_id or f"20261215/{attempt_id}") if connected else None,
        "failure_reason": None,
        "final_agent_variables": variables,
        "webhook_config": {
            "url": "ignored-in-tests",
            "metadata": {"call_schedule_id": schedule_id, "attempt_number": attempt_number},
        },
        "interaction_transcript": [{"role": r, "en_text": t} for r, t in turns] if connected else None,
    }


async def webhook_for_placed(client: AsyncClient, placed: PlacedCall, status: str = "connected", **payload_args):
    """Sarvam's webhook for a call our dispatch code placed — sent to the exact URL it generated."""
    metadata = placed.webhook_metadata
    payload = outbound_payload(
        placed.attempt_id,
        metadata["call_schedule_id"],
        attempt_number=metadata["attempt_number"],
        status=status,
        app_id=placed.app_id,
        **payload_args,
    )
    response = await client.post(
        f"{urlsplit(placed.webhook_url).path}?{urlsplit(placed.webhook_url).query}",
        content=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 200, response.text
    return response


async def post_outbound_webhook(client: AsyncClient, payload: dict, token: str | None = None):
    metadata = payload["webhook_config"]["metadata"]
    schedule_id = metadata["call_schedule_id"]
    t = token if token is not None else make_outbound_token(schedule_id, metadata["attempt_number"])
    return await client.post(
        "/api/v1/webhooks/sarvam/outbound",
        params={"s": schedule_id, "t": t},
        content=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )


def inbound_payload(
    interaction_id: str,
    phone: str,
    disposition: str | None = "SUCCESS",
    call_summary: str | None = "outcome: info_only. Caller asked about timings.",
    duration: float = 60,
    transcript: list[tuple[str, str, str | None]] | None = None,
) -> dict:
    output = {}
    if disposition is not None:
        output["disposition"] = disposition
    if call_summary is not None:
        output["call_summary"] = call_summary
    turns = transcript if transcript is not None else [("agent", "Namaste!", "નમસ્તે!"), ("user", "Hello", None)]
    return {
        "app_id": "main-app",
        "app_version": 3,
        "deployment_id": "dep-1",
        "interaction_id": interaction_id,
        "user_phone_number": phone,
        "agent_phone_number": "test-agent-number",
        "duration": duration,
        "final_agent_variables": {"call_ref": ""},
        "output_agent_variables": output,
        "start_datetime": "2026-12-15T06:00:00Z",
        "end_datetime": "2026-12-15T06:01:00Z",
        "interaction_transcript": [
            {"role": r, "en_text": en, **({"indic_text": indic} if indic else {})} for r, en, indic in turns
        ],
        "metadata": None,
    }


def sign_inbound(body: bytes, timestamp: int | None = None, secret: str | None = None) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else timestamp
    key = (secret or settings.sarvam_inbound_webhook_signing_secret or "").encode()
    digest = hmac.new(key, f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return {"Sarvam-Signature": f"sha256={digest}", "Sarvam-Timestamp": str(ts)}


async def post_inbound_webhook(client: AsyncClient, payload: dict, sign: bool = True):
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if sign:
        headers.update(sign_inbound(body))
    return await client.post("/api/v1/webhooks/sarvam/inbound", content=body, headers=headers)
