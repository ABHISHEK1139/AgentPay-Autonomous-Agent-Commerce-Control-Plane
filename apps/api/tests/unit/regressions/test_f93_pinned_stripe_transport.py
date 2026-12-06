"""Stripe provider requests must use validated pinned transport and reject redirects."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Any

import pytest

from agentpay.adapters.payments import stripe_test_mode_provider as module
from agentpay.adapters.payments.stripe_test_mode_provider import StripeTestModeProvider
from agentpay.domain.errors import InvalidPaymentError
from agentpay.domain.money import Money
from agentpay.infrastructure.resilience.retry import RetryPolicy
from agentpay.security.ssrf import ValidatedTarget


class _Response:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body


class _Socket:
    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def settimeout(self, timeout: float) -> None:
        self.timeouts.append(timeout)


class _Connection:
    def __init__(self, response: _Response) -> None:
        self.timeout = 0.0
        self.sock = _Socket()
        self.response = response
        self.calls: list[tuple[Any, ...]] = []

    def connect(self) -> None:
        self.calls.append(("connect",))

    def request(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(("request", *args, kwargs))
        if self.response.status == 200:
            form = urllib.parse.parse_qs(kwargs["body"].decode("utf-8"))
            body = {
                "id": "pi_pinned",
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
            self.response = _Response(200, json.dumps(body).encode())

    def getresponse(self) -> _Response:
        return self.response

    def close(self) -> None:
        self.calls.append(("close",))


@pytest.mark.parametrize("status", [200, 302])
def test_stripe_production_transport_uses_pinned_connection_and_rejects_redirects(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    target = ValidatedTarget(
        original_url="https://api.stripe.com/v1/payment_intents",
        scheme="https",
        host="api.stripe.com",
        port=443,
        path="/v1/payment_intents",
        query="",
        resolved_ips=("203.0.113.11",),
    )
    connection = _Connection(_Response(status, b"{}"))

    def open_connection(validated: ValidatedTarget, timeout: float) -> _Connection:
        assert validated is target
        connection.timeout = timeout
        return connection

    monkeypatch.setattr(module, "validate_outbound_url", lambda *a, **kw: target)
    monkeypatch.setattr(module, "open_pinned_connection", open_connection, raising=False)

    def no_urlopen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Stripe live transport must use the pinned connection")

    monkeypatch.setattr(urllib.request, "urlopen", no_urlopen)
    provider = StripeTestModeProvider(
        api_key="sk_test_valid_key_1234567890abcdef",
        connect_timeout_seconds=1.25,
        read_timeout_seconds=2.5,
    )

    if status == 302:
        with pytest.raises(InvalidPaymentError, match="redirect"):
            provider.create_payment("tenant_01", "intent_01", Money(5000, "USD"), "idem_1")
    else:
        attempt = provider.create_payment("tenant_01", "intent_01", Money(5000, "USD"), "idem_1")
        assert attempt.provider_payment_id == "pi_pinned"

    assert connection.timeout == 1.25
    assert connection.sock.timeouts == [2.5]
    assert connection.calls[0] == ("connect",)
    assert connection.calls[-1] == ("close",)
    assert connection.calls[1][2] == target.path_with_query
    assert connection.calls[1][3]["headers"]["Authorization"].startswith("Bearer ")


def test_stripe_pinned_socket_errors_are_translated_to_payment_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = ValidatedTarget(
        original_url="https://api.stripe.com/v1/payment_intents",
        scheme="https",
        host="api.stripe.com",
        port=443,
        path="/v1/payment_intents",
        query="",
        resolved_ips=("203.0.113.11",),
    )

    class _FailedConnection:
        def connect(self) -> None:
            raise ConnectionRefusedError("test connection refused")

        def close(self) -> None:
            pass

    monkeypatch.setattr(module, "validate_outbound_url", lambda *a, **kw: target)
    monkeypatch.setattr(module, "open_pinned_connection", lambda *a, **kw: _FailedConnection())
    provider = StripeTestModeProvider(
        api_key="sk_test_valid_key_1234567890abcdef",
    )

    with pytest.raises(InvalidPaymentError, match="network communication error"):
        provider.create_payment("tenant_01", "intent_01", Money(5000, "USD"), "idem_1")


def test_stripe_idempotent_reads_retry_transient_transport_errors() -> None:
    calls = 0

    def flaky_transport(_request: Any) -> tuple[int, bytes, dict[str, str]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionResetError("temporary connection reset")
        return 200, b"{}", {}

    provider = StripeTestModeProvider(
        api_key="sk_test_valid_key_1234567890abcdef",
        transport=flaky_transport,
        retry_policy=RetryPolicy(
            max_retries=1,
            initial_delay_seconds=0,
            max_delay_seconds=0,
            jitter=False,
        ),
    )

    assert provider._request("GET", "/test", is_idempotent=True) == (200, {})
    assert calls == 2


def test_stripe_non_idempotent_mutations_do_not_retry_transport_errors() -> None:
    calls = 0

    def flaky_transport(_request: Any) -> tuple[int, bytes, dict[str, str]]:
        nonlocal calls
        calls += 1
        raise ConnectionResetError("temporary connection reset")

    provider = StripeTestModeProvider(
        api_key="sk_test_valid_key_1234567890abcdef",
        transport=flaky_transport,
        retry_policy=RetryPolicy(
            max_retries=3,
            initial_delay_seconds=0,
            max_delay_seconds=0,
            jitter=False,
        ),
    )

    with pytest.raises(InvalidPaymentError, match="network communication error"):
        provider._request("POST", "/test", {}, is_idempotent=False)
    assert calls == 1
