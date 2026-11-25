"""Property 4: Razorpay freshness window (Req 3.3).

Razorpay webhook verifier SHALL accept webhooks whose created_at timestamp
falls within 24 hours in the past and up to 300 seconds in the future
(-300 <= now - created_at <= 86400). Webhooks outside this window SHALL be
rejected with 401 EXPIRED_WEBHOOK_TIMESTAMP.

Validates: Requirements 3.3, ADR-0008.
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

from agentpay.adapters.webhooks.razorpay_verifier import RazorpayWebhookVerifier
from agentpay.application.ports.webhook_port import WebhookRejected


@given(
    offset_seconds=st.integers(min_value=-100_000, max_value=100_000),
)
def test_property_04_razorpay_freshness_window(offset_seconds: int) -> None:
    secret = "rzp_secret_test_prop04"
    verifier = RazorpayWebhookVerifier(secret=secret)

    now_dt = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)
    now_ts = int(now_dt.timestamp())
    # created_at is shifted by offset_seconds:
    # offset_seconds > 0: in the past (age = offset_seconds)
    # offset_seconds < 0: in the future (skew = -offset_seconds)
    created_at = now_ts - offset_seconds

    payload: dict[str, Any] = {
        "event": "payment.captured",
        "created_at": created_at,
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_rzp_fresh_01",
                    "amount": 1000,
                    "currency": "INR",
                    "status": "captured",
                }
            }
        },
    }
    raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    headers = {"x-razorpay-signature": sig}

    # Window: age <= 86400s (24h) and future skew <= 300s (offset >= -300)
    is_valid = -300 <= offset_seconds <= 86400

    if is_valid:
        verified = verifier.verify(headers, raw_body, now=now_dt)
        assert verified.provider == "razorpay"
        assert verified.event_created_at is not None
        assert int(verified.event_created_at.timestamp()) == created_at
    else:
        with pytest.raises(WebhookRejected) as exc_info:
            verifier.verify(headers, raw_body, now=now_dt)
        assert exc_info.value.http_status == 401
        assert exc_info.value.code == "EXPIRED_WEBHOOK_TIMESTAMP"
