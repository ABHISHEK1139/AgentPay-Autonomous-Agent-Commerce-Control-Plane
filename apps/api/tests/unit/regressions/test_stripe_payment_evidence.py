"""Stripe test mode must preserve provider evidence across pending and restart paths."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from dataclasses import replace
from typing import Any

import pytest

from agentpay.adapters.in_memory.payment_repository import InMemoryPaymentRepository
from agentpay.adapters.payments.stripe_test_mode_provider import StripeTestModeProvider
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.domain.errors import InvalidPaymentError
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentAttempt, PaymentStatus

KEY = "sk_test_valid_key_1234567890abcdef"


def _form_data(request: urllib.request.Request) -> dict[str, list[str]]:
    data = request.data if isinstance(request.data, bytes) else b""
    return urllib.parse.parse_qs(data.decode())


@pytest.mark.parametrize(
    "provider_status",
    ["requires_payment_method", "requires_confirmation", "requires_action", "processing"],
)
def test_unconfirmed_stripe_intent_is_never_authorized(provider_status: str) -> None:
    def transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        form = _form_data(request)
        response = {
            "id": "pi_pending",
            "amount": int(form["amount"][0]),
            "amount_received": 0,
            "currency": form["currency"][0],
            "status": provider_status,
            "livemode": False,
            "metadata": {
                key: form[f"metadata[{key}]"][0]
                for key in ("tenant_id", "intent_id", "attempt_id", "idempotency_key")
            },
        }
        return 200, json.dumps(response).encode(), {}

    provider = StripeTestModeProvider(
        api_key=KEY, transport=transport, confirm_on_create=False, auto_capture=True
    )
    attempt = provider.create_payment("tenant_01", "intent_01", Money(5000, "USD"), "idem_01")
    assert attempt.status is PaymentStatus.PENDING
    assert not attempt.is_successful


def test_stripe_create_rejects_provider_attempt_identity_mismatch() -> None:
    def transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        form = _form_data(request)
        response = {
            "id": "pi_attempt_identity_mismatch",
            "amount": int(form["amount"][0]),
            "amount_received": 0,
            "currency": form["currency"][0],
            "status": "processing",
            "livemode": False,
            "metadata": {
                "tenant_id": form["metadata[tenant_id]"][0],
                "intent_id": form["metadata[intent_id]"][0],
                "attempt_id": "pay_unrelated_attempt",
                "idempotency_key": form["metadata[idempotency_key]"][0],
            },
        }
        return 200, json.dumps(response).encode(), {}

    provider = StripeTestModeProvider(api_key=KEY, transport=transport)
    with pytest.raises(InvalidPaymentError, match="attempt identity does not match"):
        provider.create_payment(
            "tenant_01", "intent_attempt_identity", Money(5000, "USD"), "idem_attempt_identity"
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("amount", 4999, "amount"),
        ("amount", None, "amount"),
        ("currency", "eur", "currency"),
        ("currency", None, "currency"),
        ("livemode", True, "test-mode"),
        ("livemode", None, "test-mode"),
    ],
)
def test_stripe_create_rejects_capture_with_mismatched_provider_evidence(
    field: str, value: Any, message: str
) -> None:
    def transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        form = _form_data(request)
        response: dict[str, Any] = {
            "id": "pi_create_evidence",
            "amount": int(form["amount"][0]),
            "amount_received": int(form["amount"][0]),
            "currency": form["currency"][0],
            "status": "succeeded",
            "livemode": False,
            "metadata": {
                key: form[f"metadata[{key}]"][0]
                for key in ("tenant_id", "intent_id", "idempotency_key", "attempt_id")
            },
        }
        response[field] = value
        return 200, json.dumps(response).encode(), {}

    provider = StripeTestModeProvider(api_key=KEY, transport=transport)
    with pytest.raises(InvalidPaymentError, match=message):
        provider.create_payment(
            "tenant_01", "intent_create_evidence", Money(5000, "USD"), "idem_create_evidence"
        )


@pytest.mark.parametrize("status", [PaymentStatus.PENDING, PaymentStatus.UNKNOWN])
def test_stripe_reconciliation_after_restart_uses_persisted_provider_id(
    status: PaymentStatus,
) -> None:
    stored = PaymentAttempt(
        "pay_internal",
        "intent_original",
        "tenant_01",
        Money(5000, "EUR"),
        status,
        "idem_original",
        "stripe",
        provider_payment_id="pi_persisted",
    )
    repo = InMemoryPaymentRepository()
    repo.save(stored.tenant_id, stored)

    def transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        assert request.full_url.endswith("/payment_intents/pi_persisted")
        return (
            200,
            json.dumps(
                {
                    "id": "pi_persisted",
                    "amount": 5000,
                    "currency": "eur",
                    "status": "succeeded",
                    "amount_received": 5000,
                    "livemode": False,
                    "metadata": {
                        "tenant_id": stored.tenant_id,
                        "intent_id": stored.intent_id,
                        "idempotency_key": stored.idempotency_key,
                        "attempt_id": stored.attempt_id,
                    },
                }
            ).encode(),
            {},
        )

    provider = StripeTestModeProvider(api_key=KEY, transport=transport)
    refreshed = PaymentReconciler(provider, repo).reconcile_unknown_payment(
        stored.tenant_id, stored.attempt_id
    )
    assert refreshed.status is PaymentStatus.CAPTURED
    assert refreshed.amount == stored.amount
    assert refreshed.intent_id == stored.intent_id


@pytest.mark.parametrize("currency", [None, "", 123])
def test_stripe_polling_never_invents_missing_currency(currency: Any) -> None:
    def transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        return (
            200,
            json.dumps(
                {
                    "id": "pi_original",
                    "status": "succeeded",
                    "amount": 5000,
                    "currency": currency,
                    "amount_received": 5000,
                    "livemode": False,
                    "metadata": {
                        "tenant_id": "tenant_01",
                        "intent_id": "intent_original",
                        "attempt_id": "pi_original",
                        "idempotency_key": "idem_original",
                    },
                }
            ).encode(),
            {},
        )

    from agentpay.domain.errors import InvalidPaymentError

    with pytest.raises(InvalidPaymentError, match="currency"):
        StripeTestModeProvider(api_key=KEY, transport=transport).get_payment(
            "tenant_01", "pi_original"
        )


def test_stripe_poll_timeout_preserves_known_identity() -> None:
    should_timeout = False
    created_response: dict[str, Any] | None = None

    def transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        nonlocal created_response
        if should_timeout:
            raise TimeoutError("provider unavailable")
        if request.get_method() == "POST":
            form = _form_data(request)
            created_response = {
                "id": "pi_known",
                "amount": int(form["amount"][0]),
                "amount_received": 0,
                "currency": form["currency"][0],
                "status": "processing",
                "livemode": False,
                "metadata": {
                    key: form[f"metadata[{key}]"][0]
                    for key in ("tenant_id", "intent_id", "attempt_id", "idempotency_key")
                },
            }
        return (
            200,
            json.dumps(created_response).encode(),
            {},
        )

    provider = StripeTestModeProvider(api_key=KEY, transport=transport)
    stored = provider.create_payment("tenant_01", "intent_known", Money(1234, "EUR"), "idem_known")
    should_timeout = True
    observed = provider.get_payment("tenant_01", stored.attempt_id)
    assert observed == replace(
        stored,
        status=PaymentStatus.UNKNOWN,
        updated_at=observed.updated_at,
        failure_reason="Gateway timeout; reconciliation required",
    )


def test_stripe_restart_poll_timeout_does_not_fabricate_payment_identity() -> None:
    stored = PaymentAttempt(
        "pay_persisted",
        "intent_persisted",
        "tenant_01",
        Money(5000, "EUR"),
        PaymentStatus.UNKNOWN,
        "idem_persisted",
        "stripe",
        provider_payment_id="pi_persisted_timeout",
    )
    repo = InMemoryPaymentRepository()
    repo.save(stored.tenant_id, stored)

    def timeout_transport(_request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        raise TimeoutError("provider read timed out")

    provider = StripeTestModeProvider(api_key=KEY, transport=timeout_transport)
    with pytest.raises(InvalidPaymentError, match="context is unavailable"):
        PaymentReconciler(provider, repo).reconcile_unknown_payment(
            stored.tenant_id, stored.attempt_id
        )
    assert repo.get(stored.tenant_id, stored.attempt_id) == stored


def test_stripe_create_timeout_retry_preserves_attempt_identity() -> None:
    should_timeout = True

    def transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        nonlocal should_timeout
        if should_timeout:
            should_timeout = False
            raise TimeoutError("provider create response was lost")
        form = _form_data(request)
        response = {
            "id": "pi_timeout_recovered",
            "amount": int(form["amount"][0]),
            "amount_received": 5000,
            "currency": form["currency"][0],
            "status": "succeeded",
            "livemode": False,
            "metadata": {
                key: form[f"metadata[{key}]"][0]
                for key in ("tenant_id", "intent_id", "attempt_id", "idempotency_key")
            },
        }
        return 200, json.dumps(response).encode(), {}

    provider = StripeTestModeProvider(api_key=KEY, transport=transport)
    unknown = provider.create_payment(
        "tenant_01", "intent_timeout", Money(5000, "USD"), "idem_timeout_replay"
    )
    recovered = provider.create_payment(
        "tenant_01", "intent_timeout", Money(5000, "USD"), "idem_timeout_replay"
    )

    assert unknown.status is PaymentStatus.UNKNOWN
    assert recovered.status is PaymentStatus.CAPTURED
    assert recovered.attempt_id == unknown.attempt_id


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("status", "processing", "not succeeded"),
        ("id", "pi_unrelated", "mismatched payment intent ID"),
        ("id", None, "mismatched payment intent ID"),
        ("amount_received", 4999, "captured amount"),
        ("amount_received", None, "captured amount"),
        ("currency", "eur", "capture currency"),
        ("currency", None, "capture currency"),
        ("livemode", True, "test-mode"),
        ("livemode", None, "test-mode"),
    ],
)
def test_stripe_capture_rejects_unverified_provider_response(
    field: str, value: Any, message: str
) -> None:
    capture_response: dict[str, Any] = {
        "id": "pi_capture_evidence",
        "amount": 5000,
        "amount_received": 5000,
        "currency": "usd",
        "status": "succeeded",
        "livemode": False,
        "metadata": {
            "tenant_id": "tenant_01",
            "intent_id": "intent_capture_evidence",
            "attempt_id": "pi_capture_evidence",
            "idempotency_key": "idem_capture_evidence",
        },
    }
    capture_response[field] = value

    def transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        if request.get_method() == "GET":
            response = {
                "id": "pi_capture_evidence",
                "amount": 5000,
                "currency": "usd",
                "status": "requires_capture",
                "livemode": False,
                "metadata": {
                    "tenant_id": "tenant_01",
                    "intent_id": "intent_capture_evidence",
                    "attempt_id": "pi_capture_evidence",
                    "idempotency_key": "idem_capture_evidence",
                },
            }
        else:
            response = capture_response
        return 200, json.dumps(response).encode(), {}

    provider = StripeTestModeProvider(api_key=KEY, transport=transport)
    with pytest.raises(InvalidPaymentError, match=message):
        provider.capture_payment("tenant_01", "pi_capture_evidence")


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        [],
        {"tenant_id": ""},
        {"tenant_id": "tenant_other"},
        {
            "tenant_id": "tenant_01",
            "intent_id": "intent_capture_evidence",
            "attempt_id": "other_attempt",
            "idempotency_key": "idem_capture_evidence",
        },
    ],
)
def test_stripe_capture_rejects_missing_or_conflicting_identity(metadata: Any) -> None:
    response: dict[str, Any] = {
        "id": "pi_capture_evidence",
        "amount": 5000,
        "amount_received": 5000,
        "currency": "usd",
        "status": "succeeded",
        "livemode": False,
        "metadata": {
            "tenant_id": "tenant_01",
            "intent_id": "intent_capture_evidence",
            "attempt_id": "pi_capture_evidence",
            "idempotency_key": "idem_capture_evidence",
        },
    }
    if metadata is None:
        response.pop("metadata")
    else:
        response["metadata"] = metadata

    def transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        if request.get_method() == "GET":
            authorized = dict(response)
            authorized["status"] = "requires_capture"
            authorized["amount_received"] = 0
            return 200, json.dumps(authorized).encode(), {}
        return 200, json.dumps(response).encode(), {}

    with pytest.raises(InvalidPaymentError, match=r"metadata|tenant|attempt"):
        StripeTestModeProvider(api_key=KEY, transport=transport).capture_payment(
            "tenant_01", "pi_capture_evidence"
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("amount", 4999, "amount"),
        ("amount_received", 4999, "captured amount"),
    ],
)
def test_stripe_poll_rejects_captured_amount_not_matching_payment(
    field: str, value: Any, message: str
) -> None:
    attempt_id = ""

    def create_transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        nonlocal attempt_id
        if request.get_method() == "POST":
            form = _form_data(request)
            attempt_id = form["metadata[attempt_id]"][0]
            response = {
                "id": "pi_poll_amount",
                "amount": int(form["amount"][0]),
                "amount_received": 0,
                "currency": form["currency"][0],
                "status": "processing",
                "livemode": False,
                "metadata": {
                    key: form[f"metadata[{key}]"][0]
                    for key in ("tenant_id", "intent_id", "attempt_id", "idempotency_key")
                },
            }
            return 200, json.dumps(response).encode(), {}
        response = {
            "id": "pi_poll_amount",
            "amount": 5000,
            "amount_received": 5000,
            "currency": "usd",
            "status": "succeeded",
            "livemode": False,
            "metadata": {
                "tenant_id": "tenant_01",
                "intent_id": "intent_poll_amount",
                "attempt_id": attempt_id,
                "idempotency_key": "idem_poll_amount",
            },
        }
        response[field] = value
        return 200, json.dumps(response).encode(), {}

    provider = StripeTestModeProvider(api_key=KEY, transport=create_transport)
    created = provider.create_payment(
        "tenant_01", "intent_poll_amount", Money(5000, "USD"), "idem_poll_amount"
    )
    with pytest.raises(InvalidPaymentError, match=message):
        provider.get_payment("tenant_01", created.attempt_id)


@pytest.mark.parametrize(
    "metadata",
    [None, {}, {"tenant_id": ""}, {"tenant_id": None}, {"tenant_id": 7}],
)
def test_stripe_poll_rejects_missing_or_invalid_tenant_identity(metadata: Any) -> None:
    response: dict[str, Any] = {
        "id": "pi_unbound_tenant",
        "amount": 5000,
        "currency": "usd",
        "status": "succeeded",
        "amount_received": 5000,
        "livemode": False,
    }
    if metadata is not None:
        response["metadata"] = metadata

    def transport(_request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        return 200, json.dumps(response).encode(), {}

    with pytest.raises(InvalidPaymentError, match=r"metadata|tenant identity"):
        StripeTestModeProvider(api_key=KEY, transport=transport).get_payment(
            "tenant_01", "pi_unbound_tenant"
        )


def test_stripe_refund_does_not_run_without_provider_tenant_identity() -> None:
    methods: list[str] = []

    def transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        methods.append(request.get_method())
        if request.get_method() == "POST":
            return (
                200,
                json.dumps(
                    {
                        "id": "re_unbound_tenant",
                        "amount": 1000,
                        "currency": "usd",
                        "payment_intent": "pi_unbound_tenant",
                        "status": "succeeded",
                    }
                ).encode(),
                {},
            )
        return (
            200,
            json.dumps(
                {
                    "id": "pi_unbound_tenant",
                    "amount": 5000,
                    "currency": "usd",
                    "status": "succeeded",
                    "amount_received": 5000,
                    "livemode": False,
                }
            ).encode(),
            {},
        )

    provider = StripeTestModeProvider(api_key=KEY, transport=transport)
    with pytest.raises(InvalidPaymentError, match=r"metadata|tenant identity"):
        provider.refund("tenant_01", "pi_unbound_tenant", Money(1000, "USD"), "requested")
    assert methods == ["GET"]


def test_stripe_capture_context_remains_captured_after_poll_timeout() -> None:
    capture_completed = False

    def transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        nonlocal capture_completed
        if request.get_method() == "GET":
            if capture_completed:
                raise TimeoutError("provider read timed out")
            response = {
                "id": "pi_capture_context",
                "amount": 5000,
                "currency": "usd",
                "status": "requires_capture",
                "livemode": False,
                "metadata": {
                    "tenant_id": "tenant_01",
                    "intent_id": "intent_capture_context",
                    "attempt_id": "pi_capture_context",
                    "idempotency_key": "idem_capture_context",
                },
            }
        else:
            capture_completed = True
            response = {
                "id": "pi_capture_context",
                "amount": 5000,
                "amount_received": 5000,
                "currency": "usd",
                "status": "succeeded",
                "livemode": False,
                "metadata": {
                    "tenant_id": "tenant_01",
                    "intent_id": "intent_capture_context",
                    "attempt_id": "pi_capture_context",
                    "idempotency_key": "idem_capture_context",
                },
            }
        return 200, json.dumps(response).encode(), {}

    provider = StripeTestModeProvider(api_key=KEY, transport=transport)
    captured = provider.capture_payment("tenant_01", "pi_capture_context")
    assert captured.status is PaymentStatus.CAPTURED
    observed = provider.get_payment("tenant_01", "pi_capture_context")
    assert observed.status is PaymentStatus.CAPTURED
