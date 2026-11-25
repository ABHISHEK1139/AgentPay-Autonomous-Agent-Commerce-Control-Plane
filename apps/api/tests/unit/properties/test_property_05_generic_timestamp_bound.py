"""Property 5: Generic webhooks accept only timestamp-bound signatures (Req 3.4, 3.5, 3.8).

Generic webhook verifier SHALL require signatures computed over f"{timestamp}.{raw_body}".
Signatures computed over raw_body alone SHALL be rejected with 401 INVALID_WEBHOOK_SIGNATURE.
Timestamps outside the -30s to +300s window SHALL be rejected with 401 EXPIRED_WEBHOOK_TIMESTAMP.
Signatures with incorrect secrets SHALL be rejected with 401 INVALID_WEBHOOK_SIGNATURE.

Validates: Requirements 3.4, 3.5, 3.8, ADR-0008, F-01.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agentpay.adapters.webhooks.generic_verifier import GenericWebhookVerifier
from agentpay.application.ports.webhook_port import WebhookRejected


@given(
    skew_seconds=st.integers(min_value=-1000, max_value=1000),
    event_id=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=5, max_size=20),
    amount=st.integers(min_value=10, max_value=100_000),
)
def test_property_05_generic_timestamp_bound_signatures(
    skew_seconds: int,
    event_id: str,
    amount: int,
) -> None:
    secret = "gen_whsec_test_prop05"
    verifier = GenericWebhookVerifier(secret=secret)

    now_dt = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)
    now_ts = int(now_dt.timestamp())
    header_ts = str(now_ts + skew_seconds)

    payload: dict[str, Any] = {
        "event_id": f"evt_{event_id}",
        "event": "payment.captured",
        "data": {
            "payment_id": f"pay_{event_id}",
            "amount": amount,
            "currency": "USD",
        },
    }
    raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")

    # 1. Signature over raw_body alone MUST ALWAYS FAIL with 401 (Req 3.5, F-01)
    raw_only_sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    headers_raw_only = {
        "x-webhook-signature": raw_only_sig,
        "x-webhook-timestamp": header_ts,
    }
    with pytest.raises(WebhookRejected) as exc_raw:
        verifier.verify(headers_raw_only, raw_body, now=now_dt)
    assert exc_raw.value.http_status == 401

    # 2. Signature over f"{header_ts}." + raw_body
    valid_signed_bytes = f"{header_ts}.".encode() + raw_body
    valid_sig = hmac.new(secret.encode("utf-8"), valid_signed_bytes, hashlib.sha256).hexdigest()
    headers_valid = {
        "x-webhook-signature": valid_sig,
        "x-webhook-timestamp": header_ts,
    }

    # Allowed: age = (now - header_ts) = -skew_seconds
    # -30 <= age <= 300  ==>  -300 <= skew_seconds <= 30
    is_fresh = -300 <= skew_seconds <= 30

    if is_fresh:
        verified = verifier.verify(headers_valid, raw_body, now=now_dt)
        assert verified.provider == "generic"
        assert verified.replay_identity.key == f"evt_{event_id}"
    else:
        with pytest.raises(WebhookRejected) as exc_fresh:
            verifier.verify(headers_valid, raw_body, now=now_dt)
        assert exc_fresh.value.http_status == 401
        assert exc_fresh.value.code == "EXPIRED_WEBHOOK_TIMESTAMP"

    # 3. Signature with wrong secret MUST fail with 401 INVALID_WEBHOOK_SIGNATURE (when fresh)
    if is_fresh:
        wrong_sig = hmac.new(b"wrong_secret", valid_signed_bytes, hashlib.sha256).hexdigest()
        headers_wrong = {
            "x-webhook-signature": wrong_sig,
            "x-webhook-timestamp": header_ts,
        }
        with pytest.raises(WebhookRejected) as exc_wrong:
            verifier.verify(headers_wrong, raw_body, now=now_dt)
        assert exc_wrong.value.http_status == 401
        assert exc_wrong.value.code == "INVALID_WEBHOOK_SIGNATURE"
