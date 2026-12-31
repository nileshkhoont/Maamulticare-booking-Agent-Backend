import hashlib
import hmac

from app.core.config import settings


def verify_meta_signature(raw_body: bytes, signature_header: str | None) -> bool:
    """Verifies Meta's `X-Hub-Signature-256` header on every WhatsApp webhook delivery — the
    documented mechanism (HMAC-SHA256 over the raw request body, keyed with the App Secret,
    `sha256=<hex>` prefixed). The Sarvam webhook checks live in
    integrations/sarvam/webhook_security.py.
    """
    if not signature_header or not settings.meta_whatsapp_app_secret:
        return False

    expected = hmac.new(
        settings.meta_whatsapp_app_secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()

    candidate = signature_header.strip()
    if "=" in candidate:
        candidate = candidate.split("=", 1)[1]

    return hmac.compare_digest(expected, candidate)


def verify_interakt_signature(raw_body: bytes, signature_header: str | None) -> bool:
    """Verifies Interakt's `Interakt-Signature` header: HMAC-SHA256 over the raw request body,
    keyed with the webhook secret, `sha256=<hex>` prefixed.
    """
    if not signature_header or not settings.interakt_webhook_secret:
        return False

    expected = "sha256=" + hmac.new(
        settings.interakt_webhook_secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()

    return hmac.compare_digest(expected.encode("utf-8"), signature_header.strip().encode("utf-8"))
