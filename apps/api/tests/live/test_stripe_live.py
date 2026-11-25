"""Opt-in live tests for Stripe test mode adapter (Task 37.3, Req 24.4, 28)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agentpay.adapters.payments.stripe_test_mode_provider import StripeTestModeProvider
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentStatus
from live.conftest import require_stripe_live_env
from live.results_writer import write_live_results

pytestmark = pytest.mark.live


def test_stripe_live_e2e_flow() -> None:
    """End-to-end live validation of Stripe test mode (Req 24.4, 28.1, 28.2).

    Executes:
    - Step 1: Create PaymentIntent with published test card token ('tok_visa').
    - Step 2: Capture authorized payment.
    - Step 3: Authoritative status query via get_payment().
    - Step 4: Webhook receipt, cryptographic signature verification, and event parsing.
    - Step 5: Issue refund and verify refund object.
    - Step 6: Record live results to docs/engineering/live-results/stripe-<date>.json with redaction.
    """
    api_key, webhook_secret = require_stripe_live_env()

    results: dict[str, Any] = {
        "provider": "stripe",
        "mode": "test_mode",
        "steps": {},
    }

    provider = StripeTestModeProvider(
        api_key=api_key,
        webhook_secret=webhook_secret,
        default_payment_method="tok_visa",
        auto_capture=False,
        confirm_on_create=True,
    )

    tenant_id = "tenant_live_stripe"
    intent_id = "intent_live_stripe_01"
    amount = Money(2500, "USD")
    idempotency_key = "live_stripe_idem_01"

    # Step 1: Create PaymentIntent with tok_visa
    attempt = provider.create_payment(
        tenant_id=tenant_id,
        intent_id=intent_id,
        amount=amount,
        idempotency_key=idempotency_key,
    )
    assert attempt.provider_payment_id is not None
    assert attempt.provider_payment_id.startswith("pi_")
    pi_id = attempt.provider_payment_id
    results["payment_intent_id"] = pi_id
    results["steps"]["create_payment_intent"] = {
        "status": "PASS",
        "payment_intent_id": pi_id,
        "payment_status": attempt.status.value,
    }
    assert attempt.status == PaymentStatus.AUTHORIZED

    # Step 2: Capture Payment
    captured = provider.capture_payment(tenant_id, attempt.attempt_id)
    assert captured.status == PaymentStatus.CAPTURED
    results["steps"]["capture_payment"] = {
        "status": "PASS",
        "captured_status": captured.status.value,
    }

    # Step 3: Status Query / Reconciliation
    queried = provider.get_payment(tenant_id, attempt.attempt_id)
    assert queried.provider_payment_id == pi_id
    assert queried.status == PaymentStatus.CAPTURED
    results["steps"]["status_query"] = {
        "status": "PASS",
        "queried_status": queried.status.value,
    }

    # Step 4: Webhook Receipt, Signature Verification, and Parsing
    webhook_payload = json.dumps(
        {
            "id": "evt_live_test_01",
            "object": "event",
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "id": pi_id,
                    "object": "payment_intent",
                    "amount": 2500,
                    "currency": "usd",
                    "status": "succeeded",
                    "metadata": {
                        "tenant_id": tenant_id,
                        "attempt_id": attempt.attempt_id,
                    },
                }
            },
        }
    ).encode("utf-8")

    sig_header = provider.generate_webhook_signature(webhook_payload, secret=webhook_secret)
    verified = provider.verify_webhook_signature(webhook_payload, sig_header)
    assert verified is True

    parsed_event = provider.parse_webhook_event(webhook_payload, sig_header)
    assert parsed_event.get("event_type") == "payment.captured"
    assert parsed_event.get("provider_payment_id") == pi_id
    results["steps"]["webhook_verification"] = {
        "status": "PASS",
        "signature_verified": True,
        "canonical_event_type": parsed_event.get("event_type"),
    }

    # Step 5: Refund
    refund = provider.refund(
        tenant_id=tenant_id,
        attempt_id=attempt.attempt_id,
        amount=amount,
        reason="requested_by_customer",
    )
    assert refund.refund_id.startswith("re_")
    assert refund.amount == amount
    results["steps"]["refund"] = {
        "status": "PASS",
        "refund_id": refund.refund_id,
        "refund_amount": str(refund.amount),
    }

    # Step 6: Write Live Results (Req 24.4, 28.1)
    written_file = write_live_results("stripe", results)
    assert written_file.exists()
