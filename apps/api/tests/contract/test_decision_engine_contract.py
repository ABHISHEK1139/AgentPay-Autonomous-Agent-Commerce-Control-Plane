"""Contract tests for JEV Decision Engine adapter (ADR-0015, Requirement 17)."""

from __future__ import annotations

import json
import urllib.request

from agentpay.adapters.decision.jev_decision_engine import JEVDecisionEngine
from agentpay.adapters.model_gateway import ModelGateway
from agentpay.application.ports.approval_port import DecisionEngine
from agentpay.domain.decision import (
    DecisionContext,
    DecisionRecommendation,
    RiskLevel,
)
from agentpay.domain.money import Money


def test_jev_decision_engine_satisfies_port() -> None:
    """JEVDecisionEngine is an instance of DecisionEngine port."""
    engine = JEVDecisionEngine(endpoint_url="https://api.jev.example.com/eval")
    assert isinstance(engine, DecisionEngine)


def test_jev_contract_successful_evaluation() -> None:
    """JEV contract: valid request payload sent and valid response parsed cleanly."""
    captured_requests: list[urllib.request.Request] = []

    def fake_transport(req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        captured_requests.append(req)
        response_body = {
            "recommendation": "REVIEW",
            "risk_level": "MEDIUM",
            "factors": [
                {
                    "code": "UNUSUAL_AGENT_CATEGORY",
                    "description": "Agent has never purchased in this category",
                    "weight": 0.75,
                }
            ],
            "engine_version": "jev-2026.11.0",
            "confidence": 0.88,
            "action_id": "act_contract_01",
        }
        return 200, json.dumps(response_body).encode("utf-8"), {"Content-Type": "application/json"}

    engine = JEVDecisionEngine(
        endpoint_url="https://api.jev.example.com/v1/assess",
        api_key="secret-jev-api-key",
        transport=fake_transport,
    )

    context = DecisionContext(
        action_id="act_contract_01",
        tenant_id="tenant_01",
        agent_id="agent_01",
        amount=Money(minor_units=250000, currency="INR"),
        category="office_supplies",
        merchant_id="merch_01",
    )

    decision = engine.evaluate(context)

    # 1. Output decision verification
    assert decision.fallback is False
    assert decision.recommendation is DecisionRecommendation.REVIEW
    assert decision.risk_level is RiskLevel.MEDIUM
    assert decision.confidence == 0.88
    assert decision.model_provider == "jev"
    assert decision.model_version == "jev-2026.11.0"
    assert len(decision.factors) == 1
    assert decision.factors[0].code == "UNUSUAL_AGENT_CATEGORY"
    assert decision.factors[0].weight == 0.75

    # 2. Outbound request verification (ADR-0015 §4)
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.full_url == "https://api.jev.example.com/v1/assess"
    assert req.headers.get("Authorization") == "Bearer secret-jev-api-key"
    assert "Traceparent" in req.headers or "traceparent" in req.headers

    sent_body = json.loads(req.data.decode("utf-8"))  # type: ignore[union-attr]
    assert sent_body["schema_version"] == "agentpay.jev.request.v0"
    assert sent_body["action_id"] == "act_contract_01"
    assert sent_body["tenant_id"] == "tenant_01"
    assert sent_body["agent_id"] == "agent_01"
    assert sent_body["amount"] == {"minor_units": 250000, "currency": "INR"}
    assert sent_body["merchant_id"] == "merch_01"
    assert sent_body["category"] == "office_supplies"
    # Ensure no credentials or prompt text in request wire format
    assert "prompt" not in sent_body
    assert "messages" not in sent_body
    assert "system" not in sent_body


def test_jev_under_model_gateway_wrapping() -> None:
    """ModelGateway wrapping JEVDecisionEngine provides tenant-isolated circuit breaking and fallback."""
    call_count = 0

    def error_transport(_req: urllib.request.Request) -> tuple[int, bytes, dict[str, str]]:
        nonlocal call_count
        call_count += 1
        return 500, b"Internal Server Error", {}

    engine = JEVDecisionEngine(
        endpoint_url="https://api.jev.example.com/v1/assess",
        transport=error_transport,
    )
    gateway = ModelGateway(provider=engine)

    context = DecisionContext(
        action_id="act_contract_02",
        tenant_id="tenant_gw",
        agent_id="agent_01",
        amount=Money(minor_units=100000, currency="INR"),
    )

    decision = gateway.evaluate(context)
    assert decision.fallback is True
    assert decision.recommendation in (DecisionRecommendation.REVIEW, DecisionRecommendation.DENY)
    assert decision.confidence == 0.0
