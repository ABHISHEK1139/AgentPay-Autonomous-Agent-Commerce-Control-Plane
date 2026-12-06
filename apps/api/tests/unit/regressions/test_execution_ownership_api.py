"""Purchase execution contention has one stable HTTP retry contract (ADR-0033)."""

from __future__ import annotations

from typing import Any

import pytest
from test_cart_flow import setup_cart_orchestrator
from test_purchase_flow import setup_orchestrator

from agentpay.api.app import AgentPayApiApp, ApiTestClient
from agentpay.api.openapi.builder import build_openapi_spec
from agentpay.domain.errors import DependencyUnavailableError, IdempotencyInProgressError


@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("unavailable", [False, True])
def test_execution_errors_map_consistently_on_all_purchase_paths(
    approved: bool, cart: bool, unavailable: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = setup_cart_orchestrator()[0] if cart else setup_orchestrator()[0]
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_agent("agent_01")
    admin = ApiTestClient(app).as_admin()
    headers = {"x-tenant-id": "tenant_01", "Idempotency-Key": "execution-api"}
    quantity = 2 if approved else 1
    payload: dict[str, Any] = {
        "action_id": "execution-api-action",
        "agent_id": "agent_01",
        "principal_id": "user_01",
        "amount_minor": quantity * 129900,
        "currency": "INR",
    }
    path = "/api/v1/actions"
    method = "execute_purchase"
    if cart:
        status, created = client.post("/agent/carts", json_body={}, headers=headers)
        assert status == 201, created
        cart_id = created["cart_id"]
        status, added = client.post(
            f"/agent/carts/{cart_id}/items",
            json_body={"variant_id": "var_01", "quantity": quantity},
            headers=headers,
        )
        assert status == 200, added
        payload["cart_id"] = cart_id
        path = "/agent/checkout"
        method = "execute_cart_purchase"
    else:
        payload.update(resource_id="prod_01", variant_id="var_01", quantity=quantity)

    if approved:
        status, waiting = client.post(path, json_body=payload, headers=headers)
        assert status == 200 and waiting["status"] == "AWAITING_APPROVAL", waiting
        approval_id = waiting["approval_id"]
        status, granted = admin.post(
            f"/api/v1/approvals/{approval_id}/approve",
            json_body={"approver_id": "usr_test_admin"},
            headers=headers,
        )
        assert status == 200, granted
        path = f"/api/v1/approvals/{approval_id}/execute"
        method = "execute_approved_cart_purchase" if cart else "execute_approved_purchase"

    error = (
        DependencyUnavailableError("Execution store unavailable")
        if unavailable
        else IdempotencyInProgressError("An identical execution is already in progress")
    )

    def contend(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(orch, method, contend)
    response = client.post(path, json_body=payload, headers=headers)
    assert response.status_code == (503 if unavailable else 409), response.body
    assert response.body["error"]["code"] == (
        "DEPENDENCY_UNAVAILABLE" if unavailable else "IDEMPOTENCY_IN_PROGRESS"
    )
    if not unavailable:
        assert response.headers["retry-after"] == "2"


def test_purchase_openapi_explains_in_progress_and_retry_header() -> None:
    spec = build_openapi_spec()
    for path in (
        "/api/v1/actions",
        "/agent/checkout",
        "/api/v1/agent/checkout",
        "/api/v1/approvals/{approval_id}/execute",
    ):
        conflict = spec["paths"][path]["post"]["responses"]["409"]
        assert "IDEMPOTENCY_IN_PROGRESS" in conflict["description"]
        assert conflict["headers"]["Retry-After"]["schema"]["minimum"] == 1
