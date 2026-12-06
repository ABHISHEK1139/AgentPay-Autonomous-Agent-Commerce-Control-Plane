"""Regressions for F-41/F-42 provider response truthfulness."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agentpay.adapters.in_memory.payment_repository import InMemoryPaymentRepository
from agentpay.adapters.razorpay_payment_provider import InMemoryRazorpaySimulator
from agentpay.adapters.razorpay_sandbox_provider import RazorpaySandboxProvider
from agentpay.adapters.stripe_payment_provider import InMemoryStripeSimulator
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.domain.errors import InvalidPaymentError
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentStatus


def _sandbox(transport: Any = None) -> RazorpaySandboxProvider:
    return RazorpaySandboxProvider(
        key_id="rzp_test_real12345",
        key_secret="sec_real_secret_123456",
        webhook_secret="whsec_regression_secret_32bytes",
        transport=transport,
    )


@pytest.mark.parametrize(
    ("provider_status", "expected"),
    [
        ("created", PaymentStatus.CREATED),
        ("attempted", PaymentStatus.PENDING),
        ("authorized", PaymentStatus.AUTHORIZED),
        ("captured", PaymentStatus.CAPTURED),
        ("paid", PaymentStatus.CAPTURED),
        ("failed", PaymentStatus.FAILED),
        ("unexpected", PaymentStatus.UNKNOWN),
    ],
)
def test_razorpay_polling_never_invents_payment_success(
    provider_status: str, expected: PaymentStatus
) -> None:
    def transport(req: Any) -> tuple[int, bytes, dict[str, str]]:
        return (
            200,
            json.dumps(
                {
                    "id": "order_pending_truth",
                    "status": provider_status,
                    "amount": 5000,
                    "currency": "USD",
                    "amount_paid": 5000 if provider_status == "paid" else 0,
                    "amount_due": 0 if provider_status == "paid" else 5000,
                    "notes": {
                        "tenant_id": "tenant_01",
                        "intent_id": "intent_order_pending_truth",
                        "idempotency_key": "idem_order_pending_truth",
                    },
                }
            ).encode(),
            {},
        )

    assert _sandbox(transport).get_payment("tenant_01", "order_pending_truth").status is expected


@pytest.mark.parametrize(("field", "value"), [("amount", 4999), ("currency", "USD")])
def test_razorpay_create_rejects_captured_response_with_wrong_money(field: str, value: Any) -> None:
    response: dict[str, Any] = {
        "id": "order_create_evidence",
        "status": "paid",
        "amount": 5000,
        "currency": "INR",
        "notes": {
            "tenant_id": "tenant_01",
            "intent_id": "intent_01",
            "idempotency_key": "idem_create_evidence",
        },
    }
    response[field] = value

    def transport(_request: Any) -> tuple[int, bytes, dict[str, str]]:
        return 201, json.dumps(response).encode(), {}

    with pytest.raises(InvalidPaymentError, match=r"amount|currency"):
        _sandbox(transport).create_payment(
            "tenant_01", "intent_01", Money(5000, "INR"), "idem_create_evidence"
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("amount_paid", 0, "full amount was paid"),
        ("amount_paid", None, "full amount was paid"),
        ("amount_due", 1, "full amount was paid"),
        ("notes", {"tenant_id": "tenant_other"}, "tenant_id"),
        ("notes", [], "request metadata"),
    ],
)
def test_razorpay_order_create_rejects_contradictory_paid_evidence(
    field: str, value: Any, message: str
) -> None:
    response: dict[str, Any] = {
        "id": "order_paid_evidence",
        "status": "paid",
        "amount": 5000,
        "amount_paid": 5000,
        "amount_due": 0,
        "currency": "INR",
        "notes": {
            "tenant_id": "tenant_01",
            "intent_id": "intent_paid_evidence",
            "idempotency_key": "idem_paid_evidence",
        },
    }
    response[field] = value

    def transport(_request: Any) -> tuple[int, bytes, dict[str, str]]:
        return 201, json.dumps(response).encode(), {}

    with pytest.raises(InvalidPaymentError, match=message):
        _sandbox(transport).create_payment(
            "tenant_01", "intent_paid_evidence", Money(5000, "INR"), "idem_paid_evidence"
        )


def test_razorpay_poll_rejects_amount_changed_from_known_attempt() -> None:
    def create_transport(_request: Any) -> tuple[int, bytes, dict[str, str]]:
        return (
            201,
            json.dumps(
                {
                    "id": "order_known_amount",
                    "status": "created",
                    "amount": 5000,
                    "currency": "INR",
                    "notes": {
                        "tenant_id": "tenant_01",
                        "intent_id": "intent_known_amount",
                        "idempotency_key": "idem_known_amount",
                    },
                }
            ).encode(),
            {},
        )

    provider = _sandbox(create_transport)
    created = provider.create_payment(
        "tenant_01", "intent_known_amount", Money(5000, "INR"), "idem_known_amount"
    )

    def tampered_transport(_request: Any) -> tuple[int, bytes, dict[str, str]]:
        return (
            200,
            json.dumps(
                {
                    "id": "order_known_amount",
                    "status": "paid",
                    "amount": 4900,
                    "amount_paid": 4900,
                    "amount_due": 0,
                    "currency": "INR",
                    "notes": {
                        "tenant_id": "tenant_01",
                        "intent_id": "intent_known_amount",
                        "idempotency_key": "idem_known_amount",
                    },
                }
            ).encode(),
            {},
        )

    provider._transport = tampered_transport
    with pytest.raises(InvalidPaymentError, match="stored attempt identity or amount"):
        provider.get_payment("tenant_01", created.attempt_id)


def test_razorpay_order_resolution_skips_failed_or_mismatched_payment() -> None:
    order_id = "order_payment_candidates"

    def transport(request: Any) -> tuple[int, bytes, dict[str, str]]:
        if request.get_method() == "POST":
            return (
                201,
                json.dumps(
                    {
                        "id": order_id,
                        "status": "created",
                        "amount": 5000,
                        "currency": "INR",
                        "notes": {
                            "tenant_id": "tenant_01",
                            "intent_id": "intent_candidates",
                            "idempotency_key": "idem_candidates",
                        },
                    }
                ).encode(),
                {},
            )
        return (
            200,
            json.dumps(
                {
                    "items": [
                        {
                            "id": "pay_failed_first",
                            "order_id": order_id,
                            "status": "failed",
                            "amount": 5000,
                            "currency": "INR",
                        },
                        {
                            "id": "pay_wrong_amount",
                            "order_id": order_id,
                            "status": "authorized",
                            "amount": 4000,
                            "currency": "INR",
                        },
                        {
                            "id": "pay_authorized_match",
                            "order_id": order_id,
                            "status": "authorized",
                            "amount": 5000,
                            "currency": "INR",
                        },
                    ]
                }
            ).encode(),
            {},
        )

    provider = _sandbox(transport)
    created = provider.create_payment(
        "tenant_01", "intent_candidates", Money(5000, "INR"), "idem_candidates"
    )
    assert provider._resolve_provider_payment_id(created.attempt_id) == "pay_authorized_match"


@pytest.mark.parametrize("notes", [[], "invalid", None, 42, {}])
def test_razorpay_non_object_notes_do_not_establish_tenant_ownership(notes: Any) -> None:
    def transport(req: Any) -> tuple[int, bytes, dict[str, str]]:
        return (
            200,
            json.dumps(
                {
                    "id": "pay_notes_regression",
                    "amount": 5000,
                    "currency": "INR",
                    "status": "captured",
                    "notes": notes,
                }
            ).encode(),
            {},
        )

    with pytest.raises(InvalidPaymentError, match="tenant identity"):
        _sandbox(transport).get_payment("tenant_01", "pay_notes_regression")


@pytest.mark.parametrize(
    "notes", [None, {}, {"tenant_id": ""}, {"tenant_id": None}, {"tenant_id": 7}]
)
def test_razorpay_refund_rejects_missing_or_invalid_provider_tenant(notes: Any) -> None:
    methods: list[str] = []

    def transport(req: Any) -> tuple[int, bytes, dict[str, str]]:
        methods.append(req.get_method())
        if req.get_method() == "POST":
            return 200, json.dumps({"id": "rfnd_01"}).encode(), {}
        payment: dict[str, Any] = {
            "id": "pay_unbound_tenant",
            "amount": 5000,
            "currency": "INR",
            "status": "captured",
        }
        if notes is not None:
            payment["notes"] = notes
        return 200, json.dumps(payment).encode(), {}

    with pytest.raises(InvalidPaymentError, match="tenant"):
        _sandbox(transport).refund(
            "tenant_01", "pay_unbound_tenant", Money(1000, "INR"), "requested"
        )
    assert methods == ["GET"]


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("status", "authorized", "capture response status"),
        ("id", "pay_different", "capture response payment ID"),
        ("id", None, "capture response payment ID"),
        ("amount", 4999, "capture response amount"),
        ("amount", None, "capture response amount"),
        ("currency", "EUR", "capture response currency"),
        ("currency", None, "capture response currency"),
    ],
)
def test_razorpay_capture_rejects_unverified_response(field: str, value: Any, message: str) -> None:
    capture_response: dict[str, Any] = {
        "id": "pay_capture_evidence",
        "amount": 5000,
        "currency": "INR",
        "status": "captured",
    }
    capture_response[field] = value

    def transport(req: Any) -> tuple[int, bytes, dict[str, str]]:
        if req.get_method() == "GET":
            return (
                200,
                json.dumps(
                    {
                        "id": "pay_capture_evidence",
                        "amount": 5000,
                        "currency": "INR",
                        "status": "authorized",
                        "notes": {
                            "tenant_id": "tenant_01",
                            "intent_id": "intent_capture_evidence",
                            "idempotency_key": "idem_capture_evidence",
                        },
                    }
                ).encode(),
                {},
            )
        return 200, json.dumps(capture_response).encode(), {}

    with pytest.raises(InvalidPaymentError, match=message):
        _sandbox(transport).capture_payment("tenant_01", "pay_capture_evidence")


@pytest.mark.parametrize(
    "refund_response",
    [
        (
            {
                "amount": 1000,
                "currency": "INR",
                "payment_id": "pay_refund_evidence",
                "status": "processed",
            },
            "refund id",
        ),
        (
            {
                "id": " ",
                "amount": 1000,
                "currency": "INR",
                "payment_id": "pay_refund_evidence",
                "status": "processed",
            },
            "refund id",
        ),
        (
            {
                "id": "rfnd_1",
                "amount": 999,
                "currency": "INR",
                "payment_id": "pay_refund_evidence",
                "status": "processed",
            },
            "refund response amount",
        ),
        (
            {
                "id": "rfnd_1",
                "amount": 1000,
                "currency": "USD",
                "payment_id": "pay_refund_evidence",
                "status": "processed",
            },
            "refund response currency",
        ),
        (
            {
                "id": "rfnd_1",
                "amount": 1000,
                "currency": "INR",
                "payment_id": "pay_other",
                "status": "processed",
            },
            "refund response payment ID",
        ),
        (
            {
                "id": "rfnd_1",
                "amount": 1000,
                "currency": "INR",
                "payment_id": "pay_refund_evidence",
                "status": "pending",
            },
            "refund response status",
        ),
        (
            {
                "id": "rfnd_1",
                "amount": 1000,
                "currency": "INR",
                "payment_id": "pay_refund_evidence",
                "status": "processed",
                "notes": {"tenant_id": "tenant_other"},
            },
            "refund response tenant_id",
        ),
        (
            {
                "id": "rfnd_1",
                "amount": 1000,
                "currency": "INR",
                "payment_id": "pay_refund_evidence",
                "status": "processed",
                "notes": {"tenant_id": "tenant_01"},
            },
            "refund response attempt_id",
        ),
        (
            {
                "id": "rfnd_1",
                "amount": 1000,
                "currency": "INR",
                "payment_id": "pay_refund_evidence",
                "status": "processed",
                "notes": None,
            },
            "missing request metadata",
        ),
    ],
)
def test_razorpay_refund_rejects_unverified_response(
    refund_response: tuple[dict[str, Any], str],
) -> None:
    response, message = refund_response

    def transport(req: Any) -> tuple[int, bytes, dict[str, str]]:
        if req.get_method() == "GET":
            payment = {
                "id": "pay_refund_evidence",
                "amount": 5000,
                "currency": "INR",
                "status": "captured",
                "notes": {
                    "tenant_id": "tenant_01",
                    "intent_id": "intent_refund_evidence",
                    "idempotency_key": "idem_refund_evidence",
                },
            }
            return 200, json.dumps(payment).encode(), {}
        refund_response_with_notes = dict(response)
        if "notes" not in refund_response_with_notes:
            payload = json.loads(req.data.decode("utf-8"))
            refund_response_with_notes["notes"] = payload["notes"]
        return 200, json.dumps(refund_response_with_notes).encode(), {}

    with pytest.raises(InvalidPaymentError, match=message):
        _sandbox(transport).refund(
            "tenant_01", "pay_refund_evidence", Money(1000, "INR"), "requested"
        )


@pytest.mark.parametrize("notes", [[], "invalid", None, 42])
def test_razorpay_webhook_non_object_notes_are_treated_as_missing(notes: Any) -> None:
    provider = _sandbox()
    payload = json.dumps(
        {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_notes_regression",
                        "amount": 5000,
                        "currency": "INR",
                        "status": "captured",
                        "notes": notes,
                    }
                }
            },
        }
    ).encode()
    event = provider.parse_webhook_event(payload, provider.generate_webhook_signature(payload))
    assert event["attempt_id"] == ""
    assert event["tenant_id"] == ""


def test_razorpay_simulator_webhook_non_object_notes_are_treated_as_missing() -> None:
    provider = InMemoryRazorpaySimulator()
    payload = json.dumps(
        {
            "event": "payment.captured",
            "payload": {"payment": {"entity": {"notes": [], "currency": "INR"}}},
        }
    ).encode()
    event = provider.parse_webhook_event(payload, provider.generate_webhook_signature(payload))
    assert event["attempt_id"] == ""
    assert event["tenant_id"] == ""


def test_razorpay_get_payment_missing_currency_is_unverifiable() -> None:
    def transport(req: Any) -> tuple[int, bytes, dict[str, str]]:
        return (
            200,
            json.dumps(
                {
                    "id": "pay_missing_currency",
                    "amount": 5000,
                    "status": "captured",
                    "notes": {
                        "tenant_id": "tenant_01",
                        "intent_id": "intent_missing_currency",
                        "idempotency_key": "idem_missing_currency",
                    },
                }
            ).encode(),
            {},
        )

    with pytest.raises(InvalidPaymentError, match="currency"):
        _sandbox(transport).get_payment("tenant_01", "pay_missing_currency")


def test_razorpay_get_payment_timeout_preserves_known_attempt_context() -> None:
    def create_transport(req: Any) -> tuple[int, bytes, dict[str, str]]:
        return (
            201,
            json.dumps(
                {
                    "id": "order_known",
                    "status": "created",
                    "amount": 5000,
                    "currency": "USD",
                    "notes": {
                        "tenant_id": "tenant_01",
                        "intent_id": "intent_known",
                        "idempotency_key": "idem_known",
                    },
                }
            ).encode(),
            {},
        )

    provider = _sandbox(create_transport)
    created = provider.create_payment("tenant_01", "intent_known", Money(5000, "USD"), "idem_known")

    def timeout_transport(req: Any) -> tuple[int, bytes, dict[str, str]]:
        raise TimeoutError("read timed out")

    provider._transport = timeout_transport
    attempt = provider.get_payment("tenant_01", created.attempt_id)
    assert attempt.status is PaymentStatus.UNKNOWN
    assert attempt.amount == Money(5000, "USD")
    assert attempt.intent_id == "intent_known"
    assert attempt.idempotency_key == "idem_known"


def test_razorpay_get_payment_timeout_never_fabricates_unknown_context() -> None:
    def transport(req: Any) -> tuple[int, bytes, dict[str, str]]:
        raise TimeoutError("read timed out")

    with pytest.raises(InvalidPaymentError, match=r"context|unavailable"):
        _sandbox(transport).get_payment("tenant_01", "pay_never_seen")


@pytest.mark.parametrize("provider_kind", ["razorpay", "razorpay_sandbox", "stripe"])
def test_webhook_missing_currency_is_not_defaulted(provider_kind: str) -> None:
    if provider_kind == "razorpay":
        provider: Any = InMemoryRazorpaySimulator()
        payload = json.dumps(
            {
                "event": "payment.captured",
                "payload": {"payment": {"entity": {"id": "pay_1", "amount": 5000}}},
            }
        ).encode()
        signature = provider.generate_webhook_signature(payload)
        event = provider.parse_webhook_event(payload, signature)
    elif provider_kind == "razorpay_sandbox":
        provider = _sandbox()
        payload = json.dumps(
            {
                "event": "payment.captured",
                "payload": {"payment": {"entity": {"id": "pay_1", "amount": 5000}}},
            }
        ).encode()
        signature = provider.generate_webhook_signature(payload)
        event = provider.parse_webhook_event(payload, signature)
    else:
        provider = InMemoryStripeSimulator()
        payload = json.dumps(
            {"type": "payment_intent.succeeded", "data": {"object": {"id": "pi_1", "amount": 5000}}}
        ).encode()
        signature = provider.generate_webhook_signature(payload)
        event = provider.parse_webhook_event(payload, signature)

    assert event["data"]["currency"] is None


def test_missing_currency_failed_webhook_is_quarantined_without_transition() -> None:
    """F-42: missing webhook currency is unverifiable for failure events too."""
    provider = InMemoryRazorpaySimulator(auto_capture=False)
    tenant_id = "tenant_01"
    created = provider.create_payment(
        tenant_id, "intent_missing_currency", Money(5000, "INR"), "idem_missing_currency"
    )
    unknown = created.transition_to(PaymentStatus.UNKNOWN)
    repo = InMemoryPaymentRepository()
    repo.save(tenant_id, unknown)
    reconciler = PaymentReconciler(payment_provider=provider, payment_repo=repo)

    event_data = {
        "provider": "razorpay",
        "attempt_id": created.attempt_id,
        "provider_payment_id": created.provider_payment_id,
        "amount": 5000,
        "status": "failed",
        "notes": {"attempt_id": created.attempt_id, "tenant_id": tenant_id},
    }
    result = reconciler.reconcile_webhook_event(
        tenant_id,
        "payment.failed",
        {"provider": "razorpay", "attempt_id": created.attempt_id, "data": event_data},
    )
    assert result["status"] == "QUARANTINED"

    unchanged = repo.get(tenant_id, created.attempt_id)
    assert unchanged is not None
    assert unchanged.status is PaymentStatus.UNKNOWN

    # A currency-present failure remains actionable under the existing contract.
    explicit = dict(event_data, currency="INR")
    processed = reconciler.reconcile_webhook_event(
        tenant_id,
        "payment.failed",
        {"provider": "razorpay", "attempt_id": created.attempt_id, "data": explicit},
    )
    assert processed["status"] == "PROCESSED"
    failed = repo.get(tenant_id, created.attempt_id)
    assert failed is not None
    assert failed.status is PaymentStatus.FAILED
