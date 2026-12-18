"""The only place in the codebase that talks to Sarvam Samvaad's REST API (apps.sarvam.ai).

Sarvam owns the whole voice pipeline (telephony, STT, LLM, TTS, transcript, recording). This
client places outbound calls (Instant Outbound) and reads results back (analytics: attempts,
transcripts, recordings). Auth is the `X-API-Key` header on every request.

Instant Outbound has no idempotency key, so a call placement is NEVER retried here: a request
that may have reached Sarvam (timed out after sending, or a 5xx) raises
SarvamPlacementUncertainError and the caller leaves the call to its webhook / the stuck-call sweep
instead of risking a second call to the same patient (plan D11). Read-only requests are retried a
few times on 429/503/504.
"""

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import settings
from app.core.exceptions import SarvamIntegrationError, SarvamPlacementUncertainError
from app.core.logging import get_logger
from app.integrations.sarvam.schemas import Attempt, OutboundCallResponse, TranscriptMessage

logger = get_logger(__name__)

RETRYABLE_STATUS_CODES = {429, 503, 504}
MAX_READ_RETRIES = 3
BASE_BACKOFF_SECONDS = 1.0
TIMEOUT_SECONDS = 30.0


def _iso_utc(value: datetime) -> str:
    """ISO 8601 with an explicit offset, as the analytics API requires."""
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return aware.isoformat()


@dataclass
class RecordingStream:
    """An open recording download: iterate `chunks()` and always `aclose()` afterwards."""

    response: httpx.Response
    client: httpx.AsyncClient

    @property
    def media_type(self) -> str:
        return self.response.headers.get("content-type", "audio/wav")

    async def chunks(self):
        async for chunk in self.response.aiter_bytes():
            yield chunk

    async def aclose(self) -> None:
        await self.response.aclose()
        await self.client.aclose()


