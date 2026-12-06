"""Unit tests for payment webhook verifiers (Task 4.8).

Validates: Requirements 3.1-3.6, ADR-0008, F-01, F-02, F-20, F-31.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest

from agentpay.adapters.webhooks.generic_verifier import GenericWebhookVerifier
from agentpay.adapters.webhooks.razorpay_verifier import RazorpayWebhookVerifier
from agentpay.adapters.webhooks.stripe_verifier import StripeWebhookVerifier
from agentpay.application.ports.webhook_port import WebhookRejected
from agentpay.domain.webhooks import ReplayIdentity


def test_replay_identity_invariants() -> None:
    """ReplayIdentity validates inputs and produces exact 64-hex SHA-256 storage_key."""
    # Empty provider rejected
    with pytest.raises(ValueError, match="provider must be a non-empty string"):
        ReplayIdentity(provider="", account_id="acc_01", key="key_01")

    # Empty key rejected
    with pytest.raises(ValueError, match="key must be a non-empty string"):
        ReplayIdentity(provider="razorpay", account_id="acc_01", key="")

    # Control characters rejected
    with pytest.raises(ValueError, match="control characters"):
        ReplayIdentity(provider="razorpay\n", account_id="acc_01", key="key_01")

    with pytest.raises(ValueError, match="control characters"):
        ReplayIdentity(provider="razorpay", account_id="acc\x0001", key="key_01")

    with pytest.raises(ValueError, match="control characters"):
        ReplayIdentity(provider="razorpay", account_id="acc_01", key="key\r\n")

    # Canonical storage_key calculation
    identity = ReplayIdentity(provider="razorpay", account_id="acc_123", key="pay_456")
    canonical_json = json.dumps(
        [2, "razorpay", "acc_123", "pay_456"], separators=(",", ":"), ensure_ascii=True
    )
    expected_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
    assert identity.storage_key() == expected_hash
    assert len(identity.storage_key()) == 64


def test_razorpay_verifier_missing_signature_returns_401() -> None:
    verifier = RazorpayWebhookVerifier(secret="rzp_sec_test")
    raw_body = b'{"event":"payment.captured"}'
    with pytest.raises(WebhookRejected) as exc:
        verifier.verify({}, raw_body)
    assert exc.value.http_status == 401
    assert exc.value.code == "INVALID_WEBHOOK_SIGNATURE"


def test_razorpay_verifier_missing_created_at_returns_400() -> None:
    secret = "rzp_sec_test"
    verifier = RazorpayWebhookVerifier(secret=secret)
    payload = {"event": "payment.captured", "payload": {"payment": {"entity": {"id": "pay_01"}}}}
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()

    with pytest.raises(WebhookRejected) as exc:
        verifier.verify({"x-razorpay-signature": sig}, raw)
    assert exc.value.http_status == 400
    assert exc.value.code == "INVALID_PAYLOAD"


def test_razorpay_verifier_order_paid_with_and_without_payment_entity() -> None:
    secret = "rzp_sec_test"
    verifier = RazorpayWebhookVerifier(secret=secret)
    now = int(time.time())

    # With payment entity -> canonical is payment.captured
    payload_with_pay = {
        "event": "order.paid",
        "created_at": now,
        "payload": {
            "order": {"entity": {"id": "order_01", "amount": 1000, "currency": "INR"}},
            "payment": {"entity": {"id": "pay_01", "amount": 1000, "currency": "INR"}},
        },
    }
    raw_with = json.dumps(payload_with_pay).encode("utf-8")
    sig_with = hmac.new(secret.encode("utf-8"), raw_with, hashlib.sha256).hexdigest()
    verified_with = verifier.verify({"x-razorpay-signature": sig_with}, raw_with)
    assert verified_with.canonical_event_type == "payment.captured"
    assert verified_with.provider_payment_id == "pay_01"

    # Without payment entity -> canonical is None (inert)
    payload_no_pay = {
        "event": "order.paid",
        "created_at": now,
        "payload": {
            "order": {"entity": {"id": "order_02", "amount": 1000, "currency": "INR"}},
        },
    }
    raw_no = json.dumps(payload_no_pay).encode("utf-8")
    sig_no = hmac.new(secret.encode("utf-8"), raw_no, hashlib.sha256).hexdigest()
    verified_no = verifier.verify({"x-razorpay-signature": sig_no}, raw_no)
    assert verified_no.canonical_event_type is None


def test_razorpay_verifier_refund_processed_extracts_refund_id() -> None:
    secret = "rzp_sec_test"
    verifier = RazorpayWebhookVerifier(secret=secret)
    now = int(time.time())

    payload = {
        "event": "refund.processed",
        "created_at": now,
        "payload": {
            "refund": {
                "entity": {
                    "id": "rfnd_01",
                    "payment_id": "pay_01",
                    "amount": 500,
                    "currency": "INR",
                }
            },
            "payment": {"entity": {"id": "pay_01", "amount": 1000, "currency": "INR"}},
        },
    }
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    verified = verifier.verify(
        {"x-razorpay-signature": sig, "x-razorpay-event-id": "deliv_123"},
        raw,
    )
    assert verified.canonical_event_type == "payment.refunded"
    assert verified.provider_payment_id == "pay_01"
    assert verified.amount_minor == 500
    assert verified.currency == "INR"
    assert verified.delivery_id == "deliv_123"
    assert verified.replay_identity.key == f"refund.processed:rfnd_01:{now}"


def test_stripe_verifier_charge_dispute_mapped_to_payment_disputed() -> None:
    secret = "whsec_stripe_test"
    verifier = StripeWebhookVerifier(secret=secret)
    now = int(time.time())

    payload = {
        "id": "evt_dispute_01",
        "type": "charge.dispute.created",
        "created": now,
        "data": {
            "object": {
                "id": "dp_01",
                "payment_intent": "pi_disputed_01",
                "amount": 2000,
                "currency": "usd",
            }
        },
    }
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), f"{now}.".encode() + raw, hashlib.sha256).hexdigest()
    verified = verifier.verify(
        {"stripe-signature": f"t={now},v1={sig}", "x-stripe-event-id": "header_deliv_456"},
        raw,
    )
    assert verified.canonical_event_type == "payment.disputed"
    assert verified.provider_payment_id == "pi_disputed_01"
    assert verified.delivery_id == "header_deliv_456"
    assert verified.replay_identity.key == "evt_dispute_01"


def test_generic_verifier_missing_timestamp_header_returns_401() -> None:
    verifier = GenericWebhookVerifier(secret="gen_sec_test")
    raw = b'{"event":"test"}'
    sig = hmac.new(b"gen_sec_test", raw, hashlib.sha256).hexdigest()
    with pytest.raises(WebhookRejected) as exc:
        verifier.verify({"x-webhook-signature": sig}, raw)
    assert exc.value.http_status == 401
