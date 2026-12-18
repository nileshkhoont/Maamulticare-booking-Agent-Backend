"""Sarvam Samvaad request/response and webhook shapes — only the fields this backend uses, all
lenient (unknown fields ignored, most fields optional) so an added or missing field on Sarvam's side
is logged by the caller instead of failing the whole request.

Sources (fetched 2026-12-15):
- Instant outbound create / webhook: docs.sarvam.ai/api-reference/instant-outbound/{create,webhook-payload}
- Inbound (deployment) webhook: docs.sarvam.ai/voice-agents/api/deployments/webhooks/webhook-payload
- Attempts / transcripts: docs.sarvam.ai/voice-agents/api/analytics/{attempts,transcripts}
"""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore")


class OutboundCallResponse(_Lenient):
    attempt_id: str


class TranscriptTurn(_Lenient):
    """One line of a webhook's interaction_transcript. role is "agent" or "user"; en_text is the
    English (translated) text; indic_text, inbound webhooks only, is the original language."""

    role: str | None = None
    en_text: str | None = None
    indic_text: str | None = None


class WebhookConfigEcho(_Lenient):
    url: str | None = None
    metadata: dict[str, Any] | None = None


class OutboundWebhookPayload(_Lenient):
    """Sent once per instant-outbound attempt, connected or not. Unsigned by Sarvam — our own
    token in the URL is checked instead (webhook_security.verify_outbound_token)."""

    attempt_id: str
    status: str  # connected / no_answer / busy / failed
    app_id: str | None = None
    app_version: int | None = None
    duration: float | None = None  # seconds; null when not connected
    interaction_id: str | None = None  # null when not connected
    failure_reason: str | None = None
    final_agent_variables: dict[str, Any] | None = None
    webhook_config: WebhookConfigEcho | None = None
    interaction_transcript: list[TranscriptTurn] | None = None


class InboundWebhookPayload(_Lenient):
    """Sent after each inbound call handled by a deployment (signed — see webhook_security)."""

    app_id: str | None = None
    app_version: int | None = None
    deployment_id: str | None = None
    interaction_id: str | None = None
    user_phone_number: str | None = None
    agent_phone_number: str | None = None
    duration: float | None = None
    final_agent_variables: dict[str, Any] | None = None
    output_agent_variables: dict[str, Any] | None = None
    start_datetime: datetime | None = None
    end_datetime: datetime | None = None
    interaction_transcript: list[TranscriptTurn] | None = None
    metadata: dict[str, Any] | None = None


class Attempt(_Lenient):
    """One row of the analytics attempts list. start/end are UTC without an offset."""

    attempt_id: str | None = None
    interaction_id: str | None = None
    connectivity_status: str | None = None  # connected / no_answer / failed (examples)
    failure_reason: str | None = None  # NO_FAILURE_REASON when nothing failed
    ended_by: str | None = None
    duration_in_seconds: float | None = None
    start_datetime: datetime | None = None
    end_datetime: datetime | None = None
    agent_variables: dict[str, Any] | None = None
    channel_direction: str | None = None
    app_version: int | None = None
    deployment_id: str | None = None


class TranscriptMessage(_Lenient):
    """One message from GET /transcripts/{interaction_id}: role is "assistant" or "user",
    content is the original-language text."""

    turn_id: int | str | None = None
    role: str | None = None
    content: str | None = None
    language_name: str | None = None
