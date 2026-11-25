"""Regression reproduction for Finding F-20 (Task 4.1).

Validates: Requirements 2.2, 2.3, 3.6, 3.7.
Issue: Stripe webhook handler takes event ID from X-Stripe-Event-Id header before the
signed body id, allowing replay attacks with mutated headers within signature freshness window.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

from agentpay.api.app import ApiTestClient
from agentpay.api.factory import create_app
from agentpay.domain.money import Money
from agentpay.domain.payments import (
    Order,
    OrderStatus,
    PaymentAttempt,
    PaymentStatus,
    ProviderTransactionMapping,
)


def test_f20_stripe_header_mutation_does_not_evade_replay_defense() -> None:
    """F-20: Mutating X-Stripe-Event-Id header on an identical signed Stripe payload must be detected as DUPLICATE."""
    app = create_app()
    client = ApiTestClient(app)
    secret = app.stripe_webhook_secret
    assert secret is not None

    tenant_id = "tenant_01"
    attempt = PaymentAttempt(
        attempt_id="att_test_01",
        intent_id="intent_test_01",
        tenant_id=tenant_id,
        amount=Money(10000, "USD"),
        status=PaymentStatus.CREATED,
        idempotency_key="idem_f20_01",
        provider="stripe",
    )
    assert app.orchestrator._payment_repo is not None
    app.orchestrator._payment_repo.save(tenant_id, attempt)

    order = Order(
        order_id="ord_test_01",
        tenant_id=tenant_id,
        merchant_id="merch_01",
        buyer_id="user_01",
        agent_id="agent_01",
        variant_id="var_01",
        quantity=1,
        total_amount=Money(10000, "USD"),
        status=OrderStatus.PENDING_PAYMENT,
        payment_attempt_id="att_test_01",
    )
    assert app.orchestrator._order_repo is not None
    app.orchestrator._order_repo.save(tenant_id, order)

    mapping = ProviderTransactionMapping(
        mapping_id="map_f20_01",
        tenant_id=tenant_id,
        attempt_id="att_test_01",
        provider="stripe",
        provider_payment_id="pi_stripe_f20_01",
    )
    app.provider_mapping_repo.save(mapping)

    payload: dict[str, Any] = {
        "id": "evt_stripe_signed_body_id_01",
        "type": "payment_intent.succeeded",
        "data": {
            "object": {
                "id": "pi_stripe_f20_01",
                "amount": 10000,
                "currency": "usd",
                "status": "succeeded",
            }
        },
    }
    raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ts = int(time.time())
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
    sig_header = f"t={ts},v1={sig}"

    # Delivery 1: Header X-Stripe-Event-Id = hdr_evt_1
    r1 = client.request(
        "POST",
        "/api/v1/webhooks/stripe",
        headers={"Stripe-Signature": sig_header, "X-Stripe-Event-Id": "hdr_evt_1"},
        raw_body=raw_body,
        auth=False,
    )
    assert r1.status_code == 200

    # Delivery 2: Identical signed body, header changed to hdr_evt_2
    r2 = client.request(
        "POST",
        "/api/v1/webhooks/stripe",
        headers={"Stripe-Signature": sig_header, "X-Stripe-Event-Id": "hdr_evt_2"},
        raw_body=raw_body,
        auth=False,
    )

    # UNMODIFIED: r2 claimed under key stripe::hdr_evt_2 (bypasses replay check) -> status: "PROCESSED"
    # FIXED: Replay key derived from body id 'evt_stripe_signed_body_id_01'; returns 200 DUPLICATE
    assert r2.status_code == 200
    assert r2.body.get("status") == "DUPLICATE", f"Expected DUPLICATE status, got: {r2.body}"
