"""Part B route authorization and mass-assignment review regressions.

These tests exercise the current runtime boundary; no finding numbers are assigned here.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from agentpay.api.app import AgentPayApiApp, ApiTestClient
from agentpay.api.factory import create_app
from agentpay.api.routes import ROUTES
from agentpay.config.config import AppConfig, Environment

TENANT = "tenant_01"
ACP = "/api/v1/acp/checkout_sessions"


def _app() -> AgentPayApiApp:
    return create_app(AppConfig(environment=Environment.LOCAL))


def _acp_headers(key: str) -> dict[str, str]:
    return {"API-Version": "2026-04-17", "Idempotency-Key": key}


@pytest.mark.parametrize(
    ("method", "path"),
    [(r.method, r.path_template) for r in ROUTES.all_routes() if r.auth == "bearer"],
)
def test_each_bearer_route_rejects_missing_credentials(method: str, path: str) -> None:
    app = _app()
    app.require_observability_auth = True
    resolved_path = path
    for name in ("cart_id", "session_id", "product_id", "approval_id", "tool_name"):
        resolved_path = resolved_path.replace("{" + name + "}", "probe_missing")
    response = (
        ApiTestClient(app)
        .as_unauthenticated()
        .request(
            method,
            resolved_path,
            headers={"x-tenant-id": TENANT, **_acp_headers("anonymous-probe")},
            json_body={} if method == "POST" else None,
        )
    )
    assert response.status_code == 401, response.body


@pytest.mark.parametrize("suffix", ["", "/items", "/items/remove", "/checkout", "/v1-checkout"])
def test_cart_routes_deny_another_buyers_object(suffix: str) -> None:
    app = _app()
    owner = ApiTestClient(app).as_agent("agent_01")
    status, created = owner.post("/agent/carts", json_body={}, headers={"x-tenant-id": TENANT})
    assert status == 201, created
    cart_id = created["cart_id"]
    other = ApiTestClient(app).as_buyer(principal_id="user_other")
    headers = {"x-tenant-id": TENANT}
    if suffix == "":
        response = other.get(f"/agent/carts/{cart_id}", headers=headers)
    elif suffix in ("/checkout", "/v1-checkout"):
        response = other.post(
            "/agent/checkout" if suffix == "/checkout" else "/api/v1/agent/checkout",
            json_body={"cart_id": cart_id, "amount_minor": 129900, "currency": "INR"},
            headers=headers,
        )
    else:
        response = other.post(
            f"/agent/carts/{cart_id}{suffix}",
            json_body={"variant_id": "var_01", "quantity": 1},
            headers=headers,
        )
    assert response.status_code == 403, response.body


@pytest.mark.parametrize("prefix", [ACP, "/api/v1/protocols/acp/checkout_sessions"])
@pytest.mark.parametrize("operation", ["read", "update", "complete", "cancel", "expire"])
def test_acp_routes_deny_another_buyers_object(prefix: str, operation: str) -> None:
    app = _app()
    owner = ApiTestClient(app).as_agent("agent_01")
    status, created = owner.post(
        ACP,
        json_body={"items": [{"variant_id": "var_01", "quantity": 1}]},
        headers=_acp_headers("owner-create"),
    )
    assert status == 201, created
    other = ApiTestClient(app).as_buyer(principal_id="user_other")
    path = f"{prefix}/{created['id']}"
    headers = _acp_headers(f"other-{operation}")
    if operation == "read":
        response = other.get(path, headers=headers)
    else:
        if operation != "update":
            path += "/" + operation
        response = other.post(path, json_body={}, headers=headers)
    assert response.status_code == 403, response.body


def test_acp_create_idempotency_replay_is_bound_to_authenticated_agent() -> None:
    """Two agents using the same default-shaped request must not share a stored response."""
    app = _app()
    agent_repo = app.orchestrator._agent_repo
    permissions_repo = app.orchestrator._permissions_repo
    assert agent_repo is not None and permissions_repo is not None
    first_agent = agent_repo.get(TENANT, "agent_01")
    first_permissions = permissions_repo.get(TENANT, "agent_01")
    assert first_agent is not None and first_permissions is not None
    agent_repo.save(TENANT, replace(first_agent, agent_id="agent_02", principal_id="user_02"))
    permissions_repo.save(TENANT, replace(first_permissions, agent_id="agent_02"))

    payload = {"items": [{"variant_id": "var_01", "quantity": 1}]}
    headers = _acp_headers("same-key-distinct-callers")
    first_status, first_body = (
        ApiTestClient(app).as_agent("agent_01").post(ACP, json_body=payload, headers=headers)
    )
    assert first_status == 201, first_body
    second_status, second_body = (
        ApiTestClient(app).as_agent("agent_02").post(ACP, json_body=payload, headers=headers)
    )
    if second_status in (403, 409):
        return
    assert second_status == 201, second_body
    assert second_body["buyer"]["agent_id"] == "agent_02", second_body
    assert second_body["buyer"]["principal_id"] == "user_02", second_body
    assert second_body["id"] != first_body["id"], second_body


def test_cart_creation_does_not_mass_assign_server_fields() -> None:
    app = _app()
    payload: dict[str, Any] = {
        "cart_id": "chosen-cart-id",
        "tenant_id": "tenant_other",
        "merchant_id": "chosen-merchant",
        "status": "CHECKED_OUT",
        "checkout_claim_id": "chosen-claim",
        "items": [{"variant_id": "var_01", "quantity": 100}],
        "total_minor": 1,
        "currency": "USD",
        "role": "ADMIN",
        "scopes": ["*"],
    }
    status, body = (
        ApiTestClient(app)
        .as_agent("agent_01")
        .post("/agent/carts", json_body=payload, headers={"x-tenant-id": TENANT})
    )
    if status == 422:
        return
    assert status == 201, body
    assert body["cart_id"] != "chosen-cart-id"
    assert body["tenant_id"] == TENANT
    assert body["status"] == "ACTIVE"
    assert body["merchant_id"] is None
    assert body["items"] == []
    cart_repo = app.orchestrator._cart_repo
    assert cart_repo is not None
    cart = cart_repo.get(TENANT, body["cart_id"])
    assert cart is not None and cart.checkout_claim_id is None


def test_action_submission_cannot_mass_assign_approval_or_authority() -> None:
    app = _app()
    status, body = (
        ApiTestClient(app)
        .as_agent("agent_01")
        .post(
            "/api/v1/actions",
            json_body={
                "action_id": "mass-assignment-action",
                "agent_id": "agent_01",
                "principal_id": "user_01",
                "resource_id": "prod_01",
                "variant_id": "var_01",
                "quantity": 2,
                "amount_minor": 259800,
                "currency": "INR",
                "authorization_mode": "APPROVED",
                "decision": "ALLOW",
                "status": "COMPLETED",
                "role": "ADMIN",
                "scopes": ["*"],
                "requires_approval_above_minor": 999999999,
                "per_transaction_minor": 999999999,
            },
            headers={"x-tenant-id": TENANT},
        )
    )
    if status == 422:
        return
    assert status == 200, body
    assert body["status"] == "AWAITING_APPROVAL", body
    assert body["decision"] == "REVIEW", body
    assert body["payment_id"] is None and body["order_id"] is None
