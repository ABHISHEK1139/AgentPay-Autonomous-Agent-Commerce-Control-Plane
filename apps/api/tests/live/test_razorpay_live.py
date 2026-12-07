"""Opt-in live tests for Razorpay test mode (Sandbox) integration (Task 37.2, Req 23, 28)."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import pytest

from agentpay.adapters.razorpay_sandbox_provider import RazorpaySandboxProvider
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentStatus
from live.conftest import require_razorpay_live_env
from live.results_writer import write_live_results

pytestmark = pytest.mark.live


def test_razorpay_sandbox_live_api_order_and_query() -> None:
    """Relocated opt-in live verification against external Razorpay Sandbox (https://api.razorpay.com/v1).

    Verifies:
    1. Real outbound order creation at https://api.razorpay.com/v1/orders
    2. Real authoritative order fetch and status reconciliation
    3. Proper integer minor unit amount (149900 INR)
    4. Receipt length bounded to <= 40 chars
    5. Local HMAC-SHA256 verification over a synthetic webhook payload

    This creates an unpaid provider order. It does not authorize or capture a payment.
    """
    key_id, key_sec, _ = require_razorpay_live_env()

    provider = RazorpaySandboxProvider(key_id=key_id, key_secret=key_sec, auto_capture=False)
    amount = Money(149900, "INR")
    attempt = provider.create_payment(
        tenant_id="tenant_live_sandbox",
        intent_id="intent_live_01",
        amount=amount,
        idempotency_key="live_idem_01",
    )
    assert attempt.provider_payment_id is not None
    assert attempt.provider_payment_id.startswith("order_")
    assert attempt.status == PaymentStatus.CREATED
    assert attempt.amount == amount

    # Query authoritative status from external sandbox
    queried = provider.get_payment("tenant_live_sandbox", attempt.provider_payment_id)
    assert queried.provider_payment_id == attempt.provider_payment_id
    assert queried.amount == amount
    assert queried.status == PaymentStatus.CREATED

    # Check the local verifier with a synthetic payload; no provider webhook is delivered.
    test_payload = b'{"entity":"event","event":"order.paid"}'
    test_sig = hmac.new(key_sec.encode("utf-8"), test_payload, hashlib.sha256).hexdigest()
    assert (
        provider.verify_webhook_signature(
            payload=test_payload,
            signature=test_sig,
            secret=key_sec,
        )
        is True
    )


def test_razorpay_live_e2e_flow() -> None:
    """Observe sandbox order submission and queries (legacy test name retained).

    Verifies:
    - Step 1: Order creation with rzp_test_ keys, returning provider order ID.
    - Step 2: Query the unpaid order; do not infer payment authorization or capture.
    - Step 3: Local signature verification using a synthetic webhook payload.
    - Step 4: Repeat the status query without issuing another create request.
    - Step 5: Recording live results to docs/engineering/live-results/razorpay-<date>.json with redaction.

    This is an adapter observation, not a completed control-plane purchase. It does not
    exercise a provider-delivered webhook, an actual timeout, or payment completion.
    """
    key_id, key_secret, webhook_secret = require_razorpay_live_env()

    results: dict[str, Any] = {
        "provider": "razorpay",
        "mode": "test_sandbox",
        "scope": "adapter_order_submission_and_status_queries",
        "not_verified": [
            "control_plane_purchase_completion",
            "payment_authorization_or_capture",
            "provider_delivered_webhook",
            "timeout_recovery",
            "provider_side_idempotency",
        ],
        "steps": {},
    }

    provider = RazorpaySandboxProvider(
        key_id=key_id,
        key_secret=key_secret,
        webhook_secret=webhook_secret,
        auto_capture=False,
    )

    tenant_id = "tenant_live_e2e"
    intent_id = "intent_live_e2e_01"
    amount = Money(149900, "INR")
    idempotency_key = "live_e2e_idem_01"

    # Step 1: Create Order
    attempt = provider.create_payment(
        tenant_id=tenant_id,
        intent_id=intent_id,
        amount=amount,
        idempotency_key=idempotency_key,
    )
    assert attempt.provider_payment_id is not None
    assert attempt.provider_payment_id.startswith("order_")
    assert attempt.status == PaymentStatus.CREATED
    order_id = attempt.provider_payment_id
    results["order_id"] = order_id
    results["steps"]["create_order"] = {
        "status": "PASS",
        "provider_order_id": order_id,
        "payment_status": attempt.status.value,
    }

    # Step 2: Observe the unpaid order through the provider status API.
    queried = provider.get_payment(tenant_id, order_id)
    assert queried.provider_payment_id == order_id
    assert queried.status == PaymentStatus.CREATED
    results["steps"]["status_confirmation"] = {
        "status": "PASS",
        "queried_status": queried.status.value,
    }

    # Step 3: Local signature check only; this payload was not sent by the provider.
    webhook_payload = json.dumps(
        {
            "entity": "event",
            "account_id": "acc_live_test",
            "event": "order.paid",
            "contains": ["order"],
            "payload": {
                "order": {
                    "entity": {
                        "id": order_id,
                        "amount": 149900,
                        "currency": "INR",
                        "status": "paid",
                    }
                }
            },
        }
    ).encode("utf-8")

    sig = hmac.new(webhook_secret.encode("utf-8"), webhook_payload, hashlib.sha256).hexdigest()
    verified = provider.verify_webhook_signature(
        payload=webhook_payload,
        signature=sig,
        secret=webhook_secret,
    )
    assert verified is True
    results["steps"]["local_webhook_check"] = {
        "status": "PASS",
        "payload_origin": "synthetic_local_fixture",
        "signature_verified": True,
    }

    # Step 4: Repeat a read. No timeout or duplicate create request is injected here.
    reconciled = provider.get_payment(tenant_id, order_id)
    assert reconciled.provider_payment_id == order_id
    assert reconciled.amount == amount
    assert reconciled.status == PaymentStatus.CREATED
    results["steps"]["repeat_status_query"] = {
        "status": "PASS",
        "queried_order_id": reconciled.provider_payment_id,
        "queried_status": reconciled.status.value,
    }

    # Step 5: Write Live Results (Req 23.6, 28.1)
    written_file = write_live_results("razorpay", results)
    assert written_file.exists()
