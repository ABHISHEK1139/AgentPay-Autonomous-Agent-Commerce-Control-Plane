"""Exercise payment HTTP framing through real connections with in-memory sockets."""

from __future__ import annotations

import io
import json
import socket
import ssl
import urllib.request
from typing import Any

import pytest

from agentpay.adapters import razorpay_sandbox_provider as razorpay_module
from agentpay.adapters.payments import stripe_test_mode_provider as stripe_module
from agentpay.adapters.payments.stripe_test_mode_provider import StripeTestModeProvider
from agentpay.adapters.razorpay_sandbox_provider import RazorpaySandboxProvider
from agentpay.domain.errors import InvalidPaymentError
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentStatus
from agentpay.infrastructure.resilience.retry import RetryPolicy
from agentpay.security.ssrf import ValidatedTarget

type PaymentProvider = RazorpaySandboxProvider | StripeTestModeProvider


class _ResponseStream(io.BytesIO):
    def __init__(self, response: bytes) -> None:
        super().__init__(response)
        self.read_calls = 0

    def read(self, size: int | None = -1, /) -> bytes:
        self.read_calls += 1
        return super().read(size)


class _WireSocket:
    def __init__(self, status: int, body: bytes) -> None:
        self.response = _ResponseStream(
            f"HTTP/1.1 {status} Probe\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n".encode()
            + body
        )
        self.sent: list[bytes] = []
        self.connects: list[tuple[tuple[str, int], float]] = []
        self.server_names: list[str] = []
        self.timeouts: list[float] = []
        self.closed = False

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def setsockopt(self, *args: Any) -> None:
        pass

    def settimeout(self, timeout: float) -> None:
        self.timeouts.append(timeout)

    def makefile(self, mode: str) -> _ResponseStream:
        assert mode == "rb"
        return self.response

    def close(self) -> None:
        self.closed = True


def _wire_transport(
    monkeypatch: pytest.MonkeyPatch,
    provider: PaymentProvider,
    target: ValidatedTarget,
    status: int,
    body: bytes,
    *,
    connect_failures: int = 0,
) -> _WireSocket:
    """Keep real request serialization, IP pinning and TLS hostname selection."""
    wire = _WireSocket(status, body)
    module = razorpay_module if isinstance(provider, RazorpaySandboxProvider) else stripe_module

    def connect(address: tuple[str, int], timeout: float, *args: Any) -> _WireSocket:
        wire.connects.append((address, timeout))
        if len(wire.connects) <= connect_failures:
            raise ConnectionResetError("synthetic connection reset")
        return wire

    def wrap_socket(
        context: ssl.SSLContext, raw: _WireSocket, *, server_hostname: str
    ) -> _WireSocket:
        assert raw is wire
        wire.server_names.append(server_hostname)
        return raw

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("No unpinned lookup, urllib request or external connection allowed")

    monkeypatch.setattr(module, "validate_outbound_url", lambda *args, **kwargs: target)
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_socket)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    return wire


@pytest.fixture(params=["razorpay", "stripe"])
def provider(request: pytest.FixtureRequest) -> PaymentProvider:
    if request.param == "razorpay":
        return RazorpaySandboxProvider(
            key_id="rzp_test_real12345",
            key_secret="sec_real_secret_123456",
            connect_timeout_seconds=1.25,
            read_timeout_seconds=2.5,
        )
    return StripeTestModeProvider(
        api_key="sk_test_valid_key_1234567890abcdef",
        connect_timeout_seconds=1.25,
        read_timeout_seconds=2.5,
        retry_policy=RetryPolicy(
            max_retries=1,
            initial_delay_seconds=0,
            max_delay_seconds=0,
            jitter=False,
        ),
    )


@pytest.mark.parametrize(
    ("scheme", "host", "port", "expected_host"),
    [
        ("https", "validated.payments.example", 443, "validated.payments.example"),
        ("https", "validated.payments.example", 8443, "validated.payments.example:8443"),
        ("http", "validated.payments.example", 80, "validated.payments.example"),
        ("http", "validated.payments.example", 8080, "validated.payments.example:8080"),
        ("https", "2001:db8::1", 443, "[2001:db8::1]"),
        ("https", "2001:db8::1", 8443, "[2001:db8::1]:8443"),
        ("http", "2001:db8::1", 80, "[2001:db8::1]"),
        ("http", "2001:db8::1", 8080, "[2001:db8::1]:8080"),
    ],
)
def test_pinned_transport_sends_validated_host_on_the_wire(
    monkeypatch: pytest.MonkeyPatch,
    provider: PaymentProvider,
    scheme: str,
    host: str,
    port: int,
    expected_host: str,
) -> None:
    # HTTP/non-default ports are injected validated targets, not a change to SSRF policy.
    pinned_ip = "2001:db8::10" if ":" in host else "203.0.113.10"
    target = ValidatedTarget(
        original_url=f"{scheme}://{expected_host}/v1/probe?expand=items",
        scheme=scheme,
        host=host,
        port=port,
        path="/v1/probe",
        query="expand=items",
        resolved_ips=(pinned_ip,),
    )
    wire = _wire_transport(monkeypatch, provider, target, 200, b"{}")

    assert provider._request("GET", "/probe") == (200, {})

    header_lines = b"".join(wire.sent).split(b"\r\n\r\n", 1)[0].split(b"\r\n")
    assert header_lines[0] == b"GET /v1/probe?expand=items HTTP/1.1"
    assert [line for line in header_lines if line.lower().startswith(b"host:")] == [
        f"Host: {expected_host}".encode()
    ]
    assert wire.connects == [((pinned_ip, port), 1.25)]
    assert wire.server_names == ([host] if scheme == "https" else [])
    assert wire.timeouts == [2.5]
    assert wire.closed


