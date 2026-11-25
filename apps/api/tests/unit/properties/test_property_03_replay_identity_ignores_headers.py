"""Property 3: Replay identity ignores unsigned headers (Req 3.1, 3.6).

For any valid webhook payload (Razorpay and Stripe), mutating unsigned headers
(such as X-Razorpay-Event-Id, X-Stripe-Event-Id, X-Webhook-Id, X-Tenant-Id)
SHALL produce the exact same replay_identity and storage_key().
Conversely, mutating the signed identity fields in the payload SHALL produce
a distinct storage_key().

Validates: Requirements 3.1, 3.6, ADR-0008, F-02, F-20.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

from hypothesis import given
from hypothesis import strategies as st

from agentpay.adapters.webhooks.razorpay_verifier import RazorpayWebhookVerifier
from agentpay.adapters.webhooks.stripe_verifier import StripeWebhookVerifier
from properties.strategies import header_dicts


@given(
    headers_extra=header_dicts(),
    event_type=st.sampled_from(["payment.captured", "payment.failed", "order.paid"]),
    entity_id=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=6, max_size=20),
    amount=st.integers(min_value=100, max_value=10_000_000),
)
def test_property_03_razorpay_replay_identity_ignores_headers(
    headers_extra: dict[str, str],
    event_type: str,
    entity_id: str,
    amount: int,
) -> None:
    secret = "rzp_secret_test_prop03"
    verifier = RazorpayWebhookVerifier(secret=secret)

    created_at = int(time.time())
    entity_key = "order" if event_type.startswith("order.") else "payment"
    payload: dict[str, Any] = {
        "event": event_type,
        "created_at": created_at,
        "payload": {
            entity_key: {
                "entity": {
                    "id": f"pay_{entity_id}",
                    "amount": amount,
                    "currency": "INR",
                    "status": "captured",
                }
            }
        },
    }
    raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    # Headers with varying unsigned headers
    headers_a = {
        **headers_extra,
        "x-razorpay-signature": sig,
        "x-razorpay-event-id": "header_evt_A",
    }
    headers_b = {
        **headers_extra,
        "x-razorpay-signature": sig,
        "x-razorpay-event-id": "header_evt_B",
        "x-webhook-id": "wh_B",
    }

    verified_a = verifier.verify(headers_a, raw_body)
    verified_b = verifier.verify(headers_b, raw_body)

    # Invariant: Replay identity and storage_key MUST be identical regardless of headers
    assert verified_a.replay_identity == verified_b.replay_identity
    assert verified_a.replay_identity.storage_key() == verified_b.replay_identity.storage_key()

    # Mutating entity ID in body changes storage key
    payload_mutated = json.loads(json.dumps(payload))
    payload_mutated["payload"][entity_key]["entity"]["id"] = f"pay_{entity_id}_diff"
    raw_mutated = json.dumps(payload_mutated, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig_mutated = hmac.new(secret.encode("utf-8"), raw_mutated, hashlib.sha256).hexdigest()
    verified_mutated = verifier.verify({"x-razorpay-signature": sig_mutated}, raw_mutated)

    assert (
        verified_a.replay_identity.storage_key() != verified_mutated.replay_identity.storage_key()
    )


@given(
    headers_extra=header_dicts(),
    stripe_id=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=8, max_size=24),
    amount=st.integers(min_value=100, max_value=10_000_000),
)
def test_property_03_stripe_replay_identity_ignores_headers(
    headers_extra: dict[str, str],
    stripe_id: str,
    amount: int,
) -> None:
    secret = "whsec_stripe_test_prop03"
    verifier = StripeWebhookVerifier(secret=secret)

    now = int(time.time())
    payload: dict[str, Any] = {
        "id": f"evt_{stripe_id}",
        "type": "payment_intent.succeeded",
        "created": now,
        "data": {
            "object": {
                "id": f"pi_{stripe_id}",
                "amount": amount,
                "currency": "usd",
                "status": "succeeded",
            }
        },
    }
    raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    signed_payload = f"{now}.".encode() + raw_body
    sig = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    sig_header = f"t={now},v1={sig}"

    headers_a = {
        **headers_extra,
        "stripe-signature": sig_header,
        "x-stripe-event-id": "header_evt_A",
    }
    headers_b = {
        **headers_extra,
        "stripe-signature": sig_header,
        "x-stripe-event-id": "header_evt_B",
        "x-webhook-id": "wh_999",
    }

    verified_a = verifier.verify(headers_a, raw_body)
    verified_b = verifier.verify(headers_b, raw_body)

    # Invariant: Replay identity and storage_key MUST be identical regardless of headers
    assert verified_a.replay_identity == verified_b.replay_identity
    assert verified_a.replay_identity.storage_key() == verified_b.replay_identity.storage_key()

    # Mutating body "id" changes storage key
    payload_mutated = json.loads(json.dumps(payload))
    payload_mutated["id"] = f"evt_{stripe_id}_diff"
    raw_mutated = json.dumps(payload_mutated, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig_mutated = hmac.new(
        secret.encode("utf-8"), f"{now}.".encode() + raw_mutated, hashlib.sha256
    ).hexdigest()
    verified_mutated = verifier.verify(
        {"stripe-signature": f"t={now},v1={sig_mutated}"}, raw_mutated
    )

    assert (
        verified_a.replay_identity.storage_key() != verified_mutated.replay_identity.storage_key()
    )
