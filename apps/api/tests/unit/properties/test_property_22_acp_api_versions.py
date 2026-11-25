"""Property 22: ACP Rejects Unsupported API Versions (§18.2, Requirement 18.2).

Verifies:
1. Requests to ACP checkout session endpoints with missing or unsupported API-Version
   headers are rejected immediately with HTTP 400 UNSUPPORTED_PROTOCOL_VERSION.
2. Only the verified stable version '2026-04-17' is accepted.
"""

from __future__ import annotations

import hypothesis.strategies as st
from hypothesis import given, settings

from agentpay.adapters.protocols.acp_checkout_sessions import SUPPORTED_ACP_API_VERSIONS
from agentpay.api.app import ApiTestClient
from agentpay.api.factory import create_app
from agentpay.config.config import AppConfig, Environment

_acp_paths = [
    "/api/v1/acp/checkout_sessions",
    "/api/v1/protocols/acp/checkout_sessions",
]


@given(
    unsupported_version=st.text(min_size=1, max_size=32).filter(
        lambda v: v not in SUPPORTED_ACP_API_VERSIONS
    )
)
@settings(max_examples=40)
def test_acp_rejects_unsupported_api_version(unsupported_version: str) -> None:
    app = create_app(AppConfig(environment=Environment.LOCAL))
    client = ApiTestClient(app).as_buyer()

    for path in _acp_paths:
        status, body = client.post(
            path,
            json_body={"items": [{"variant_id": "var_01", "quantity": 1}]},
            headers={"API-Version": unsupported_version, "Idempotency-Key": "idem_123"},
        )
        assert status == 400
        assert body["error"]["code"] == "UNSUPPORTED_PROTOCOL_VERSION"
        assert (
            unsupported_version in body["error"]["message"]
            or "Unsupported" in body["error"]["message"]
        )


def test_acp_rejects_missing_api_version() -> None:
    app = create_app(AppConfig(environment=Environment.LOCAL))
    client = ApiTestClient(app).as_buyer()

    for path in _acp_paths:
        status, body = client.post(
            path,
            json_body={"items": [{"variant_id": "var_01", "quantity": 1}]},
            headers={"Idempotency-Key": "idem_no_version"},
        )
        assert status == 400
        assert body["error"]["code"] == "UNSUPPORTED_PROTOCOL_VERSION"


def test_acp_accepts_supported_api_version() -> None:
    """Valid API-Version succeeds when caller principal owns the bound agent (ADR-0010, ADR-0016, BUG-04)."""
    app = create_app(AppConfig(environment=Environment.LOCAL))
    # agent_01 is delegated by principal_id="user_01" in seeded demo data; buyer caller must match.
    client = ApiTestClient(app).as_buyer(principal_id="user_01")

    status, body = client.post(
        "/api/v1/acp/checkout_sessions",
        json_body={"items": [{"variant_id": "var_01", "quantity": 1}]},
        headers={"API-Version": "2026-04-17", "Idempotency-Key": "idem_valid_ver"},
    )
    assert status == 201
    assert body["object"] == "checkout_session"
    assert body["api_version"] == "2026-04-17"