def _razorpay_target() -> ValidatedTarget:
    return ValidatedTarget(
        original_url="https://api.razorpay.com/v1/orders",
        scheme="https",
        host="api.razorpay.com",
        port=443,
        path="/v1/orders",
        query="",
        resolved_ips=("203.0.113.10",),
    )


def _paid_order_body() -> bytes:
    return json.dumps(
        {
            "id": "order_http_status_probe",
            "status": "paid",
            "amount": 5000,
            "amount_paid": 5000,
            "amount_due": 0,
            "currency": "INR",
            "notes": {
                "tenant_id": "tenant_01",
                "intent_id": "intent_01",
                "idempotency_key": "idem_probe",
            },
        }
    ).encode()


@pytest.mark.parametrize(
    "status", [199, 300, 302, 307, 308, 400, 401, 403, 404, 429, 500, 502, 503]
)
def test_razorpay_non_success_http_status_cannot_prove_a_paid_order(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    provider = RazorpaySandboxProvider(
        key_id="rzp_test_real12345", key_secret="sec_real_secret_123456"
    )
    wire = _wire_transport(monkeypatch, provider, _razorpay_target(), status, _paid_order_body())

    with pytest.raises(InvalidPaymentError, match=f"HTTP {status}"):
        provider.create_payment("tenant_01", "intent_01", Money(5000, "INR"), "idem_probe")

    assert wire.response.read_calls == 0
    assert len(wire.connects) == 1
    assert wire.closed


@pytest.mark.parametrize("status", [400, 500])
def test_razorpay_rejects_http_error_before_reading_or_decoding_json(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    provider = RazorpaySandboxProvider(
        key_id="rzp_test_real12345", key_secret="sec_real_secret_123456"
    )
    wire = _wire_transport(monkeypatch, provider, _razorpay_target(), status, b"invalid JSON")

    with pytest.raises(InvalidPaymentError, match=f"HTTP {status}"):
        provider.create_payment("tenant_01", "intent_01", Money(5000, "INR"), "idem_probe")

    assert wire.response.read_calls == 0
    assert len(wire.connects) == 1
    assert wire.closed


@pytest.mark.parametrize("status", [200, 201])
def test_razorpay_successful_http_status_still_requires_and_accepts_payment_evidence(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    provider = RazorpaySandboxProvider(
        key_id="rzp_test_real12345", key_secret="sec_real_secret_123456"
    )
    wire = _wire_transport(monkeypatch, provider, _razorpay_target(), status, _paid_order_body())

    result = provider.create_payment("tenant_01", "intent_01", Money(5000, "INR"), "idem_probe")

    assert result.status is PaymentStatus.CAPTURED
    assert result.provider_payment_id == "order_http_status_probe"
    assert wire.response.read_calls == 1
    assert len(wire.connects) == 1
    assert wire.closed


def test_pinned_financial_mutation_does_not_retry_a_transient_network_failure(
    monkeypatch: pytest.MonkeyPatch, provider: PaymentProvider
) -> None:
    wire = _wire_transport(
        monkeypatch, provider, _razorpay_target(), 200, b"{}", connect_failures=1
    )
    expected_error = (
        InvalidPaymentError
        if isinstance(provider, StripeTestModeProvider)
        else ConnectionResetError
    )

    with pytest.raises(expected_error):
        provider.create_payment("tenant_01", "intent_01", Money(5000, "INR"), "idem_probe")

    assert len(wire.connects) == 1
    assert wire.sent == []


def test_stripe_pinned_idempotent_read_retries_only_the_transient_network_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = StripeTestModeProvider(
        api_key="sk_test_valid_key_1234567890abcdef",
        retry_policy=RetryPolicy(
            max_retries=1, initial_delay_seconds=0, max_delay_seconds=0, jitter=False
        ),
    )
    wire = _wire_transport(
        monkeypatch, provider, _razorpay_target(), 200, b"{}", connect_failures=1
    )

    assert provider._request("GET", "/probe", is_idempotent=True) == (200, {})

    assert len(wire.connects) == 2
    assert wire.response.read_calls == 1
    assert wire.closed
