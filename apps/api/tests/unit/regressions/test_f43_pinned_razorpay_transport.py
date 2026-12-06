"""Regression for F-43 pinned Razorpay transport and redirect rejection."""

from __future__ import annotations

import urllib.request
from typing import Any

import pytest

from agentpay.adapters import razorpay_sandbox_provider as module
from agentpay.adapters.razorpay_sandbox_provider import RazorpaySandboxProvider
from agentpay.domain.errors import InvalidPaymentError
from agentpay.domain.money import Money
from agentpay.security.ssrf import ValidatedTarget


class _Response:
    status = 200

    def read(self) -> bytes:
        return (
            b'{"id":"order_pinned","status":"created","amount":5000,'
            b'"currency":"INR","notes":{"tenant_id":"tenant_01",'
            b'"intent_id":"intent_01","idempotency_key":"idem_1"}}'
        )


class _Connection:
    def __init__(self) -> None:
        self.timeout = 0.0
        self.sock: Any = None
        self.calls: list[tuple[Any, ...]] = []

    def connect(self) -> None:
        self.calls.append(("connect",))

    def request(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(("request", *args))

    def getresponse(self) -> _Response:
        return _Response()

    def close(self) -> None:
        self.calls.append(("close",))

    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


@pytest.mark.parametrize("status", [200, 302])
def test_live_request_uses_pinned_connection_and_rejects_redirects(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    target = ValidatedTarget(
        original_url="https://api.razorpay.com/v1/orders",
        scheme="https",
        host="api.razorpay.com",
        port=443,
        path="/v1/orders",
        query="",
        resolved_ips=("203.0.113.10",),
    )
    connection = _Connection()

    class _Socket:
        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def settimeout(self, value: float) -> None:
            self.timeouts.append(value)

    connection.sock = _Socket()
    response = _Response()
    response.status = status
    connection.getresponse = lambda: response  # type: ignore[method-assign]

    monkeypatch.setattr(module, "validate_outbound_url", lambda *a, **kw: target)

    def open_connection(validated: ValidatedTarget, timeout: float) -> _Connection:
        assert validated is target
        connection.timeout = timeout
        return connection

    monkeypatch.setattr(module, "open_pinned_connection", open_connection)

    def no_urlopen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("live transport must use the pinned connection")

    monkeypatch.setattr(urllib.request, "urlopen", no_urlopen)
    provider = RazorpaySandboxProvider(
        key_id="rzp_test_real12345",
        key_secret="sec_real_secret_123456",
        connect_timeout_seconds=1.25,
        read_timeout_seconds=2.5,
    )

    if status == 302:
        with pytest.raises(InvalidPaymentError, match="redirect"):
            provider.create_payment("tenant_01", "intent_01", Money(5000, "INR"), "idem_1")
    else:
        attempt = provider.create_payment("tenant_01", "intent_01", Money(5000, "INR"), "idem_1")
        assert attempt.provider_payment_id == "order_pinned"

    assert connection.timeout == 1.25
    assert connection.sock.timeouts == [2.5]
    assert connection.calls[0] == ("connect",)
    assert connection.calls[-1] == ("close",)
