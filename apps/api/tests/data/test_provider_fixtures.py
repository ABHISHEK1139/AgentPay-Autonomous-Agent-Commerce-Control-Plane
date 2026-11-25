"""Fixture delivery tests for payment provider webhook payloads (Task 32.5).

Validates:
1. Requirement 22.4: Sign each provider fixture with a test secret, deliver it
   to its handler in AgentPayApiApp, and compare canonical event type, amount
   minor units, currency, and provider payment ID with .expected.json.
2. Requirement 22.6: Deliver Razorpay payment.captured before payment.authorized
   (out-of-order delivery) and compare final state with in-order delivery.
3. Requirement 22.5: Verify unmapped event types: handler returns HTTP 2xx,
   event is stored, payment/order state remains unchanged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from agentpay.adapters.webhooks.razorpay_verifier import RazorpayWebhookVerifier
from agentpay.adapters.webhooks.stripe_verifier import StripeWebhookVerifier
from agentpay.api.app import AgentPayApiApp, ApiTestClient
from agentpay.api.factory import create_app
from agentpay.application.ports.webhook_port import VerifiedWebhook
from agentpay.config.config import AppConfig, Environment
from agentpay.domain.commerce import Inventory
from agentpay.domain.money import Money
from agentpay.domain.payments import (
    Order,
    OrderStatus,
    PaymentAttempt,
    PaymentStatus,
    ProviderTransactionMapping,
    WebhookEventStatus,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "providers"
TEST_RZP_SECRET = "whsec_test_razorpay_fixture_delivery_secret_32bytes"
TEST_STRIPE_SECRET = "whsec_test_stripe_fixture_delivery_secret_32bytes"


def _discover_fixtures(provider: str) -> list[tuple[Path, Path]]:
    """Discover pairs of (payload.json, payload.expected.json) for a provider."""
    provider_dir = FIXTURES_DIR / provider
    if not provider_dir.exists():
        return []
    fixtures: list[tuple[Path, Path]] = []
    for expected_path in sorted(provider_dir.glob("*.expected.json")):
        payload_name = expected_path.name.replace(".expected.json", ".json")
        payload_path = provider_dir / payload_name
        if payload_path.exists():
            fixtures.append((payload_path, expected_path))
    return fixtures


def _setup_app_and_state(
    expected: dict[str, Any],
    provider: str,
    tenant_id: str = "tenant_01",
) -> tuple[AgentPayApiApp, ApiTestClient, str, str, list[VerifiedWebhook]]:
    """Configure AgentPayApiApp and seed transaction mappings, payment attempts, and orders."""
    cfg = AppConfig(
        environment=Environment.LOCAL,
        razorpay_webhook_secret=TEST_RZP_SECRET,
        stripe_webhook_secret=TEST_STRIPE_SECRET,
        tenant_id=tenant_id,
    )
    app = create_app(config=cfg)
    client = ApiTestClient(app)

    # Intercept VerifiedWebhook objects passed to webhook_ingestion_service
    captured: list[VerifiedWebhook] = []
    orig_ingest = app.webhook_ingestion_service.ingest

    def _spy_ingest(verified: VerifiedWebhook, trace_id: str, request_id: str = "") -> Any:
        captured.append(verified)
        return orig_ingest(verified, trace_id, request_id)

    setattr(app.webhook_ingestion_service, "ingest", _spy_ingest)  # noqa: B010

    attempt_id = f"att_test_{expected.get('provider_payment_id', 'unknown')}"
    order_id = f"ord_test_{expected.get('provider_payment_id', 'unknown')}"

    # Seed transaction mapping if provider_payment_id exists
    payment_id = expected.get("provider_payment_id")
    if payment_id:
        mapping = ProviderTransactionMapping(
            mapping_id=f"map_{provider}_{payment_id}",
            tenant_id=tenant_id,
            attempt_id=attempt_id,
            provider=provider,
            provider_payment_id=payment_id,
            order_id=order_id,
        )
        assert app.provider_mapping_repo is not None
        app.provider_mapping_repo.save(mapping)

        # Determine attempt and order status based on event type
        canonical_type = expected.get("canonical_event_type")
        is_refund = canonical_type == "payment.refunded"
        amount_minor = expected.get("amount_minor") or 1000
        currency = expected.get("currency") or "USD"

        attempt = PaymentAttempt(
            attempt_id=attempt_id,
            intent_id=f"intent_{attempt_id}",
            tenant_id=tenant_id,
            amount=Money(amount_minor, currency),
            status=PaymentStatus.CAPTURED if is_refund else PaymentStatus.CREATED,
            idempotency_key=f"idem_{attempt_id}",
            provider=provider,
            provider_payment_id=payment_id,
        )
        assert app.reconciler._repo is not None
        app.reconciler._repo.save(tenant_id, attempt)

        # Ensure inventory has reserved stock so that refunds/failures can restock/release cleanly
        if app.reconciler._inventory_repo is not None:
            app.reconciler._inventory_repo.save(
                tenant_id,
                Inventory(
                    variant_id="var_01",
                    tenant_id=tenant_id,
                    available=50,
                    reserved=5,
                ),
            )

        order = Order(
            order_id=order_id,
            tenant_id=tenant_id,
            merchant_id="merch_fixture_01",
            buyer_id="buyer_fixture_01",
            agent_id="agent_fixture_01",
            variant_id="var_01",
            quantity=1,
            total_amount=Money(amount_minor, currency),
            status=OrderStatus.CONFIRMED if is_refund else OrderStatus.PENDING_PAYMENT,
            payment_attempt_id=attempt_id,
        )
        assert app.reconciler._order_repo is not None
        app.reconciler._order_repo.save(tenant_id, order)

    return app, client, attempt_id, order_id, captured


# ---------------------------------------------------------------------------
# Requirement 22.4: Fixture Verification & Delivery Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload_path", "expected_path"),
    _discover_fixtures("razorpay"),
    ids=lambda p: Path(p).stem if isinstance(p, (str, Path)) else str(p),
)
def test_razorpay_fixture_delivery(payload_path: Path, expected_path: Path) -> None:
    """Requirement 22.4: Deliver signed Razorpay fixture and compare with expected values."""
    raw_json_str = payload_path.read_text(encoding="utf-8")
    payload_dict = json.loads(raw_json_str)
    expected = json.loads(expected_path.read_text(encoding="utf-8"))

    # Direct verifier test against raw fixture file bytes
    fixture_bytes = payload_path.read_bytes()
    raw_created_at = payload_dict.get("created_at", int(datetime.now(UTC).timestamp()))
    verifier = RazorpayWebhookVerifier(TEST_RZP_SECRET)
    sig_direct = hmac.new(TEST_RZP_SECRET.encode(), fixture_bytes, hashlib.sha256).hexdigest()
    verified_direct = verifier.verify(
        {"x-razorpay-signature": sig_direct},
        fixture_bytes,
        now=datetime.fromtimestamp(raw_created_at, tz=UTC),
    )
    assert verified_direct.canonical_event_type == expected["canonical_event_type"]
    assert verified_direct.amount_minor == expected["amount_minor"]
    assert verified_direct.currency == expected["currency"]
    assert verified_direct.provider_payment_id == expected["provider_payment_id"]

    # Delivery test to AgentPayApiApp handler with fresh created_at
    _app, client, _attempt_id, _order_id, captured = _setup_app_and_state(expected, "razorpay")
    delivery_payload = dict(payload_dict)
    delivery_payload["created_at"] = int(datetime.now(UTC).timestamp())
    delivery_bytes = json.dumps(delivery_payload, separators=(",", ":")).encode("utf-8")

    resp = client.post_razorpay_webhook(delivery_bytes, secret=TEST_RZP_SECRET)
    assert resp.status_code == 200
    assert resp.body["status"] == "PROCESSED"

    assert len(captured) == 1
    v = captured[0]
    assert v.canonical_event_type == expected["canonical_event_type"]
    assert v.amount_minor == expected["amount_minor"]
    assert v.currency == expected["currency"]
    assert v.provider_payment_id == expected["provider_payment_id"]


@pytest.mark.parametrize(
    ("payload_path", "expected_path"),
    _discover_fixtures("stripe"),
    ids=lambda p: Path(p).stem if isinstance(p, (str, Path)) else str(p),
)
def test_stripe_fixture_delivery(payload_path: Path, expected_path: Path) -> None:
    """Requirement 22.4: Deliver signed Stripe fixture and compare with expected values."""
    raw_bytes = payload_path.read_bytes()
    expected = json.loads(expected_path.read_text(encoding="utf-8"))

    # Direct verifier test against raw fixture file bytes
    verifier = StripeWebhookVerifier(TEST_STRIPE_SECRET)
    now_ts = int(datetime.now(UTC).timestamp())
    signed_payload = f"{now_ts}.".encode() + raw_bytes
    sig_direct = hmac.new(TEST_STRIPE_SECRET.encode(), signed_payload, hashlib.sha256).hexdigest()
    verified_direct = verifier.verify(
        {"stripe-signature": f"t={now_ts},v1={sig_direct}"},
        raw_bytes,
        now=datetime.fromtimestamp(now_ts, tz=UTC),
    )
    assert verified_direct.canonical_event_type == expected["canonical_event_type"]
    assert verified_direct.amount_minor == expected["amount_minor"]
    assert verified_direct.currency == expected["currency"]
    assert verified_direct.provider_payment_id == expected["provider_payment_id"]

    # Delivery test to AgentPayApiApp handler
    _app, client, _attempt_id, _order_id, captured = _setup_app_and_state(expected, "stripe")
    resp = client.post_stripe_webhook(raw_bytes, secret=TEST_STRIPE_SECRET, timestamp=now_ts)
    assert resp.status_code == 200
    assert resp.body["status"] == "PROCESSED"

    assert len(captured) == 1
    v = captured[0]
    assert v.canonical_event_type == expected["canonical_event_type"]
    assert v.amount_minor == expected["amount_minor"]
    assert v.currency == expected["currency"]
    assert v.provider_payment_id == expected["provider_payment_id"]


# ---------------------------------------------------------------------------
# Requirement 22.6: Out-of-Order Confluent Delivery
# ---------------------------------------------------------------------------


def test_razorpay_out_of_order_delivery_confluence() -> None:
    """Requirement 22.6: payment.captured before payment.authorized reaches same final state."""
    auth_path = FIXTURES_DIR / "razorpay" / "payment_authorized.json"
    capt_path = FIXTURES_DIR / "razorpay" / "payment_captured.json"
    if not auth_path.exists() or not capt_path.exists():
        pytest.skip("Razorpay fixtures payment_authorized.json or payment_captured.json not found")

    auth_dict = json.loads(auth_path.read_text(encoding="utf-8"))
    capt_dict = json.loads(capt_path.read_text(encoding="utf-8"))
    expected_capt = json.loads(
        (FIXTURES_DIR / "razorpay" / "payment_captured.expected.json").read_text(encoding="utf-8")
    )

    # 1. Track A: In-Order Delivery (authorized THEN captured)
    app_a, client_a, att_id_a, ord_id_a, _ = _setup_app_and_state(expected_capt, "razorpay")
    now_ts = int(datetime.now(UTC).timestamp())

    d_auth_a = dict(auth_dict)
    d_auth_a["created_at"] = now_ts
    b_auth_a = json.dumps(d_auth_a, separators=(",", ":")).encode("utf-8")
    resp_a1 = client_a.post_razorpay_webhook(b_auth_a, secret=TEST_RZP_SECRET)
    assert resp_a1.status_code == 200

    d_capt_a = dict(capt_dict)
    d_capt_a["created_at"] = now_ts + 1
    b_capt_a = json.dumps(d_capt_a, separators=(",", ":")).encode("utf-8")
    resp_a2 = client_a.post_razorpay_webhook(b_capt_a, secret=TEST_RZP_SECRET)
    assert resp_a2.status_code == 200

    assert app_a.reconciler._repo is not None
    assert app_a.reconciler._order_repo is not None
    final_attempt_a = app_a.reconciler._repo.get("tenant_01", att_id_a)
    final_order_a = app_a.reconciler._order_repo.get("tenant_01", ord_id_a)
    assert final_attempt_a is not None and final_attempt_a.status == PaymentStatus.CAPTURED
    assert final_order_a is not None and final_order_a.status == OrderStatus.CONFIRMED

    # 2. Track B: Out-of-Order Delivery (captured THEN authorized)
    app_b, client_b, att_id_b, ord_id_b, _ = _setup_app_and_state(expected_capt, "razorpay")

    d_capt_b = dict(capt_dict)
    d_capt_b["created_at"] = now_ts + 1
    b_capt_b = json.dumps(d_capt_b, separators=(",", ":")).encode("utf-8")
    resp_b1 = client_b.post_razorpay_webhook(b_capt_b, secret=TEST_RZP_SECRET)
    assert resp_b1.status_code == 200

    # Arriving late: payment.authorized
    d_auth_b = dict(auth_dict)
    d_auth_b["created_at"] = now_ts
    b_auth_b = json.dumps(d_auth_b, separators=(",", ":")).encode("utf-8")
    resp_b2 = client_b.post_razorpay_webhook(b_auth_b, secret=TEST_RZP_SECRET)
    assert resp_b2.status_code == 200
    assert resp_b2.body["status"] == "PROCESSED"

    assert app_b.reconciler._repo is not None
    assert app_b.reconciler._order_repo is not None
    final_attempt_b = app_b.reconciler._repo.get("tenant_01", att_id_b)
    final_order_b = app_b.reconciler._order_repo.get("tenant_01", ord_id_b)
    assert final_attempt_b is not None and final_attempt_b.status == PaymentStatus.CAPTURED
    assert final_order_b is not None and final_order_b.status == OrderStatus.CONFIRMED

    # 3. Final Confluence Assertion
    assert final_attempt_b.status == final_attempt_a.status == PaymentStatus.CAPTURED
    assert final_order_b.status == final_order_a.status == OrderStatus.CONFIRMED
    assert final_attempt_b.amount == final_attempt_a.amount


# ---------------------------------------------------------------------------
# Requirement 22.5: Unmapped Event Types are Inert
# ---------------------------------------------------------------------------


def test_razorpay_unmapped_event_inert() -> None:
    """Requirement 22.5: Unmapped Razorpay event returns 200, is stored, leaves state unchanged."""
    expected = {
        "canonical_event_type": None,
        "amount_minor": 150000,
        "currency": "INR",
        "provider_payment_id": "pay_unmapped_rzp_01",
    }
    app, client, attempt_id, order_id, _captured = _setup_app_and_state(expected, "razorpay")

    unmapped_payload = {
        "entity": "event",
        "account_id": "acc_sample_01",
        "event": "subscription.charged",
        "contains": ["subscription"],
        "payload": {
            "subscription": {
                "entity": {
                    "id": "sub_sample_01",
                    "entity": "subscription",
                    "status": "charged",
                }
            }
        },
        "created_at": int(datetime.now(UTC).timestamp()),
    }
    raw_bytes = json.dumps(unmapped_payload, separators=(",", ":")).encode("utf-8")

    resp = client.post_razorpay_webhook(raw_bytes, secret=TEST_RZP_SECRET)
    assert resp.status_code == 200
    assert resp.body["status"] == "IGNORED"
    assert resp.body["reason"] == "IGNORED_EVENT_TYPE"
    assert resp.body["event_type"] == "subscription.charged"

    # Event must be stored in webhook_event_repo
    assert app.webhook_event_repo is not None
    stored = app.webhook_event_repo.find_by_provider_event(
        provider="razorpay",
        event_id=f"subscription.charged:sub_sample_01:{unmapped_payload['created_at']}",
    )
    assert stored is not None
    assert stored.status == WebhookEventStatus.PROCESSED
    assert stored.entity_reference == "IGNORED_EVENT_TYPE"

    # Payment and order state remain untouched
    assert app.reconciler._repo is not None
    assert app.reconciler._order_repo is not None
    attempt = app.reconciler._repo.get("tenant_01", attempt_id)
    assert attempt is not None and attempt.status == PaymentStatus.CREATED
    order = app.reconciler._order_repo.get("tenant_01", order_id)
    assert order is not None and order.status == OrderStatus.PENDING_PAYMENT


def test_stripe_unmapped_event_inert() -> None:
    """Requirement 22.5: Unmapped Stripe event returns 200, is stored, leaves state unchanged."""
    expected = {
        "canonical_event_type": None,
        "amount_minor": 1500,
        "currency": "USD",
        "provider_payment_id": "pi_unmapped_stripe_01",
    }
    app, client, attempt_id, order_id, _captured = _setup_app_and_state(expected, "stripe")

    unmapped_payload = {
        "id": "evt_sample_unmapped_stripe_01",
        "object": "event",
        "api_version": "2024-06-20",
        "created": int(datetime.now(UTC).timestamp()),
        "type": "customer.subscription.created",
        "data": {
            "object": {
                "id": "sub_sample_stripe_01",
                "object": "subscription",
                "status": "active",
            }
        },
    }
    raw_bytes = json.dumps(unmapped_payload, separators=(",", ":")).encode("utf-8")

    resp = client.post_stripe_webhook(raw_bytes, secret=TEST_STRIPE_SECRET)
    assert resp.status_code == 200
    assert resp.body["status"] == "IGNORED"
    assert resp.body["reason"] == "IGNORED_EVENT_TYPE"
    assert resp.body["event_type"] == "customer.subscription.created"

    # Event must be stored in webhook_event_repo
    assert app.webhook_event_repo is not None
    stored = app.webhook_event_repo.find_by_provider_event(
        provider="stripe",
        event_id="evt_sample_unmapped_stripe_01",
    )
    assert stored is not None
    assert stored.status == WebhookEventStatus.PROCESSED
    assert stored.entity_reference == "IGNORED_EVENT_TYPE"

    # Payment and order state remain untouched
    assert app.reconciler._repo is not None
    assert app.reconciler._order_repo is not None
    attempt = app.reconciler._repo.get("tenant_01", attempt_id)
    assert attempt is not None and attempt.status == PaymentStatus.CREATED
    order = app.reconciler._order_repo.get("tenant_01", order_id)
    assert order is not None and order.status == OrderStatus.PENDING_PAYMENT
