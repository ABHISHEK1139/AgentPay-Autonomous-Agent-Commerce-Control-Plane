"""Property 27: Protocol adapters require an explicit currency (§18.11).

For any inbound payload for any Protocol_Adapter with the currency field removed,
the adapter SHALL reject the payload with MissingCurrencyError (code MISSING_CURRENCY)
and produce no ActionRequest.

Validates: Requirements 18.11
"""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.adapters.protocols import (
    AcpAdapter,
    Ap2Adapter,
    MissingCurrencyError,
    UapAdapter,
    X402Adapter,
)
from properties.strategies import currency_codes


@st.composite
def valid_acp_payload(draw: st.DrawFn) -> dict[str, Any]:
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
                    "variant_id": "var_1",
                    "sku": "sku_1",
                    "name": "Item 1",
                    "quantity": draw(st.integers(min_value=1, max_value=10)),
                    "unit_price_minor": draw(st.integers(min_value=100, max_value=100000)),
                    "currency": curr.lower(),
                }
            ]
        },
        "intent": {"purpose": "Purchase item"},
    }


@st.composite
def valid_ap2_payload(draw: st.DrawFn) -> dict[str, Any]:
    curr = draw(currency_codes())
    return {
        "ap2_version": "v0.2",
        "payment_request_id": f"ap2_{draw(st.uuids())}",
        "mandate_id": f"man_{draw(st.uuids())}",
        "payer": {"principal_id": "user_01", "agent_id": "agent_01", "tenant_id": "tenant_01"},
        "payee": {"payee_id": "merchant_01", "order_ref": "order_1", "resource_type": "product"},
        "amount": {
            "minor_units": draw(st.integers(min_value=100, max_value=100000)),
            "currency": curr,
        },
        "purpose": "AP2 Mandate Payment",
    }


@st.composite
def valid_x402_payload(draw: st.DrawFn) -> dict[str, Any]:
    curr = draw(currency_codes())
    return {
        "x402_version": "1.0",
        "challenge_id": f"chal_{draw(st.uuids())}",
        "resource_uri": "https://api.example.com/resource",
        "payee_id": "merchant_payee",
        "amount_minor": draw(st.integers(min_value=100, max_value=100000)),
        "currency": curr,
        "agent_id": "agent_01",
        "principal_id": "user_01",
        "tenant_id": "tenant_01",
        "purpose": "x402 payment",
    }


@st.composite
def valid_uap_payload(draw: st.DrawFn) -> dict[str, Any]:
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
                "variant_id": "var_1",
                "quantity": draw(st.integers(min_value=1, max_value=10)),
                "price_minor": draw(st.integers(min_value=100, max_value=100000)),
                "currency": curr,
                "purpose": "UAP purchase",
            },
        },
    }


@settings(max_examples=50)
@given(payload=valid_acp_payload())
def test_property_27_acp_currency_required(payload: dict[str, Any]) -> None:
    adapter = AcpAdapter()
    # Remove currency
    del payload["cart"]["items"][0]["currency"]
    with pytest.raises(MissingCurrencyError) as exc_info:
        req = adapter.parse_payload(payload)
        adapter.to_action_request(req, tenant_id="tenant_01")
    assert exc_info.value.code == "MISSING_CURRENCY"


@settings(max_examples=50)
@given(payload=valid_ap2_payload())
def test_property_27_ap2_currency_required(payload: dict[str, Any]) -> None:
    adapter = Ap2Adapter()
    # Remove currency from amount block
    del payload["amount"]["currency"]
    with pytest.raises(MissingCurrencyError) as exc_info:
        req = adapter.parse_payload(payload)
        adapter.to_action_request(req, tenant_id="tenant_01")
    assert exc_info.value.code == "MISSING_CURRENCY"


@settings(max_examples=50)
@given(payload=valid_x402_payload())
def test_property_27_x402_currency_required(payload: dict[str, Any]) -> None:
    adapter = X402Adapter(signing_secret="test_secret_for_x402_signing_32_bytes_long!")
    # Remove currency
    del payload["currency"]
    with pytest.raises(MissingCurrencyError) as exc_info:
        req = adapter.parse_payload(payload)
        adapter.to_action_request(req, tenant_id="tenant_01")
    assert exc_info.value.code == "MISSING_CURRENCY"


@settings(max_examples=50)
@given(payload=valid_uap_payload())
def test_property_27_uap_currency_required(payload: dict[str, Any]) -> None:
    adapter = UapAdapter()
    # Remove currency from parameters
    del payload["payload"]["parameters"]["currency"]
    with pytest.raises(MissingCurrencyError) as exc_info:
        req = adapter.parse_payload(payload)
        adapter.to_action_request(req, tenant_id="tenant_01")
    assert exc_info.value.code == "MISSING_CURRENCY"