class SarvamClient:
    def _require(self) -> tuple[str, str, str]:
        missing = [
            name
            for name, value in (
                ("SARVAM_API_KEY", settings.sarvam_api_key),
                ("SARVAM_ORG_ID", settings.sarvam_org_id),
                ("SARVAM_WORKSPACE_ID", settings.sarvam_workspace_id),
            )
            if not value
        ]
        if missing:
            raise SarvamIntegrationError(f"Voice agent is not configured — set {', '.join(missing)}")
        return settings.sarvam_api_key, settings.sarvam_org_id, settings.sarvam_workspace_id  # type: ignore[return-value]

    def _headers(self, api_key: str) -> dict[str, str]:
        return {"X-API-Key": api_key, "Content-Type": "application/json"}

    @property
    def _base(self) -> str:
        return settings.sarvam_base_url.rstrip("/")

    async def place_outbound_call(
        self,
        *,
        app_id: str,
        app_version: int,
        phone_number: str,
        agent_variables: dict[str, Any],
        webhook_url: str,
        webhook_metadata: dict[str, Any],
    ) -> str:
        """Places one call and returns Sarvam's attempt_id. Never retried (see module docstring).

        Raises SarvamIntegrationError when the call was certainly NOT placed (a 4xx answer, or the
        connection never opened) and SarvamPlacementUncertainError when it may have been.
        """
        api_key, org_id, workspace_id = self._require()
        if not settings.sarvam_connection_id or not settings.sarvam_agent_phone_number:
            raise SarvamIntegrationError(
                "Voice agent is not configured — set SARVAM_CONNECTION_ID and SARVAM_AGENT_PHONE_NUMBER"
            )
        url = f"{self._base}/outbounds/v1/orgs/{org_id}/workspaces/{workspace_id}/outbounds"
        body = {
            "app_config": {
                "app_id": app_id,
                "app_version": app_version,
                "connection_config": {
                    "connection_id": settings.sarvam_connection_id,
                    "agent_phone_number": settings.sarvam_agent_phone_number,
                },
                "agent_variables": agent_variables,
            },
            "user_config": {"user_phone_number": phone_number},
            "webhook_config": {"url": webhook_url, "metadata": webhook_metadata},
        }
        # Variables and the webhook URL (it carries a token) are not logged.
        logger.info("sarvam_place_call_request", app_id=app_id, app_version=app_version, metadata=webhook_metadata)
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
                response = await client.post(url, json=body, headers=self._headers(api_key))
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # The request never reached Sarvam — safe to treat as not placed.
            raise SarvamIntegrationError(f"Voice agent API unreachable: {exc}") from exc
        except httpx.RequestError as exc:
            logger.error("sarvam_place_call_uncertain", error=str(exc), metadata=webhook_metadata)
            raise SarvamPlacementUncertainError(f"Voice agent API did not answer: {exc}") from exc

        if response.status_code >= 500:
            logger.error(
                "sarvam_place_call_uncertain", status_code=response.status_code, body=response.text[:2000]
            )
            raise SarvamPlacementUncertainError(f"Voice agent API returned {response.status_code}")
        if response.status_code >= 400:
            logger.error("sarvam_place_call_failed", status_code=response.status_code, body=response.text[:2000])
            raise SarvamIntegrationError(
                f"Voice agent API returned {response.status_code}: {response.text[:500]}"
            )
        try:
            result = OutboundCallResponse.model_validate(response.json())
        except ValueError as exc:
            # Sarvam accepted it (2xx) but the body is unreadable: the call may well be ringing.
            logger.error("sarvam_place_call_bad_response", body=response.text[:2000])
            raise SarvamPlacementUncertainError("Voice agent API returned an unreadable response") from exc
        logger.info("sarvam_place_call_response", attempt_id=result.attempt_id, metadata=webhook_metadata)
        return result.attempt_id

    async def _get(self, path: str, params: dict[str, Any] | None = None, not_found_ok: bool = False) -> httpx.Response | None:
        api_key, _, _ = self._require()
        url = f"{self._base}{path}"
        attempt = 0
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            while True:
                attempt += 1
                try:
                    response = await client.get(url, params=params, headers=self._headers(api_key))
                except httpx.RequestError as exc:
                    if attempt > MAX_READ_RETRIES:
                        raise SarvamIntegrationError(f"Voice agent API request failed: {exc}") from exc
                    await asyncio.sleep(BASE_BACKOFF_SECONDS * attempt)
                    continue
                if response.status_code == 404 and not_found_ok:
                    return None
                if response.status_code in RETRYABLE_STATUS_CODES and attempt <= MAX_READ_RETRIES:
                    await asyncio.sleep(BASE_BACKOFF_SECONDS * attempt)
                    continue
                if response.status_code >= 400:
                    logger.error("sarvam_request_failed", path=path, status_code=response.status_code, body=response.text[:2000])
                    raise SarvamIntegrationError(f"Voice agent API returned {response.status_code}")
                return response

    def _analytics_path(self, app_id: str, suffix: str) -> str:
        _, org_id, workspace_id = self._require()
        return f"/analytics/v1/{org_id}/{workspace_id}/{app_id}/{suffix}"

    async def list_attempts(
        self,
        app_id: str,
        start: datetime,
        end: datetime,
        filter_conditions: list[dict[str, str]] | None = None,
        limit: int = 100,
    ) -> list[Attempt]:
        """Attempts of one agent between start and end (both inclusive). Cached by Sarvam for 60 s."""
        params: dict[str, Any] = {
            "start_datetime": _iso_utc(start),
            "end_datetime": _iso_utc(end),
            "limit": limit,
        }
        if filter_conditions:
            params["filter_conditions"] = json.dumps(filter_conditions)
        response = await self._get(self._analytics_path(app_id, "attempts"), params=params)
        assert response is not None
        return [Attempt.model_validate(item) for item in response.json().get("items") or []]

    async def get_attempt(self, app_id: str, attempt_id: str, start: datetime, end: datetime) -> Attempt | None:
        attempts = await self.list_attempts(
            app_id, start, end, [{"field": "attempt_id", "operator": "equals", "value": attempt_id}], limit=1
        )
        return next((a for a in attempts if a.attempt_id == attempt_id), None)

    async def get_transcript(self, app_id: str, interaction_id: str) -> list[TranscriptMessage]:
        """The call's messages in the original language. An unknown id gives an empty list."""
        path = self._analytics_path(app_id, f"transcripts/{quote(interaction_id, safe='/')}")
        response = await self._get(path, not_found_ok=True)
        if response is None:
            return []
        return [TranscriptMessage.model_validate(m) for m in response.json().get("messages") or []]

    async def open_recording(self, app_id: str, interaction_id: str) -> RecordingStream | None:
        """Starts downloading the call's WAV recording, or None if Sarvam has none (404)."""
        api_key, _, _ = self._require()
        suffix = "recordings/" + quote(interaction_id, safe="/")
        url = f"{self._base}{self._analytics_path(app_id, suffix)}"
        client = httpx.AsyncClient(timeout=TIMEOUT_SECONDS)
        try:
            request = client.build_request("GET", url, headers={"X-API-Key": api_key})
            response = await client.send(request, stream=True)
        except httpx.RequestError as exc:
            await client.aclose()
            raise SarvamIntegrationError(f"Voice agent recording request failed: {exc}") from exc
        if response.status_code == 404:
            await response.aclose()
            await client.aclose()
            return None
        if response.status_code >= 400:
            await response.aclose()
            await client.aclose()
            logger.error("sarvam_recording_failed", status_code=response.status_code)
            raise SarvamIntegrationError(f"Voice agent API returned {response.status_code}")
        return RecordingStream(response=response, client=client)


sarvam_client = SarvamClient()
