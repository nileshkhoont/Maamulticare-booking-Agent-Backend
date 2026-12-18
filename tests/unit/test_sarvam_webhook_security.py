"""Sarvam webhook authentication: the signed inbound webhook and our own outbound URL token."""

import hashlib
import hmac
from urllib.parse import parse_qs, urlsplit

import pytest

from app.core.config import settings
from app.integrations.sarvam.webhook_security import (
    SIGNATURE_MAX_AGE_SECONDS,
    make_outbound_token,
    outbound_webhook_url,
    verify_inbound_signature,
    verify_outbound_token,
)

BODY = b'{"interaction_id":"20261215/abc"}'
NOW = 1_800_000_000


def _sign(body: bytes, ts: int, secret: str | None = None) -> str:
    key = (secret or settings.sarvam_inbound_webhook_signing_secret).encode()
    return "sha256=" + hmac.new(key, f"{ts}.".encode() + body, hashlib.sha256).hexdigest()


# --- Inbound signature -------------------------------------------------------------------------


def test_valid_signature_is_accepted():
    assert verify_inbound_signature(BODY, _sign(BODY, NOW), str(NOW), now=NOW)


def test_signature_key_includes_the_whsec_prefix():
    """Sarvam signs with the whole secret, "whsec_" included."""
    secret = settings.sarvam_inbound_webhook_signing_secret
    assert secret.startswith("whsec_")
    without_prefix = _sign(BODY, NOW, secret=secret.removeprefix("whsec_"))
    assert not verify_inbound_signature(BODY, without_prefix, str(NOW), now=NOW)


def test_changed_body_is_rejected():
    assert not verify_inbound_signature(BODY + b" ", _sign(BODY, NOW), str(NOW), now=NOW)


def test_signature_for_another_timestamp_is_rejected():
    assert not verify_inbound_signature(BODY, _sign(BODY, NOW - 1), str(NOW), now=NOW)


@pytest.mark.parametrize("age", [SIGNATURE_MAX_AGE_SECONDS + 1, -(SIGNATURE_MAX_AGE_SECONDS + 1)])
def test_stale_or_future_timestamp_is_rejected(age):
    ts = NOW - age
    assert not verify_inbound_signature(BODY, _sign(BODY, ts), str(ts), now=NOW)


def test_timestamp_within_five_minutes_is_accepted():
    ts = NOW - SIGNATURE_MAX_AGE_SECONDS
    assert verify_inbound_signature(BODY, _sign(BODY, ts), str(ts), now=NOW)


@pytest.mark.parametrize(
    ("signature", "timestamp"),
    [(None, str(NOW)), ("sha256=abc", None), ("", str(NOW)), ("sha256=abc", "not-a-number")],
)
def test_missing_or_malformed_headers_are_rejected(signature, timestamp):
    assert not verify_inbound_signature(BODY, signature, timestamp, now=NOW)


def test_nothing_is_accepted_without_a_configured_secret(monkeypatch):
    signature = _sign(BODY, NOW)
    monkeypatch.setattr(settings, "sarvam_inbound_webhook_signing_secret", None)
    assert not verify_inbound_signature(BODY, signature, str(NOW), now=NOW)


# --- Outbound URL token --------------------------------------------------------------------------


def test_token_is_valid_only_for_its_schedule_and_attempt():
    token = make_outbound_token("sched-1", 2)
    assert verify_outbound_token("sched-1", 2, token)
    assert not verify_outbound_token("sched-1", 1, token)
    assert not verify_outbound_token("sched-2", 2, token)
    assert not verify_outbound_token("sched-1", 2, token[:-1] + ("0" if token[-1] != "0" else "1"))


@pytest.mark.parametrize(("schedule_id", "attempt", "token"), [(None, 1, "x"), ("s", None, "x"), ("s", 1, None)])
def test_incomplete_token_is_rejected(schedule_id, attempt, token):
    assert not verify_outbound_token(schedule_id, attempt, token)


def test_token_rejected_when_secret_is_not_configured(monkeypatch):
    token = make_outbound_token("sched-1", 1)
    monkeypatch.setattr(settings, "sarvam_outbound_webhook_token_secret", None)
    assert not verify_outbound_token("sched-1", 1, token)
    with pytest.raises(ValueError):
        make_outbound_token("sched-1", 1)


def test_webhook_url_points_at_our_public_route_with_the_token(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://api.example.test/")
    url = urlsplit(outbound_webhook_url("sched-1", 3))

    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://api.example.test/api/v1/webhooks/sarvam/outbound"
    query = parse_qs(url.query)
    assert query["s"] == ["sched-1"]
    assert query["t"] == [make_outbound_token("sched-1", 3)]
