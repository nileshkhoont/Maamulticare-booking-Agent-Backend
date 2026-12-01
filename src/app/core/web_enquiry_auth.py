"""Request signing for the public website -> backend form endpoint.

The website's own server (never the visitor's browser) sends:
  X-Web-Timestamp: <unix seconds>
  X-Web-Signature: v1=<hex HMAC-SHA256(secret, "<timestamp>.<raw body>")>

The signature covers the exact raw body, so nothing in the request can be changed without the
secret, and the timestamp limits how long a captured request could be replayed. Replays inside that
window are stopped separately by the unique request_id stored with every saved enquiry.
"""

import hashlib
import hmac
import time

from fastapi import HTTPException, status

from app.core.config import settings

SIGNATURE_PREFIX = "v1="
# Never accept a short secret even if one is configured by mistake.
MIN_SECRET_LENGTH = 32


def _configured_secrets() -> list[str]:
    return [
        s
        for s in (settings.web_enquiry_signing_secret, settings.web_enquiry_signing_secret_previous)
        if s and len(s) >= MIN_SECRET_LENGTH
    ]


def compute_signature(secret: str, timestamp: str, raw_body: bytes) -> str:
    message = timestamp.encode() + b"." + raw_body
    return SIGNATURE_PREFIX + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def verify_web_signature(raw_body: bytes, timestamp: str | None, signature: str | None) -> None:
    """Raises 503 when the integration isn't configured, 401 for anything else that's wrong. The
    401 never says WHICH check failed, so a caller learns nothing useful from probing it.
    """
    secrets = _configured_secrets()
    if not secrets:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Not available")

    unauthorized = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")
    if not timestamp or not signature or not timestamp.isdigit():
        raise unauthorized
    if abs(time.time() - int(timestamp)) > settings.web_enquiry_max_clock_skew_seconds:
        raise unauthorized
    if not any(hmac.compare_digest(signature, compute_signature(s, timestamp, raw_body)) for s in secrets):
        raise unauthorized


def hash_ip(ip: str | None) -> str | None:
    """Keyed hash of the visitor's IP, so the per-IP rate limit works without storing the IP."""
    secrets = _configured_secrets()
    if not ip or not secrets:
        return None
    return hmac.new(secrets[0].encode(), ip.encode(), hashlib.sha256).hexdigest()
