"""Protocol purchase aliases preserve the execution retry contract (ADR-0033)."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import pytest
from test_purchase_flow import setup_orchestrator

from agentpay.api.app import AgentPayApiApp, ApiTestClient
from agentpay.api.openapi.builder import build_openapi_spec
from agentpay.domain.action_request import ActionRequest
from agentpay.domain.errors import (
    DependencyUnavailableError,
    DomainError,
    IdempotencyConflictError,
    IdempotencyInProgressError,
)

PROTOCOL_ENDPOINTS = (
    ("ap2", "mandates"),
    ("ap2", "payments"),
    ("uap", "rpc"),
    ("uap", "messages"),
    ("x402", "pay"),
    ("x402", "challenge"),
)


def _protocol_payload(protocol: str) -> dict[str, Any]:
    if protocol == "ap2":
        return {
            "ap2_version": "1.0",
            "payment_request_id": "execution-error-payment",
            "mandate_id": "execution-error-mandate",
            "payer": {
                "principal_id": "user_01",
                "agent_id": "agent_01",
                "tenant_id": "tenant_01",
            },
            "payee": {"merchant_id": "merch_01", "order_ref": "var_01"},
            "amount": {"minor_units": 129900, "currency": "INR"},
        }
    if protocol == "uap":
        return {
            "uap_version": "1.0",
            "message_id": "execution-error-message",
            "header": {
                "sender": "urn:agentpay:agent:agent_01",
                "recipient": "urn:agentpay:service:control_plane",
                "tenant": "tenant_01",
                "principal": "user_01",
            },
            "payload": {
                "capability": "commerce.purchase",
                "parameters": {
                    "product_id": "prod_01",
                    "variant_id": "var_01",
                    "price_minor": 129900,
                    "currency": "INR",
                },
            },
        }
    return {
        "x402_version": "1.0",
        "challenge_id": "execution-error-challenge",
        "resource_uri": "https://merchant.example.test/resource",
        "payee_id": "merch_01",
        "amount_minor": 129900,
        "currency": "INR",
        "agent_id": "agent_01",
        "principal_id": "user_01",
        "tenant_id": "tenant_01",
        "purpose": "Read a purchased resource",
    }


@pytest.mark.parametrize(("protocol", "endpoint"), PROTOCOL_ENDPOINTS)
@pytest.mark.parametrize(
    ("error_type", "expected_status"),
    (
        (IdempotencyInProgressError, 409),
        (DependencyUnavailableError, 503),
        (IdempotencyConflictError, 409),
    ),
)
def test_protocol_execution_errors_preserve_status_code_and_retry_header(
    protocol: str,
    endpoint: str,
    error_type: type[DomainError],
    expected_status: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orchestrator = setup_orchestrator()[0]
    app = AgentPayApiApp(orchestrator=orchestrator)
    client = ApiTestClient(app).as_agent("agent_01")
    error = error_type("Execution store rejected the request")
    execute = Mock(side_effect=error)
    monkeypatch.setattr(orchestrator, "execute_purchase", execute)

    response = client.post(
        f"/api/v1/protocols/{protocol}/{endpoint}",
        json_body=_protocol_payload(protocol),
        headers={"x-tenant-id": "tenant_01"},
    )

    execute.assert_called_once()
    action = execute.call_args.kwargs["action"]
    assert isinstance(action, ActionRequest)
    assert action.tenant_id == execute.call_args.kwargs["tenant_id"] == "tenant_01"
    assert action.agent_id == "agent_01"
    assert action.principal_id == "user_01"
    assert action.amount is not None and action.amount.minor_units == 129900
    assert action.amount.currency == "INR"
    assert response.status_code == expected_status, response.body
    assert response.body["error"]["code"] == error.code
    if error_type is IdempotencyInProgressError:
        assert response.headers["retry-after"] == "2"
    else:
        assert "retry-after" not in response.headers


@pytest.mark.parametrize(("protocol", "endpoint"), PROTOCOL_ENDPOINTS)
def test_protocol_openapi_declares_execution_error_responses(protocol: str, endpoint: str) -> None:
    operation = build_openapi_spec()["paths"][f"/api/v1/protocols/{protocol}/{endpoint}"]["post"]
    assert "409" in operation["responses"]
    assert "503" in operation["responses"]
    conflict = operation["responses"]["409"]
    assert "IDEMPOTENCY_IN_PROGRESS" in conflict["description"]
    assert conflict["headers"]["Retry-After"]["schema"]["minimum"] == 1
