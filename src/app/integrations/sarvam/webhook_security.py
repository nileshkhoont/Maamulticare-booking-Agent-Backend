"""Authenticating Sarvam's webhook deliveries (plan section 7.2).

Inbound (deployment) webhooks are signed by Sarvam when the deployment uses a saved webhook:
  Sarvam-Signature: sha256=<hex>   Sarvam-Timestamp: <unix seconds>
  hex = HMAC-SHA256(key = the full signing secret INCLUDING its "whsec_" prefix,
                    message = "<timestamp>." + raw body)
and anything older than 5 minutes is rejected.

Instant-outbound webhooks are NOT signed, so the webhook URL we hand Sarvam for each call carries
our own token: t = HMAC-SHA256(SARVAM_OUTBOUND_WEBHOOK_TOKEN_SECRET, "<schedule_id>:<attempt>").
Nobody without that secret can make a valid URL for a schedule, and a token is only valid for the
attempt it was issued for.
"""

import hashlib
import hmac
import time
from urllib.parse import urlencode

from app.core.config import settings

SIGNATURE_MAX_AGE_SECONDS = 300
OUTBOUND_WEBHOOK_PATH = "/api/v1/webhooks/sarvam/outbound"


def verify_inbound_signature(
    raw_body: bytes,
    signature_header: str | None,
    timestamp_header: str | None,
    now: float | None = None,
) -> bool:
    secret = settings.sarvam_inbound_webhook_signing_secret
    if not secret or not signature_header or not timestamp_header:
        return False
    try:
        timestamp = int(timestamp_header.strip())
    except ValueError:
        return False
    current = time.time() if now is None else now
    if abs(current - timestamp) > SIGNATURE_MAX_AGE_SECONDS:
        return False
    expected = hmac.new(
        secret.encode("utf-8"), f"{timestamp}.".encode() + raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", signature_header.strip())


def make_outbound_token(schedule_id: str, attempt_number: int) -> str:
    secret = settings.sarvam_outbound_webhook_token_secret
    if not secret:
        raise ValueError("SARVAM_OUTBOUND_WEBHOOK_TOKEN_SECRET is not configured")
    return hmac.new(
        secret.encode("utf-8"), f"{schedule_id}:{attempt_number}".encode(), hashlib.sha256
    ).hexdigest()


def verify_outbound_token(schedule_id: str | None, attempt_number: int | None, token: str | None) -> bool:
    if not schedule_id or attempt_number is None or not token:
        return False
    if not settings.sarvam_outbound_webhook_token_secret:
        return False
    return hmac.compare_digest(make_outbound_token(schedule_id, attempt_number), token)


def outbound_webhook_url(schedule_id: str, attempt_number: int) -> str:
    query = urlencode({"s": schedule_id, "t": make_outbound_token(schedule_id, attempt_number)})
    return f"{settings.public_base_url.rstrip('/')}{OUTBOUND_WEBHOOK_PATH}?{query}"
