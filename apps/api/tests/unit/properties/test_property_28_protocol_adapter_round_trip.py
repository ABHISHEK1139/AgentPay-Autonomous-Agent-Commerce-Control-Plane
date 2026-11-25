"""Property 28: Protocol adapter round trip (§18.12).

For any valid inbound payload of any Protocol_Adapter, parsing it into an
ActionRequest, serializing that ActionRequest back to the protocol format,
and parsing again SHALL produce an ActionRequest equal to the first.

Validates: Requirements 18.12
"""

from __future__ import annotations

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.adapters.protocols import (
    AcpAdapter,
    Ap2Adapter,
    UapAdapter,
    X402Adapter,
)
from properties.strategies import currency_codes


@st.composite
def roundtrip_acp_payload(draw: st.DrawFn) -> dict[str, Any]:
    curr = draw(currency_codes())
    return {
        "acp_version": "2026-04-17",
        "request_id": f"req_{draw(st.uuids())}",
        "buyer": {
            "tenant_id": "tenant_01",
            "principal_id": "user_01",
            "agent_id": "agent_01",
        },
        "cart": {
            "items": [
                {
                    "product_id": "prod_1",
                    "variant_id": "prod_1",
                    "sku": "prod_1",
                    "name": "Roundtrip item",
                    "quantity": 1,
                    "unit_price_minor": draw(st.integers(min_value=100, max_value=100000)),
                    "currency": curr.lower(),
                }
            ]
        },
        "intent": {"purpose": "ACP roundtrip purchase"},
        "execution": {"mode": "autonomous"},
    }


@st.composite
def roundtrip_ap2_payload(draw: st.DrawFn) -> dict[str, Any]:
    curr = draw(currency_codes())
    return {
        "ap2_version": "v0.2",
        "payment_request_id": f"ap2_{draw(st.uuids())}",
        "mandate_id": f"man_{draw(st.uuids())}",
        "payer": {"principal_id": "user_01", "agent_id": "agent_01", "tenant_id": "tenant_01"},
        "payee": {
            "payee_id": "merchant_default",
            "order_ref": "order_1",
            "resource_type": "product",
        },
        "amount": {
            "minor_units": draw(st.integers(min_value=100, max_value=100000)),
            "currency": curr,
        },
        "purpose": "AP2 roundtrip payment",
        "execution": {"mode": "AUTONOMOUS"},
    }


@st.composite
def roundtrip_x402_payload(draw: st.DrawFn) -> dict[str, Any]:
    curr = draw(currency_codes())
    return {
        "x402_version": "1.0",
        "challenge_id": f"x402_{draw(st.uuids())}",
        "resource_uri": "https://api.example.com/item",
        "payee_id": "merchant_payee",
        "amount_minor": draw(st.integers(min_value=100, max_value=100000)),
        "currency": curr,
        "agent_id": "agent_01",
        "principal_id": "user_01",
        "tenant_id": "tenant_01",
        "purpose": "x402 roundtrip payment",
    }


@st.composite
def roundtrip_uap_payload(draw: st.DrawFn) -> dict[str, Any]:
    curr = draw(currency_codes())
    return {
        "uap_version": "2.0",
        "message_id": f"uap_{draw(st.uuids())}",
        "header": {
            "sender": "agent:agent_01",
            "recipient": "urn:agentpay:service:control_plane",
            "tenant": "tenant_01",
            "principal": "user_01",
        },
        "payload": {
            "capability": "commerce.purchase",
            "parameters": {
                "product_id": "prod_1",
                "variant_id": "prod_1",
                "quantity": 1,
                "price_minor": draw(st.integers(min_value=100, max_value=100000)),
                "currency": curr,
                "purpose": "UAP roundtrip purchase",
            },
            "constraints": {
                "execution_mode": "AUTONOMOUS",
            },
        },
    }


@settings(max_examples=50)
@given(payload=roundtrip_acp_payload())
def test_property_28_acp_round_trip(payload: dict[str, Any]) -> None:
    adapter = AcpAdapter()
    req1 = adapter.parse_payload(payload)
    action1, _ = adapter.to_action_request(req1, tenant_id="tenant_01")

    serialized = adapter.to_protocol_payload(action1)
    req2 = adapter.parse_payload(serialized)
    action2, _ = adapter.to_action_request(req2, tenant_id="tenant_01")

    assert action1 == action2


@settings(max_examples=50)
@given(payload=roundtrip_ap2_payload())
def test_property_28_ap2_round_trip(payload: dict[str, Any]) -> None:
    adapter = Ap2Adapter()
    req1 = adapter.parse_payload(payload)
    action1, _ = adapter.to_action_request(req1, tenant_id="tenant_01")

    serialized = adapter.to_protocol_payload(action1)
    req2 = adapter.parse_payload(serialized)
    action2, _ = adapter.to_action_request(req2, tenant_id="tenant_01")

    assert action1 == action2


@settings(max_examples=50)
@given(payload=roundtrip_x402_payload())
def test_property_28_x402_round_trip(payload: dict[str, Any]) -> None:
    adapter = X402Adapter(signing_secret="test_secret_for_x402_signing_32_bytes_long!")
    req1 = adapter.parse_payload(payload)
    action1, _ = adapter.to_action_request(req1, tenant_id="tenant_01")

    serialized = adapter.to_protocol_payload(action1)
    req2 = adapter.parse_payload(serialized)
    action2, _ = adapter.to_action_request(req2, tenant_id="tenant_01")

    assert action1 == action2


@settings(max_examples=50)
@given(payload=roundtrip_uap_payload())
def test_property_28_uap_round_trip(payload: dict[str, Any]) -> None:
    adapter = UapAdapter()
    req1 = adapter.parse_payload(payload)
    action1, _ = adapter.to_action_request(req1, tenant_id="tenant_01")

    serialized = adapter.to_protocol_payload(action1)
    req2 = adapter.parse_payload(serialized)
    action2, _ = adapter.to_action_request(req2, tenant_id="tenant_01")

    assert action1 == action2
