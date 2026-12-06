"""Unit tests for StripeTestModeProvider (Req 24.1, 24.2, 24.5)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import pytest

from agentpay.adapters.payments.stripe_test_mode_provider import (
    StripeTestModeConfig,
    StripeTestModeCredentialError,
    StripeTestModeProvider,
    StripeWebhookSignatureError,
    _flatten_for_stripe_form,
    derive_stripe_idempotency_key,
)
from agentpay.config.config import LivePaymentDisabledError
from agentpay.domain.errors import InvalidCurrencyError, InvalidPaymentError
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentStatus

VALID_TEST_KEY = "sk_test_valid_key_1234567890abcdef"
VALID_WEBHOOK_SECRET = "whsec_test_stripe_secret_32bytes_min"


def test_credential_validation_empty_or_whitespace() -> None:
    with pytest.raises(StripeTestModeCredentialError, match="missing or empty"):
        StripeTestModeProvider(api_key="")
    with pytest.raises(StripeTestModeCredentialError, match="missing or empty"):
        StripeTestModeProvider(api_key="   ")


def test_credential_validation_live_keys_prohibited() -> None:
    with pytest.raises(LivePaymentDisabledError, match="live key prefix is prohibited"):
        StripeTestModeProvider(api_key="sk_live_1234567890abcdef")
    with pytest.raises(LivePaymentDisabledError, match="live key prefix is prohibited"):
        StripeTestModeProvider(api_key="rk_live_1234567890abcdef")


def test_credential_validation_must_start_with_sk_test() -> None:
    with pytest.raises(StripeTestModeCredentialError, match="must begin with 'sk_test_'"):
        StripeTestModeProvider(api_key="pk_test_1234567890abcdef")
    with pytest.raises(StripeTestModeCredentialError, match="must begin with 'sk_test_'"):
        StripeTestModeProvider(api_key="invalid_test_key_1234")


def test_credential_validation_length_minimum() -> None:
    with pytest.raises(StripeTestModeCredentialError, match="at least 16 chars"):
        StripeTestModeProvider(api_key="sk_test_short")


def test_credential_validation_placeholder_prohibited() -> None:
    with pytest.raises(StripeTestModeCredentialError, match="placeholder string"):
        StripeTestModeProvider(api_key="sk_test_dummy_key_12345678")
    with pytest.raises(StripeTestModeCredentialError, match="placeholder string"):
        StripeTestModeProvider(api_key="sk_test_replace_me_12345678")


def test_credential_validation_valid_key() -> None:
    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, webhook_secret=VALID_WEBHOOK_SECRET)
    assert provider.api_key == VALID_TEST_KEY
    assert provider.webhook_secret == VALID_WEBHOOK_SECRET


def test_provider_initialization_with_config() -> None:
    cfg = StripeTestModeConfig(
        api_key=VALID_TEST_KEY,
        webhook_secret=VALID_WEBHOOK_SECRET,
        auto_capture=False,
    )
    provider = StripeTestModeProvider(config=cfg)
    assert provider.api_key == VALID_TEST_KEY
    assert provider.webhook_secret == VALID_WEBHOOK_SECRET
    assert not provider.auto_capture


def test_derive_stripe_idempotency_key_properties() -> None:
    key = derive_stripe_idempotency_key("tenant_01", "idem_42")
    assert key.startswith("agentpay-")
    assert len(key) == 73
    assert key.isascii()
    assert "tenant_01" not in key
    assert "idem_42" not in key
    assert key == derive_stripe_idempotency_key("tenant_01", "idem_42")


def test_flatten_for_stripe_form() -> None:
    nested = {
        "amount": 5000,
        "currency": "usd",
        "confirm": True,
        "metadata": {
            "tenant_id": "tenant_01",
            "intent_id": "intent_01",
        },
        "none_val": None,
    }
    flattened = _flatten_for_stripe_form(nested)
    assert flattened["amount"] == "5000"
    assert flattened["currency"] == "usd"
    assert flattened["confirm"] == "true"
    assert flattened["metadata[tenant_id]"] == "tenant_01"
    assert flattened["metadata[intent_id]"] == "intent_01"
    assert "none_val" not in flattened


def test_create_payment_auto_capture_success() -> None:
    requests_log: list[urllib.request.Request] = []

    def fake_transport(req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        requests_log.append(req)
        request_data = req.data if isinstance(req.data, bytes) else b""
        form = urllib.parse.parse_qs(request_data.decode())
        resp_data = {
            "id": "pi_test_1234567890",
            "amount": 5000,
            "amount_received": 5000,
            "currency": "usd",
            "status": "succeeded",
            "livemode": False,
            "metadata": {
                "tenant_id": "tenant_01",
                "intent_id": "intent_01",
                "attempt_id": form["metadata[attempt_id]"][0],
                "idempotency_key": "idem_01",
            },
        }
        return 200, json.dumps(resp_data).encode("utf-8"), {"Content-Type": "application/json"}

    provider = StripeTestModeProvider(
        api_key=VALID_TEST_KEY,
        webhook_secret=VALID_WEBHOOK_SECRET,
        transport=fake_transport,
        auto_capture=True,
    )

    attempt = provider.create_payment("tenant_01", "intent_01", Money(5000, "USD"), "idem_01")
    assert attempt.tenant_id == "tenant_01"
    assert attempt.intent_id == "intent_01"
    assert attempt.status == PaymentStatus.CAPTURED
    assert attempt.provider_payment_id == "pi_test_1234567890"

    assert len(requests_log) == 1
    req = requests_log[0]
    assert req.headers.get("Authorization") == f"Bearer {VALID_TEST_KEY}"
    assert "Idempotency-key" in req.headers or "Idempotency-Key" in req.headers
    assert "Traceparent" in req.headers or "traceparent" in req.headers


def test_create_payment_manual_capture_success() -> None:
    def fake_transport(req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        request_data = req.data if isinstance(req.data, bytes) else b""
        form = urllib.parse.parse_qs(request_data.decode())
        resp_data = {
            "id": "pi_test_manual_123",
            "amount": 5000,
            "currency": "usd",
            "status": "requires_capture",
            "livemode": False,
            "metadata": {
                "tenant_id": "tenant_01",
                "intent_id": "intent_01",
                "attempt_id": form["metadata[attempt_id]"][0],
                "idempotency_key": "idem_01",
            },
        }
        return 200, json.dumps(resp_data).encode("utf-8"), {"Content-Type": "application/json"}

    provider = StripeTestModeProvider(
        api_key=VALID_TEST_KEY,
        transport=fake_transport,
        auto_capture=False,
    )

    attempt = provider.create_payment("tenant_01", "intent_01", Money(5000, "USD"), "idem_01")
    assert attempt.status == PaymentStatus.AUTHORIZED


def test_create_payment_rejects_non_positive_amount() -> None:
    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY)
    with pytest.raises(InvalidPaymentError, match="positive minor units"):
        provider.create_payment("tenant_01", "intent_01", Money(0, "USD"), "idem_01")


def test_create_payment_rejects_unsupported_currency() -> None:
    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY)
    with pytest.raises(InvalidCurrencyError):
        provider.create_payment("tenant_01", "intent_01", Money(5000, "XYZ"), "idem_01")


def test_create_payment_network_timeout_returns_unknown() -> None:
    def timing_out_transport(_req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        raise TimeoutError("Connection timed out")

    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, transport=timing_out_transport)
    attempt = provider.create_payment("tenant_01", "intent_01", Money(5000, "USD"), "idem_timeout")
    assert attempt.status == PaymentStatus.UNKNOWN
    assert attempt.failure_reason == "Gateway timeout; reconciliation required"
    assert attempt.provider_payment_id is None


def test_create_payment_http_error_redacts_api_key() -> None:
    def error_transport(_req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        error_resp = {
            "error": {
                "message": f"Your key {VALID_TEST_KEY} is restricted",
                "type": "invalid_request_error",
            }
        }
        return 400, json.dumps(error_resp).encode("utf-8"), {"Content-Type": "application/json"}

    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, transport=error_transport)
    with pytest.raises(InvalidPaymentError) as exc_info:
        provider.create_payment("tenant_01", "intent_01", Money(5000, "USD"), "idem_err")
    assert VALID_TEST_KEY not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_get_payment_success() -> None:
    def fake_transport(req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        assert req.get_method() == "GET"
        resp_data = {
            "id": "pi_get_123",
            "amount": 2500,
            "currency": "usd",
            "status": "succeeded",
            "amount_received": 2500,
            "livemode": False,
            "metadata": {
                "tenant_id": "tenant_01",
                "intent_id": "intent_get_01",
                "attempt_id": "pi_get_123",
                "idempotency_key": "idem_get_01",
            },
        }
        return 200, json.dumps(resp_data).encode("utf-8"), {"Content-Type": "application/json"}

    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, transport=fake_transport)
    attempt = provider.get_payment("tenant_01", "pi_get_123")
    assert attempt.tenant_id == "tenant_01"
    assert attempt.status == PaymentStatus.CAPTURED
    assert attempt.amount == Money(2500, "USD")


def test_get_payment_cross_tenant_denied() -> None:
    def fake_transport(_req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        resp_data = {
            "id": "pi_cross_123",
            "amount": 2500,
            "currency": "usd",
            "status": "succeeded",
            "metadata": {
                "tenant_id": "tenant_other",
            },
        }
        return 200, json.dumps(resp_data).encode("utf-8"), {"Content-Type": "application/json"}

    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, transport=fake_transport)
    with pytest.raises(InvalidPaymentError, match="belongs to tenant 'tenant_other'"):
        provider.get_payment("tenant_01", "pi_cross_123")


def test_get_payment_timeout_without_attempt_context_fails_closed() -> None:
    def timing_out_transport(_req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        raise TimeoutError("timed out")

    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, transport=timing_out_transport)
    with pytest.raises(InvalidPaymentError, match="context is unavailable"):
        provider.get_payment("tenant_01", "pi_timeout_123")


def test_capture_payment_flow() -> None:
    call_log: list[str] = []

    def fake_transport(req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        call_log.append(f"{req.get_method()} {req.full_url}")
        if req.get_method() == "GET":
            return (
                200,
                json.dumps(
                    {
                        "id": "pi_cap_123",
                        "amount": 3000,
                        "amount_received": 0,
                        "currency": "usd",
                        "status": "requires_capture",
                        "livemode": False,
                        "metadata": {
                            "tenant_id": "tenant_01",
                            "intent_id": "intent_cap",
                            "attempt_id": "pi_cap_123",
                            "idempotency_key": "idem_cap",
                        },
                    }
                ).encode("utf-8"),
                {},
            )
        elif req.get_method() == "POST":
            return (
                200,
                json.dumps(
                    {
                        "id": "pi_cap_123",
                        "amount": 3000,
                        "amount_received": 3000,
                        "currency": "usd",
                        "status": "succeeded",
                        "livemode": False,
                        "metadata": {
                            "tenant_id": "tenant_01",
                            "intent_id": "intent_cap",
                            "attempt_id": "pi_cap_123",
                            "idempotency_key": "idem_cap",
                        },
                    }
                ).encode("utf-8"),
                {},
            )
        return 404, b"{}", {}

    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, transport=fake_transport)
    captured = provider.capture_payment("tenant_01", "pi_cap_123")
    assert captured.status == PaymentStatus.CAPTURED
    assert any("capture" in url for url in call_log)


def test_capture_payment_already_captured_is_idempotent() -> None:
    def fake_transport(_req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        return (
            200,
            json.dumps(
                {
                    "id": "pi_cap_done",
                    "amount": 3000,
                    "currency": "usd",
                    "status": "succeeded",
                    "amount_received": 3000,
                    "livemode": False,
                    "metadata": {
                        "tenant_id": "tenant_01",
                        "intent_id": "intent_cap_done",
                        "attempt_id": "pi_cap_done",
                        "idempotency_key": "idem_cap_done",
                    },
                }
            ).encode("utf-8"),
            {},
        )

    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, transport=fake_transport)
    captured = provider.capture_payment("tenant_01", "pi_cap_done")
    assert captured.status == PaymentStatus.CAPTURED


def test_capture_payment_invalid_status_raises_error() -> None:
    def fake_transport(_req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        return (
            200,
            json.dumps(
                {
                    "id": "pi_cap_failed",
                    "amount": 3000,
                    "currency": "usd",
                    "status": "canceled",
                    "livemode": False,
                    "metadata": {
                        "tenant_id": "tenant_01",
                        "intent_id": "intent_cap_failed",
                        "attempt_id": "pi_cap_failed",
                        "idempotency_key": "idem_cap_failed",
                    },
                }
            ).encode("utf-8"),
            {},
        )

    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, transport=fake_transport)
    with pytest.raises(InvalidPaymentError, match="non-authorizable status"):
        provider.capture_payment("tenant_01", "pi_cap_failed")


def test_refund_success() -> None:
    captured_refund_payload: dict[str, Any] = {}

    def fake_transport(req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        if req.get_method() == "GET":
            return (
                200,
                json.dumps(
                    {
                        "id": "pi_ref_123",
                        "amount": 5000,
                        "currency": "usd",
                        "status": "succeeded",
                        "amount_received": 5000,
                        "livemode": False,
                        "metadata": {
                            "tenant_id": "tenant_01",
                            "intent_id": "intent_ref",
                            "attempt_id": "pi_ref_123",
                            "idempotency_key": "idem_ref",
                        },
                    }
                ).encode("utf-8"),
                {},
            )
        elif req.get_method() == "POST":
            raw_data = req.data if isinstance(req.data, bytes) else b""
            body = raw_data.decode("utf-8") if raw_data else ""
            captured_refund_payload.update(urllib.parse.parse_qs(body))
            return (
                200,
                json.dumps(
                    {
                        "id": "re_test_987",
                        "amount": 2000,
                        "currency": "usd",
                        "status": "succeeded",
                        "payment_intent": "pi_ref_123",
                        "metadata": {"tenant_id": "tenant_01", "attempt_id": "pi_ref_123"},
                    }
                ).encode("utf-8"),
                {},
            )
        return 404, b"{}", {}

    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, transport=fake_transport)
    refund = provider.refund("tenant_01", "pi_ref_123", Money(2000, "USD"), "requested_by_customer")
    assert refund.refund_id == "re_test_987"
    assert refund.amount == Money(2000, "USD")
    assert refund.reason == "requested_by_customer"
    assert refund.tenant_id == "tenant_01"


@pytest.mark.parametrize(
    "response, message",
    [
        ({"amount": 2000, "currency": "usd", "status": "succeeded"}, "refund id"),
        ({"id": "  ", "amount": 2000, "currency": "usd", "status": "succeeded"}, "refund id"),
        ({"id": "re_1", "amount": 1999, "currency": "usd", "status": "succeeded"}, "amount"),
        ({"id": "re_1", "amount": 2000, "currency": "eur", "status": "succeeded"}, "currency"),
        ({"id": "re_1", "amount": 2000, "currency": "usd", "status": "pending"}, "status"),
        (
            {
                "id": "re_1",
                "amount": 2000,
                "currency": "usd",
                "status": "succeeded",
                "payment_intent": "pi_other",
            },
            "different payment intent",
        ),
        (
            {
                "id": "re_1",
                "amount": 2000,
                "currency": "usd",
                "status": "succeeded",
                "metadata": {"tenant_id": "tenant_01", "attempt_id": "pay_internal"},
            },
            "missing or references a different payment intent",
        ),
        (
            {
                "id": "re_1",
                "amount": 2000,
                "currency": "usd",
                "status": "succeeded",
                "payment_intent": "pi_ref_123",
            },
            "missing metadata",
        ),
        (
            {
                "id": "re_1",
                "amount": 2000,
                "currency": "usd",
                "status": "succeeded",
                "payment_intent": "pi_ref_123",
                "metadata": {"tenant_id": "tenant_other", "attempt_id": "pay_internal"},
            },
            "metadata does not match",
        ),
    ],
)
def test_refund_rejects_unverified_provider_response(
    response: dict[str, Any], message: str
) -> None:
    def transport(request: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        if request.get_method() == "GET":
            return (
                200,
                json.dumps(
                    {
                        "id": "pi_ref_123",
                        "amount": 5000,
                        "currency": "usd",
                        "status": "succeeded",
                        "amount_received": 5000,
                        "livemode": False,
                        "metadata": {
                            "tenant_id": "tenant_01",
                            "intent_id": "intent_ref",
                            "attempt_id": "pay_internal",
                            "idempotency_key": "idem_ref",
                        },
                    }
                ).encode(),
                {},
            )
        return 200, json.dumps(response).encode(), {}

    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, transport=transport)
    provider.register_provider_payment_id("pay_internal", "pi_ref_123")
    with pytest.raises(InvalidPaymentError, match=message):
        provider.refund("tenant_01", "pay_internal", Money(2000, "USD"), "reason")


def test_refund_rejects_invalid_amounts() -> None:
    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY)
    with pytest.raises(InvalidPaymentError, match="strictly positive"):
        provider.refund("tenant_01", "pi_ref_123", Money(0, "USD"), "reason")


def test_refund_rejects_excess_amount_or_currency_mismatch() -> None:
    def fake_transport(_req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        return (
            200,
            json.dumps(
                {
                    "id": "pi_ref_123",
                    "amount": 5000,
                    "currency": "usd",
                    "status": "succeeded",
                    "amount_received": 5000,
                    "livemode": False,
                    "metadata": {
                        "tenant_id": "tenant_01",
                        "intent_id": "intent_ref",
                        "attempt_id": "pi_ref_123",
                        "idempotency_key": "idem_ref",
                    },
                }
            ).encode("utf-8"),
            {},
        )

    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, transport=fake_transport)
    with pytest.raises(InvalidPaymentError, match="exceeds payment amount"):
        provider.refund("tenant_01", "pi_ref_123", Money(6000, "USD"), "reason")
    with pytest.raises(InvalidPaymentError, match="currency"):
        provider.refund("tenant_01", "pi_ref_123", Money(2000, "EUR"), "reason")


def test_webhook_signature_generation_and_verification() -> None:
    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, webhook_secret=VALID_WEBHOOK_SECRET)
    payload = b'{"id": "evt_test", "type": "payment_intent.succeeded"}'
    ts = 1700000000
    header = provider.generate_webhook_signature(payload, timestamp=ts)
    assert header.startswith(f"t={ts},v1=")

    # Valid verification at current_time=ts
    assert provider.verify_webhook_signature(
        payload, header, tolerance_seconds=300, current_time=ts
    )

    # Tolerance bound check: ts + 299 is valid
    assert provider.verify_webhook_signature(
        payload, header, tolerance_seconds=300, current_time=ts + 299
    )

    # Tolerance bound check: ts + 301 is expired
    assert not provider.verify_webhook_signature(
        payload, header, tolerance_seconds=300, current_time=ts + 301
    )

    # Corrupted header or payload fails
    assert not provider.verify_webhook_signature(payload + b"tampered", header, current_time=ts)
    assert not provider.verify_webhook_signature(payload, "invalid_header", current_time=ts)


def test_parse_webhook_event() -> None:
    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, webhook_secret=VALID_WEBHOOK_SECRET)
    payload = json.dumps(
        {
            "id": "evt_test_01",
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "id": "pi_evt_123",
                    "amount": 4500,
                    "currency": "usd",
                    "status": "succeeded",
                    "metadata": {
                        "tenant_id": "tenant_hook",
                        "attempt_id": "pay_hook_99",
                    },
                }
            },
        }
    ).encode("utf-8")

    ts = 1700000000
    sig = provider.generate_webhook_signature(payload, timestamp=ts)

    event = provider.parse_webhook_event(payload, sig, tolerance_seconds=300, current_time=ts)
    assert event["event_type"] == "payment.captured"
    assert event["provider"] == "stripe"
    assert event["tenant_id"] == "tenant_hook"
    assert event["attempt_id"] == "pay_hook_99"
    assert event["data"]["provider_payment_id"] == "pi_evt_123"
    assert event["data"]["amount"] == 4500
    assert event["data"]["currency"] == "USD"


def test_parse_webhook_event_invalid_sig_raises() -> None:
    provider = StripeTestModeProvider(api_key=VALID_TEST_KEY, webhook_secret=VALID_WEBHOOK_SECRET)
    payload = b'{"type": "payment_intent.succeeded"}'
    with pytest.raises(StripeWebhookSignatureError):
        provider.parse_webhook_event(payload, "invalid_sig")
