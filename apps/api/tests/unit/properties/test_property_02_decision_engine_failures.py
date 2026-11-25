"""Property 2: Decision-engine failures fail closed within the timeout (Requirements 17.2, 27.4).

Feature: JEVDecisionEngine fails closed on all network, timeout, SSRF, and schema anomalies.

Invariant: High impact + uncertainty = fail closed (§2.4). An advisory engine failure must NEVER
raise an unhandled exception or return an ALLOW recommendation.
"""

from __future__ import annotations

import json

from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.adapters.decision.jev_decision_engine import JEVDecisionEngine
from agentpay.domain.decision import (
    DecisionContext,
    DecisionRecommendation,
)
from agentpay.domain.money import Money


def sample_context() -> DecisionContext:
    return DecisionContext(
        action_id="act_test_01",
        tenant_id="tenant_01",
        agent_id="agent_01",
        amount=Money(minor_units=150000, currency="INR"),
        category="electronics",
    )


def test_jev_fails_closed_on_ssrf_disallowed_urls() -> None:
    """SSRF-blocked URLs (e.g. private IPs without private network enabled) fail closed to fallback REVIEW."""
    disallowed_urls = [
        "http://127.0.0.1:8080/v1/decision",
        "http://169.254.169.254/latest/meta-data",
        "ftp://example.com/decision",
        "http://10.0.0.1/eval",
        "http://localhost:8000/eval",
    ]
    for url in disallowed_urls:
        engine = JEVDecisionEngine(endpoint_url=url, timeout_seconds=1.0)
        decision = engine.evaluate(sample_context())
        assert decision.fallback is True
        assert decision.recommendation in (
            DecisionRecommendation.REVIEW,
            DecisionRecommendation.DENY,
        )
        assert decision.confidence == 0.0
        assert any(f.code == "JEV_SSRF_BLOCKED" for f in decision.factors)


def test_jev_fails_closed_on_timeout() -> None:
    """Timeout during outbound request returns fallback JEV_TIMEOUT decision."""

    def timeout_transport(_req):  # type: ignore[no-untyped-def]
        raise TimeoutError("timed out")

    engine = JEVDecisionEngine(
        endpoint_url="https://api.jev.example.com/eval",
        timeout_seconds=0.5,
        transport=timeout_transport,
    )
    decision = engine.evaluate(sample_context())
    assert decision.fallback is True
    assert decision.recommendation is DecisionRecommendation.REVIEW
    assert decision.confidence == 0.0
    assert any(f.code == "JEV_TIMEOUT" for f in decision.factors)


def test_jev_fails_closed_on_network_failure() -> None:
    """Connection errors return fallback JEV_NETWORK_FAILURE decision."""

    def network_error_transport(_req):  # type: ignore[no-untyped-def]
        raise ConnectionResetError("Connection reset by peer")

    engine = JEVDecisionEngine(
        endpoint_url="https://api.jev.example.com/eval",
        transport=network_error_transport,
    )
    decision = engine.evaluate(sample_context())
    assert decision.fallback is True
    assert decision.recommendation is DecisionRecommendation.REVIEW
    assert decision.confidence == 0.0
    assert any(f.code == "JEV_NETWORK_FAILURE" for f in decision.factors)


@given(status_code=st.integers(min_value=300, max_value=599))
@settings(max_examples=50)
def test_jev_fails_closed_on_http_errors(status_code: int) -> None:
    """HTTP 3xx, 4xx, 5xx responses return fallback JEV_HTTP_ERROR decision."""

    def error_transport(_req):  # type: ignore[no-untyped-def]
        return status_code, b'{"error": "bad request"}', {}

    engine = JEVDecisionEngine(
        endpoint_url="https://api.jev.example.com/eval",
        transport=error_transport,
    )
    decision = engine.evaluate(sample_context())
    assert decision.fallback is True
    assert decision.recommendation is DecisionRecommendation.REVIEW
    assert any(f.code == "JEV_HTTP_ERROR" for f in decision.factors)


def test_jev_fails_closed_on_oversized_response() -> None:
    """Responses exceeding 16 KiB return fallback JEV_MALFORMED_RESPONSE."""
    oversized_body = b"{" + b'"a": "b",' * 2000 + b'"end": 1}'
    assert len(oversized_body) > 16384

    def oversized_transport(_req):  # type: ignore[no-untyped-def]
        return 200, oversized_body, {}

    engine = JEVDecisionEngine(
        endpoint_url="https://api.jev.example.com/eval",
        transport=oversized_transport,
    )
    decision = engine.evaluate(sample_context())
    assert decision.fallback is True
    assert any(f.code == "JEV_MALFORMED_RESPONSE" for f in decision.factors)


@given(
    corrupt_body=st.one_of(
        st.binary(min_size=1, max_size=200).filter(lambda b: not b.startswith(b"{")),
        st.just(b"null"),
        st.just(b"[1, 2, 3]"),
        st.just(b'"string_response"'),
    )
)
@settings(max_examples=50)
def test_jev_fails_closed_on_malformed_json(corrupt_body: bytes) -> None:
    """Non-JSON or non-object payloads return fallback JEV_MALFORMED_RESPONSE."""

    def malformed_transport(_req):  # type: ignore[no-untyped-def]
        return 200, corrupt_body, {}

    engine = JEVDecisionEngine(
        endpoint_url="https://api.jev.example.com/eval",
        transport=malformed_transport,
    )
    decision = engine.evaluate(sample_context())
    assert decision.fallback is True
    assert any(f.code == "JEV_MALFORMED_RESPONSE" for f in decision.factors)


@given(
    bad_field=st.sampled_from(
        [
            {
                "recommendation": "INVALID_REC",
                "risk_level": "LOW",
                "factors": [],
                "engine_version": "v1",
            },
            {
                "recommendation": "ALLOW",
                "risk_level": "UNKNOWN_RISK",
                "factors": [],
                "engine_version": "v1",
            },
            {
                "recommendation": "ALLOW",
                "risk_level": "LOW",
                "factors": "not_a_list",
                "engine_version": "v1",
            },
            {
                "recommendation": "ALLOW",
                "risk_level": "LOW",
                "factors": [{"code": "lowercase_code", "description": "d", "weight": 1.0}],
                "engine_version": "v1",
            },
            {"recommendation": "ALLOW", "risk_level": "LOW", "factors": [], "engine_version": ""},
            {
                "recommendation": "ALLOW",
                "risk_level": "LOW",
                "factors": [],
                "engine_version": "v1",
                "confidence": True,
            },
            {
                "recommendation": "ALLOW",
                "risk_level": "LOW",
                "factors": [],
                "engine_version": "v1",
                "confidence": 1.5,
            },
            {
                "recommendation": "ALLOW",
                "risk_level": "LOW",
                "factors": [],
                "engine_version": "v1",
                "action_id": "mismatched_action_id",
            },
        ]
    )
)
@settings(max_examples=50)
def test_jev_fails_closed_on_schema_violations(bad_field: dict[str, object]) -> None:
    """Schema deviations in JEV response return fallback JEV_SCHEMA_INVALID."""

    def schema_invalid_transport(_req):  # type: ignore[no-untyped-def]
        return 200, json.dumps(bad_field).encode("utf-8"), {}

    engine = JEVDecisionEngine(
        endpoint_url="https://api.jev.example.com/eval",
        transport=schema_invalid_transport,
    )
    decision = engine.evaluate(sample_context())
    assert decision.fallback is True
    assert decision.recommendation is DecisionRecommendation.REVIEW
    assert any(f.code == "JEV_SCHEMA_INVALID" for f in decision.factors)
