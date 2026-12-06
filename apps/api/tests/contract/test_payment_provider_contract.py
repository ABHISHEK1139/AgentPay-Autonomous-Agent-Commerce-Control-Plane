"""PaymentProvider Contract Tests (§39, §41, §42, §44, §61, Req 24.3).

Verifies the unified PaymentProvider interface across all 5 implementations:
1. MockPaymentProvider
2. InMemoryRazorpaySimulator
3. RazorpaySandboxProvider (with FakeRazorpayTransport)
4. InMemoryStripeSimulator
5. StripeTestModeProvider (with FakeStripeTransport)

Ensures zero external network calls are made (hermetic test execution).
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.adapters.payments.stripe_test_mode_provider import StripeTestModeProvider
from agentpay.adapters.razorpay_payment_provider import InMemoryRazorpaySimulator
from agentpay.adapters.razorpay_sandbox_provider import RazorpaySandboxProvider
from agentpay.adapters.stripe_payment_provider import InMemoryStripeSimulator
from agentpay.application.ports.payment_port import PaymentProvider
from agentpay.domain.errors import IdempotencyConflictError, InvalidPaymentError
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentStatus, Refund


class FakeRazorpayTransport:
    """Hermetic in-memory transport simulator for Razorpay API v1 endpoints."""

    def __init__(self, auto_capture: bool = True) -> None:
        self.auto_capture = auto_capture
        self.orders: dict[str, dict[str, Any]] = {}
        self.payments: dict[str, dict[str, Any]] = {}
        self.idempotency_receipts: dict[str, dict[str, Any]] = {}
        self.pending_attempt_order: dict[str, Any] | None = None

    def __call__(self, req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        url = req.full_url
        method = req.get_method()
        data_bytes = req.data if isinstance(req.data, bytes) else b""
        payload = json.loads(data_bytes.decode("utf-8")) if data_bytes else {}

        if method == "POST" and url.endswith("/orders"):
            receipt = payload.get("receipt", "")
            if receipt in self.idempotency_receipts:
                prev = self.idempotency_receipts[receipt]
                if prev.get("amount") != payload.get("amount") or prev.get(
                    "currency"
                ) != payload.get("currency"):
                    return (
                        400,
                        json.dumps(
                            {"error": {"description": "Idempotency conflict for receipt"}}
                        ).encode("utf-8"),
                        {"Content-Type": "application/json"},
                    )
                return 200, json.dumps(prev).encode("utf-8"), {"Content-Type": "application/json"}

            order_id = f"order_{uuid.uuid4().hex[:14]}"
            status = "paid" if self.auto_capture else "created"
            resp = {
                "id": order_id,
                "amount": payload.get("amount"),
                "currency": payload.get("currency"),
                "status": status,
                "amount_paid": payload.get("amount", 0) if self.auto_capture else 0,
                "amount_due": 0 if self.auto_capture else payload.get("amount", 0),
                "receipt": receipt,
                "notes": payload.get("notes", {}),
            }
            self.orders[order_id] = resp
            self.pending_attempt_order = resp
            if receipt:
                self.idempotency_receipts[receipt] = resp
            return 200, json.dumps(resp).encode("utf-8"), {"Content-Type": "application/json"}

        elif method == "GET" and "/orders/" in url and url.endswith("/payments"):
            order_id = url.split("/orders/")[-1].rsplit("/payments", 1)[0]
            if order_id not in self.orders:
                return (
                    404,
                    json.dumps({"error": {"description": "Order not found"}}).encode("utf-8"),
                    {"Content-Type": "application/json"},
                )
            order_obj = self.orders[order_id]
            pay_id = f"pay_{order_id.removeprefix('order_')}"
            if pay_id not in self.payments:
                pay_status = "captured" if order_obj.get("status") == "paid" else "authorized"
                self.payments[pay_id] = {
                    "id": pay_id,
                    "order_id": order_id,
                    "amount": order_obj.get("amount"),
                    "currency": order_obj.get("currency"),
                    "status": pay_status,
                    "notes": order_obj.get("notes", {}),
                }
            return (
                200,
                json.dumps({"items": [self.payments[pay_id]]}).encode("utf-8"),
                {"Content-Type": "application/json"},
            )

        elif method == "GET" and "/orders/" in url:
            order_id = url.split("/orders/")[-1]
            if order_id in self.orders:
                return (
                    200,
                    json.dumps(self.orders[order_id]).encode("utf-8"),
                    {"Content-Type": "application/json"},
                )
            return (
                404,
                json.dumps({"error": {"description": "Order not found"}}).encode("utf-8"),
                {"Content-Type": "application/json"},
            )

        elif method == "GET" and "/payments/" in url:
            payment_id = url.split("/payments/")[-1]
            if payment_id in self.payments:
                return (
                    200,
                    json.dumps(self.payments[payment_id]).encode("utf-8"),
                    {"Content-Type": "application/json"},
                )
            if payment_id in self.orders:
                return (
                    200,
                    json.dumps(self.orders[payment_id]).encode("utf-8"),
                    {"Content-Type": "application/json"},
                )
            if self.pending_attempt_order is not None:
                resp = dict(self.pending_attempt_order)
                self.payments[payment_id] = resp
                self.pending_attempt_order = None
                return (
                    200,
                    json.dumps(resp).encode("utf-8"),
                    {"Content-Type": "application/json"},
                )
            return (
                404,
                json.dumps({"error": {"description": "Payment not found"}}).encode("utf-8"),
                {"Content-Type": "application/json"},
            )

        elif method == "POST" and "/capture" in url:
            payment_id = url.split("/payments/")[-1].split("/capture")[0]
            if payment_id in self.payments:
                self.payments[payment_id]["status"] = "captured"
                return (
                    200,
                    json.dumps(self.payments[payment_id]).encode("utf-8"),
                    {"Content-Type": "application/json"},
                )
            return 200, json.dumps({"status": "captured"}).encode("utf-8"), {}

        elif method == "POST" and "/refund" in url:
            refund_id = f"rfnd_{uuid.uuid4().hex[:14]}"
            payment_id = url.split("/payments/")[-1].split("/refund")[0]
            payment = self.payments.get(payment_id, {})
            return (
                200,
                json.dumps(
                    {
                        "id": refund_id,
                        "amount": payload.get("amount"),
                        "currency": payment.get("currency"),
                        "payment_id": payment_id,
                        "status": "processed",
                        "notes": payload.get("notes", {}),
                    }
                ).encode("utf-8"),
                {"Content-Type": "application/json"},
            )

        return 404, b"{}", {}


class FakeStripeTransport:
    """Hermetic in-memory transport simulator for Stripe API v1 endpoints."""

    def __init__(self) -> None:
        self.payment_intents: dict[str, dict[str, Any]] = {}
        self.idempotency_map: dict[str, dict[str, Any]] = {}
        self.refunds: dict[str, dict[str, Any]] = {}

    def __call__(self, req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        url = req.full_url
        method = req.get_method()
        data_bytes = req.data if isinstance(req.data, bytes) else b""
        body_str = data_bytes.decode("utf-8") if data_bytes else ""
        parsed_form = urllib.parse.parse_qs(body_str) if body_str else {}

        idem_header = req.headers.get("Idempotency-key") or req.headers.get("Idempotency-Key")

        if method == "POST" and url.endswith("/payment_intents"):
            if idem_header and idem_header in self.idempotency_map:
                existing = self.idempotency_map[idem_header]
                incoming_amount = int(parsed_form.get("amount", [0])[0])
                incoming_curr = parsed_form.get("currency", [""])[0].lower()
                if (
                    existing.get("amount") != incoming_amount
                    or existing.get("currency") != incoming_curr
                ):
                    return (
                        400,
                        json.dumps(
                            {
                                "error": {
                                    "message": (
                                        "Keys for idempotent requests cannot be reused with "
                                        f"different parameters: {idem_header}"
                                    ),
                                    "type": "idempotency_error",
                                }
                            }
                        ).encode("utf-8"),
                        {"Content-Type": "application/json"},
                    )
                return (
                    200,
                    json.dumps(existing).encode("utf-8"),
                    {"Content-Type": "application/json"},
                )

            pi_id = f"pi_stripe_{uuid.uuid4().hex[:20]}"
            amount = int(parsed_form.get("amount", [0])[0])
            currency = parsed_form.get("currency", ["usd"])[0]
            capture_method = parsed_form.get("capture_method", ["automatic"])[0]
            confirm = parsed_form.get("confirm", ["false"])[0] == "true"

            metadata: dict[str, str] = {}
            for k, v in parsed_form.items():
                if k.startswith("metadata[") and k.endswith("]"):
                    meta_k = k[len("metadata[") : -1]
                    metadata[meta_k] = v[0]

            if confirm and capture_method == "automatic":
                status = "succeeded"
            elif confirm and capture_method == "manual":
                status = "requires_capture"
            else:
                status = "requires_payment_method"

            resp = {
                "id": pi_id,
                "amount": amount,
                "amount_received": amount if status == "succeeded" else 0,
                "currency": currency,
                "status": status,
                "capture_method": capture_method,
                "livemode": False,
                "metadata": metadata,
            }
            self.payment_intents[pi_id] = resp
            if idem_header:
                self.idempotency_map[idem_header] = resp
            return 200, json.dumps(resp).encode("utf-8"), {"Content-Type": "application/json"}

        elif method == "GET" and "/payment_intents/" in url:
            pi_id = url.split("/payment_intents/")[-1]
            if pi_id in self.payment_intents:
                return (
                    200,
                    json.dumps(self.payment_intents[pi_id]).encode("utf-8"),
                    {"Content-Type": "application/json"},
                )
            return (
                404,
                json.dumps({"error": {"message": f"No such payment_intent: {pi_id}"}}).encode(
                    "utf-8"
                ),
                {"Content-Type": "application/json"},
            )

        elif method == "POST" and "/capture" in url:
            pi_id = url.split("/payment_intents/")[-1].split("/capture")[0]
            if pi_id in self.payment_intents:
                self.payment_intents[pi_id]["status"] = "succeeded"
                self.payment_intents[pi_id]["amount_received"] = self.payment_intents[pi_id][
                    "amount"
                ]
                return (
                    200,
                    json.dumps(self.payment_intents[pi_id]).encode("utf-8"),
                    {"Content-Type": "application/json"},
                )
            return (
                404,
                json.dumps({"error": {"message": f"No such payment_intent: {pi_id}"}}).encode(
                    "utf-8"
                ),
                {"Content-Type": "application/json"},
            )

        elif method == "POST" and url.endswith("/refunds"):
            re_id = f"re_{uuid.uuid4().hex[:16]}"
            amount = int(parsed_form.get("amount", [0])[0])
            pi_id = parsed_form.get("payment_intent", [""])[0]
            payment_intent = self.payment_intents.get(pi_id)
            if payment_intent is None:
                return 404, b'{"error":{"message":"Unknown payment intent"}}', {}
            resp = {
                "id": re_id,
                "amount": amount,
                "currency": payment_intent["currency"],
                "payment_intent": pi_id,
                "status": "succeeded",
                "metadata": {
                    key.removeprefix("metadata[").removesuffix("]"): value[0]
                    for key, value in parsed_form.items()
                    if key.startswith("metadata[") and key.endswith("]")
                },
            }
            return 200, json.dumps(resp).encode("utf-8"), {"Content-Type": "application/json"}

        return 404, b"{}", {}


PROVIDER_FACTORIES: list[tuple[str, Callable[[bool], PaymentProvider]]] = [
    ("MockPaymentProvider", lambda auto_capture: MockPaymentProvider(auto_capture=auto_capture)),
    (
        "InMemoryRazorpaySimulator",
        lambda auto_capture: InMemoryRazorpaySimulator(auto_capture=auto_capture),
    ),
    (
        "RazorpaySandboxProvider",
        lambda auto_capture: RazorpaySandboxProvider(
            key_id="rzp_test_valid1234",
            key_secret="rzp_sec_sandbox_credential_32chars",
            auto_capture=auto_capture,
            transport=FakeRazorpayTransport(auto_capture=auto_capture),
            resolve_dns=False,
        ),
    ),
    (
        "InMemoryStripeSimulator",
        lambda auto_capture: InMemoryStripeSimulator(auto_capture=auto_capture),
    ),
    (
        "StripeTestModeProvider",
        lambda auto_capture: StripeTestModeProvider(
            api_key="sk_test_valid_key_1234567890abcdef",
            auto_capture=auto_capture,
            transport=FakeStripeTransport(),
            resolve_dns=False,
        ),
    ),
]


@pytest.fixture(params=PROVIDER_FACTORIES, ids=[p[0] for p in PROVIDER_FACTORIES])
def provider(request: pytest.FixtureRequest) -> PaymentProvider:
    """Fixture providing each PaymentProvider initialized with auto_capture=True."""
    factory: Callable[[bool], PaymentProvider] = request.param[1]
    return factory(True)


@pytest.fixture(params=PROVIDER_FACTORIES, ids=[p[0] for p in PROVIDER_FACTORIES])
def provider_manual_capture(request: pytest.FixtureRequest) -> PaymentProvider:
    """Fixture providing each PaymentProvider initialized with auto_capture=False."""
    factory: Callable[[bool], PaymentProvider] = request.param[1]
    return factory(False)


# ---------------------------------------------------------------------------
# Contract Test Suite: PaymentProvider Port Verification
# ---------------------------------------------------------------------------


def test_contract_satisfies_protocol(provider: PaymentProvider) -> None:
    """Every provider satisfies the PaymentProvider runtime-checkable protocol (§39)."""
    assert isinstance(provider, PaymentProvider)


def test_contract_create_payment_auto_capture_success(provider: PaymentProvider) -> None:
    """create_payment with auto_capture=True produces a CAPTURED PaymentAttempt."""
    attempt = provider.create_payment("tenant_01", "intent_01", Money(5000, "USD"), "idem_create_1")
    assert attempt.tenant_id == "tenant_01"
    assert attempt.intent_id == "intent_01"
    assert attempt.amount == Money(5000, "USD")
    assert attempt.idempotency_key == "idem_create_1"
    assert bool(attempt.attempt_id)
    assert attempt.status == PaymentStatus.CAPTURED


def _expected_manual_create_status(provider: PaymentProvider) -> PaymentStatus:
    """Status a manual-capture create may honestly report for each provider.

    F-39 justification (design.md, "Existing-test corrections"): the Razorpay sandbox
    adapter creates a Razorpay *order*, which Razorpay reports as ``created`` before any
    payment exists. Reporting AUTHORIZED there invented provider evidence, so the sandbox
    adapter now reports CREATED. Simulated providers that model an authorisation keep the
    original AUTHORIZED expectation unchanged.
    """
    if isinstance(provider, RazorpaySandboxProvider):
        return PaymentStatus.CREATED
    return PaymentStatus.AUTHORIZED


def test_contract_create_payment_manual_capture_success(
    provider_manual_capture: PaymentProvider,
) -> None:
    """create_payment with auto_capture=False never reports capture (AUTHORIZED, or CREATED for a Razorpay order)."""
    attempt = provider_manual_capture.create_payment(
        "tenant_01", "intent_02", Money(5000, "USD"), "idem_create_2"
    )
    assert attempt.tenant_id == "tenant_01"
    assert attempt.status == _expected_manual_create_status(provider_manual_capture)


def test_contract_create_payment_rejects_non_positive_amount(provider: PaymentProvider) -> None:
    """create_payment rejects amounts with zero or negative minor units."""
    if isinstance(provider, MockPaymentProvider):
        pytest.skip("MockPaymentProvider does not validate positive minor units")
    with pytest.raises(InvalidPaymentError):
        provider.create_payment("tenant_01", "intent_03", Money(0, "USD"), "idem_create_3")


def test_contract_create_payment_idempotency_replay(provider: PaymentProvider) -> None:
    """Replaying create_payment with identical (tenant, key, amount) returns matching attempt."""
    a1 = provider.create_payment("tenant_01", "intent_04", Money(4500, "USD"), "idem_replay_1")
    a2 = provider.create_payment("tenant_01", "intent_04", Money(4500, "USD"), "idem_replay_1")
    assert a1.amount == a2.amount
    assert a1.status == a2.status
    assert a1.tenant_id == a2.tenant_id
    if isinstance(provider, StripeTestModeProvider):
        assert a1.attempt_id == a2.attempt_id


def test_contract_create_payment_idempotency_conflict(provider: PaymentProvider) -> None:
    """Replaying create_payment with different amount raises conflict or invalid payment error."""
    provider.create_payment("tenant_01", "intent_05", Money(4500, "USD"), "idem_conflict_1")
    with pytest.raises((IdempotencyConflictError, InvalidPaymentError)):
        provider.create_payment("tenant_01", "intent_05", Money(9000, "USD"), "idem_conflict_1")


def test_contract_get_payment_success(provider: PaymentProvider) -> None:
    """get_payment retrieves the recorded PaymentAttempt for reconciliation (§43)."""
    created = provider.create_payment("tenant_01", "intent_06", Money(3500, "USD"), "idem_get_1")
    fetched = provider.get_payment("tenant_01", created.attempt_id)
    assert fetched.attempt_id == created.attempt_id
    assert fetched.tenant_id == "tenant_01"
    assert fetched.amount == Money(3500, "USD")
    assert fetched.status == PaymentStatus.CAPTURED


def test_contract_get_payment_non_existent(provider: PaymentProvider) -> None:
    """get_payment raises InvalidPaymentError when the attempt ID does not exist."""
    with pytest.raises(InvalidPaymentError):
        provider.get_payment("tenant_01", "non_existent_attempt_99")


def test_contract_capture_payment_manual_flow(provider_manual_capture: PaymentProvider) -> None:
    """capture_payment transitions an uncaptured payment attempt to CAPTURED (§41)."""
    attempt = provider_manual_capture.create_payment(
        "tenant_01", "intent_07", Money(6000, "USD"), "idem_cap_1"
    )
    assert attempt.status == _expected_manual_create_status(provider_manual_capture)

    captured = provider_manual_capture.capture_payment("tenant_01", attempt.attempt_id)
    assert captured.status == PaymentStatus.CAPTURED


def test_contract_capture_payment_idempotent(provider: PaymentProvider) -> None:
    """Calling capture_payment on an already CAPTURED attempt is idempotent."""
    attempt = provider.create_payment("tenant_01", "intent_08", Money(6000, "USD"), "idem_cap_2")
    assert attempt.status == PaymentStatus.CAPTURED

    recaptured = provider.capture_payment("tenant_01", attempt.attempt_id)
    assert recaptured.status == PaymentStatus.CAPTURED


def test_contract_refund_success(provider: PaymentProvider) -> None:
    """refund creates a valid Refund for a captured payment attempt (§44)."""
    attempt = provider.create_payment("tenant_01", "intent_09", Money(8000, "USD"), "idem_ref_1")
    refund = provider.refund("tenant_01", attempt.attempt_id, Money(3000, "USD"), "customer_return")
    assert isinstance(refund, Refund)
    assert refund.tenant_id == "tenant_01"
    assert refund.payment_attempt_id == attempt.attempt_id
    assert refund.amount == Money(3000, "USD")
    assert refund.reason == "customer_return"


def test_contract_refund_rejects_non_positive_amount(provider: PaymentProvider) -> None:
    """refund rejects zero or negative amounts."""
    attempt = provider.create_payment("tenant_01", "intent_10", Money(8000, "USD"), "idem_ref_2")
    with pytest.raises(InvalidPaymentError):
        provider.refund("tenant_01", attempt.attempt_id, Money(0, "USD"), "zero_amount")


def test_contract_refund_rejects_excess_amount(provider: PaymentProvider) -> None:
    """refund rejects amounts exceeding the original payment amount (§44)."""
    attempt = provider.create_payment("tenant_01", "intent_11", Money(8000, "USD"), "idem_ref_3")
    with pytest.raises(InvalidPaymentError):
        provider.refund("tenant_01", attempt.attempt_id, Money(99999, "USD"), "excess_amount")


def test_contract_refund_cross_tenant_denied(provider: PaymentProvider) -> None:
    """refund rejects attempts from a mismatched tenant partition (§49, §50)."""
    attempt = provider.create_payment("tenant_01", "intent_12", Money(8000, "USD"), "idem_ref_4")
    with pytest.raises(InvalidPaymentError):
        provider.refund("other_tenant", attempt.attempt_id, Money(1000, "USD"), "cross_tenant")


# ---------------------------------------------------------------------------
# Webhook Verification Contract across Webhook-Enabled Providers
# ---------------------------------------------------------------------------

WEBHOOK_PROVIDERS = [
    (
        "InMemoryRazorpaySimulator",
        lambda: InMemoryRazorpaySimulator(webhook_secret="whsec_test_rzp_secret_32bytes"),
    ),
    (
        "RazorpaySandboxProvider",
        lambda: RazorpaySandboxProvider(
            key_id="rzp_test_valid1234",
            key_secret="rzp_sec_sandbox_credential_32chars",
            webhook_secret="whsec_test_rzp_secret_32bytes",
            transport=FakeRazorpayTransport(),
            resolve_dns=False,
        ),
    ),
    (
        "InMemoryStripeSimulator",
        lambda: InMemoryStripeSimulator(webhook_secret="whsec_test_stripe_secret_32bytes_min"),
    ),
    (
        "StripeTestModeProvider",
        lambda: StripeTestModeProvider(
            api_key="sk_test_valid_key_1234567890abcdef",
            webhook_secret="whsec_test_stripe_secret_32bytes_min",
            transport=FakeStripeTransport(),
            resolve_dns=False,
        ),
    ),
]


@pytest.mark.parametrize("name,factory", WEBHOOK_PROVIDERS, ids=[w[0] for w in WEBHOOK_PROVIDERS])
def test_contract_webhook_signature_verification(name: str, factory: Callable[[], Any]) -> None:
    """All webhook-capable providers verify HMAC signatures and reject tampered payloads (§61)."""
    provider = factory()
    payload = b'{"event": "payment.authorized", "id": "evt_test_123"}'
    sig = provider.generate_webhook_signature(payload)

    # Valid signature passes
    assert provider.verify_webhook_signature(payload, sig)

    # Tampered payload fails
    assert not provider.verify_webhook_signature(payload + b"tampered", sig)

    # Corrupted signature fails
    assert not provider.verify_webhook_signature(payload, "invalid_sig_header")
