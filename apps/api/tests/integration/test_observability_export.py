"""Integration tests for observability export, redaction, and traceparent propagation (Req 16.1, 16.4, 16.5)."""

from __future__ import annotations

import json
import urllib.request

from agentpay.adapters.model_gateway.openai_compatible_provider import (
    OpenAiCompatibleModelProvider,
)
from agentpay.adapters.razorpay_sandbox_provider import RazorpaySandboxProvider
from agentpay.domain.decision import DecisionContext
from agentpay.domain.money import Money
from agentpay.infrastructure.observability.json_log_formatter import bound_log_context
from agentpay.infrastructure.observability.otlp_export import (
    HAS_OTEL,
    configure,
)
from agentpay.infrastructure.observability.trace_context import parse_traceparent
from agentpay.infrastructure.observability.tracer import Span, SpanSink, Tracer


def test_outbound_fake_transport_receives_traceparent_on_razorpay() -> None:
    """Outbound calls from RazorpaySandboxProvider carry W3C traceparent matching active trace context (Req 16.4)."""
    captured_reqs: list[urllib.request.Request] = []

    def mock_transport(req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        captured_reqs.append(req)
        resp_data = {
            "id": "order_test_123",
            "entity": "order",
            "amount": 10000,
            "currency": "INR",
            "status": "created",
            "notes": {
                "tenant_id": "tenant_01",
                "intent_id": "intent_01",
                "idempotency_key": "idemp_01",
            },
        }
        return 200, json.dumps(resp_data).encode("utf-8"), {}

    provider = RazorpaySandboxProvider(
        key_id="rzp_test_1234567890",
        key_secret="secret1234567890",
        transport=mock_transport,
    )

    active_trace_id = "0123456789abcdef0123456789abcdef"
    with bound_log_context(trace_id=active_trace_id):
        provider.create_payment(
            tenant_id="tenant_01",
            intent_id="intent_01",
            amount=Money(minor_units=10000, currency="INR"),
            idempotency_key="idemp_01",
        )

    assert len(captured_reqs) == 1
    req = captured_reqs[0]
    traceparent_val = req.headers.get("Traceparent") or req.headers.get("traceparent")
    assert traceparent_val is not None
    parsed = parse_traceparent(traceparent_val)
    assert parsed is not None
    assert parsed.trace_id == active_trace_id
    assert parsed.version == "00"
    assert parsed.trace_flags == "01"


def test_outbound_fake_transport_receives_traceparent_on_model_provider() -> None:
    """Outbound calls from OpenAiCompatibleModelProvider carry W3C traceparent (Req 16.4)."""
    captured_reqs: list[urllib.request.Request] = []

    def mock_transport(req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        captured_reqs.append(req)
        resp_data = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "recommendation": "ALLOW",
                                "risk_level": "LOW",
                                "confidence": 0.95,
                                "factors": [],
                            }
                        )
                    }
                }
            ]
        }
        return 200, json.dumps(resp_data).encode("utf-8"), {}

    model_provider = OpenAiCompatibleModelProvider(
        api_key="sk-test-model-key",
        base_url="https://api.model.example.com/v1",
        transport=mock_transport,
    )

    active_trace_id = "fedcba9876543210fedcba9876543210"
    with bound_log_context(trace_id=active_trace_id):
        context = DecisionContext(
            action_id="act_model_trace_01",
            tenant_id="tenant_01",
            agent_id="agent_01",
            amount=Money(minor_units=5000, currency="INR"),
        )
        model_provider.evaluate(context)

    assert len(captured_reqs) == 1
    req = captured_reqs[0]
    traceparent_val = req.headers.get("Traceparent") or req.headers.get("traceparent")
    assert traceparent_val is not None
    parsed = parse_traceparent(traceparent_val)
    assert parsed is not None
    assert parsed.trace_id == active_trace_id


def test_tracer_span_sink_receives_finished_spans() -> None:
    """Tracer notifies registered SpanSink on span finish with clean duration and W3C IDs."""
    received_spans: list[Span] = []

    class MockSpanSink(SpanSink):
        def on_span_finished(self, span: Span) -> None:
            received_spans.append(span)

        def shutdown(self, timeout_seconds: float = 5.0) -> None:
            pass

    tracer = Tracer("test_tracer")
    tracer.set_span_sink(MockSpanSink())

    with tracer.start_span("test_operation", attributes={"user.id": "usr_01"}) as span:
        span.set_attribute("http.status", 200)

    assert len(received_spans) == 1
    exported = received_spans[0]
    assert exported.name == "test_operation"
    assert exported.attributes["user.id"] == "usr_01"
    assert exported.attributes["http.status"] == 200
    assert exported.duration_ms >= 0.0


def test_unreachable_otlp_endpoint_drops_telemetry_gracefully() -> None:
    """Unreachable OTLP endpoint with bounded queue drops telemetry without raising (Req 16.5)."""
    if not HAS_OTEL:
        # In environment without opentelemetry, configure() safely returns None in dev
        sink = configure(
            endpoint="http://127.0.0.1:65432/v1/traces",
            max_queue=16,
            environment="development",
        )
        assert sink is None
        return

    # If HAS_OTEL is available, verify it creates wrapper and doesn't raise on span export
    sink = configure(
        endpoint="http://127.0.0.1:65432/v1/traces",
        max_queue=16,
        environment="development",
    )
    assert sink is not None
    tracer = Tracer("test_otlp")
    tracer.set_span_sink(sink)

    # Export multiple spans to unreachable endpoint
    for i in range(25):
        with tracer.start_span(f"op_{i}", attributes={"key": f"val_{i}"}):
            pass

    # Shutdown processor cleanly
    sink.shutdown(timeout_seconds=0.5)
