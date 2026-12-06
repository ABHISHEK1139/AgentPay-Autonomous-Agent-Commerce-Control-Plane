"""F-52/F-53: explicit currency and truthful legacy ACP multi-item rejection."""

from __future__ import annotations

from typing import Any

import pytest
from test_cart_flow import setup_cart_orchestrator
from test_purchase_flow import setup_orchestrator

from agentpay.adapters.protocols import AcpAdapter, MalformedPayloadError
from agentpay.api.app import AgentPayApiApp, ApiTestClient


@pytest.fixture
def api_client() -> ApiTestClient:
    orchestrator, *_ = setup_orchestrator()
    return ApiTestClient(AgentPayApiApp(orchestrator=orchestrator)).as_buyer(principal_id="user_01")


@pytest.mark.parametrize("path", ["/api/v1/actions", "/agent/actions"])
@pytest.mark.parametrize("currency", [None, "", "   "])
def test_action_requires_explicit_currency(
    api_client: ApiTestClient, path: str, currency: Any
) -> None:
    payload: dict[str, Any] = {
        "action_id": "act_missing_currency",
        "principal_id": "user_01",
        "agent_id": "agent_01",
        "resource_id": "prod_01",
        "variant_id": "var_01",
        "amount_minor": 129900,
    }
    if currency is not None:
        payload["currency"] = currency
    status, body = api_client.post(path, json_body=payload, headers={"x-tenant-id": "tenant_01"})
    assert status == 422
    assert body["error"]["code"] == "MISSING_CURRENCY"


@pytest.mark.parametrize("path", ["/agent/checkout", "/api/v1/agent/checkout"])
@pytest.mark.parametrize("currency", [None, "", "   "])
def test_cart_checkout_requires_explicit_currency(path: str, currency: Any) -> None:
    orchestrator, *_ = setup_cart_orchestrator()
    cart = orchestrator.create_cart(
        tenant_id="tenant_01", agent_id="agent_01", principal_id="user_01"
    )
    orchestrator.add_cart_item("tenant_01", cart.cart_id, "var_01", quantity=1)
    client = ApiTestClient(AgentPayApiApp(orchestrator=orchestrator)).as_buyer(
        principal_id="user_01"
    )
    payload: dict[str, Any] = {"cart_id": cart.cart_id, "amount_minor": 129900}
    if currency is not None:
        payload["currency"] = currency
    status, body = client.post(path, json_body=payload, headers={"x-tenant-id": "tenant_01"})
    assert status == 422
    assert body["error"]["code"] == "MISSING_CURRENCY"


def test_acp_empty_cart_rendering_does_not_invent_currency() -> None:
    from datetime import UTC, datetime

    from agentpay.adapters.protocols.acp_checkout_sessions import to_acp_session_payload
    from agentpay.domain.cart import Cart
    from agentpay.domain.protocols.acp import AcpCheckoutSession

    now = datetime.now(UTC)
    session = AcpCheckoutSession(
        tenant_id="tenant_01",
        session_id="cs_empty",
        cart_id="cart_empty",
        status="OPEN",
        api_version="2026-04-17",
        created_at=now,
        updated_at=now,
        expires_at=now,
    )
    payload = to_acp_session_payload(
        session,
        Cart(
            cart_id="cart_empty", tenant_id="tenant_01", agent_id="agent_01", principal_id="user_01"
        ),
    )
    assert payload["cart"]["currency"] is None


def test_legacy_acp_multi_item_checkout_fails_before_execution() -> None:
    adapter = AcpAdapter()
    request = adapter.parse_payload(
        {
            "acp_version": "2026-04-17",
            "request_id": "act_multi_item",
            "buyer": {"tenant_id": "tenant_01", "principal_id": "user_01", "agent_id": "agent_01"},
            "items": [
                {"product_id": "prod_01", "unit_price_minor": 100, "currency": "INR"},
                {"product_id": "prod_02", "unit_price_minor": 200, "currency": "INR"},
            ],
        }
    )
    with pytest.raises(MalformedPayloadError, match="multi-item") as raised:
        adapter.to_action_request(request)
    assert raised.value.code == "ACP_LEGACY_MULTI_ITEM_UNSUPPORTED"
    assert "checkout_sessions" in str(raised.value)


def test_legacy_acp_multi_item_http_returns_422_without_side_effects() -> None:
    """F-53: the route rejects before reservation, payment, or order creation."""
    orchestrator, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orchestrator)
    client = ApiTestClient(app).as_agent("agent_01")
    inventory_repo = orchestrator._inventory_repo
    assert inventory_repo is not None
    inventory_before = inventory_repo.get("tenant_01", "var_01")
    assert inventory_before is not None
    reserved_before = inventory_before.reserved
    status, body = client.post(
        "/api/v1/protocols/acp/checkout",
        json_body={
            "acp_version": "2026-04-17",
            "request_id": "act_multi_item_http",
            "buyer": {"tenant_id": "tenant_01", "principal_id": "user_01", "agent_id": "agent_01"},
            "items": [
                {
                    "product_id": "prod_01",
                    "variant_id": "var_01",
                    "unit_price_minor": 129900,
                    "quantity": 1,
                    "currency": "INR",
                },
                {
                    "product_id": "prod_01",
                    "variant_id": "var_01",
                    "unit_price_minor": 129900,
                    "quantity": 1,
                    "currency": "INR",
                },
            ],
        },
        headers={"x-tenant-id": "tenant_01"},
    )
    assert status == 422
    assert body["error"]["code"] == "ACP_LEGACY_MULTI_ITEM_UNSUPPORTED"
    inventory_after = inventory_repo.get("tenant_01", "var_01")
    assert inventory_after is not None
    assert inventory_after.reserved == reserved_before
    assert orchestrator._get_spent_today_minor("tenant_01", "agent_01") == 0
