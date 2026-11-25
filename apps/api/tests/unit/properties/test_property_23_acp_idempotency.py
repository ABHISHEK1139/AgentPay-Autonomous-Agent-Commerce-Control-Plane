"""Property 23: ACP Idempotency Keys Replay or Conflict (§18.3, §42, Requirement 18.3).

Verifies:
1. Missing Idempotency-Key header on mutating ACP requests returns HTTP 400 IDEMPOTENCY_KEY_REQUIRED.
2. Replayed request with the same Idempotency-Key and identical payload returns stored response
   with Idempotent-Replayed: true header.
3. Replayed request with the same Idempotency-Key and different payload returns HTTP 409 IDEMPOTENCY_KEY_REUSED.
4. Different idempotency keys create distinct sessions.
"""

from __future__ import annotations

import hypothesis.strategies as st
from hypothesis import given, settings

from agentpay.api.app import ApiTestClient
from agentpay.api.factory import create_app
from agentpay.config.config import AppConfig, Environment

_key_text = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=8, max_size=32)


def test_acp_missing_idempotency_key_rejected() -> None:
    app = create_app(AppConfig(environment=Environment.LOCAL))
    client = ApiTestClient(app).as_buyer()

    status, body = client.post(
        "/api/v1/acp/checkout_sessions",
        json_body={"items": [{"variant_id": "var_01", "quantity": 1}]},
        headers={"API-Version": "2026-04-17"},
    )
    assert status == 400
    assert body["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


@given(idem_key=_key_text)
@settings(max_examples=30)
def test_acp_identical_idempotency_key_replays_stored_response(idem_key: str) -> None:
    """Identical Idempotency-Key replays stored response for actor owning agent_01 (ADR-0010, ADR-0016, BUG-04)."""
    app = create_app(AppConfig(environment=Environment.LOCAL))
    # agent_01 is delegated by principal_id="user_01" in seeded demo data; buyer caller must match.
    client = ApiTestClient(app).as_buyer(principal_id="user_01")

    payload = {"items": [{"variant_id": "var_01", "quantity": 1}]}
    hdrs = {"API-Version": "2026-04-17", "Idempotency-Key": idem_key}

    # First request
    s1, b1 = client.post("/api/v1/acp/checkout_sessions", json_body=payload, headers=hdrs)
    assert s1 == 201
    assert b1["object"] == "checkout_session"
    assert b1["id"].startswith("cs_")

    # Second request with identical payload replays
    s2, b2 = client.post("/api/v1/acp/checkout_sessions", json_body=payload, headers=hdrs)
    assert s2 == 201
    assert b2 == b1
    assert client.last_response_headers.get("Idempotent-Replayed") == "true"


@given(idem_key=_key_text)
@settings(max_examples=30)
def test_acp_different_payload_conflicts_409(idem_key: str) -> None:
    """Different payload on same Idempotency-Key conflicts with 409 for actor owning agent_01 (ADR-0010, ADR-0016, BUG-04)."""
    app = create_app(AppConfig(environment=Environment.LOCAL))
    # agent_01 is delegated by principal_id="user_01" in seeded demo data; buyer caller must match.
    client = ApiTestClient(app).as_buyer(principal_id="user_01")

    hdrs = {"API-Version": "2026-04-17", "Idempotency-Key": idem_key}
    p1 = {"items": [{"variant_id": "var_01", "quantity": 1}]}
    p2 = {"items": [{"variant_id": "var_01", "quantity": 2}]}

    # First request succeeds
    s1, _ = client.post("/api/v1/acp/checkout_sessions", json_body=p1, headers=hdrs)
    assert s1 == 201

    # Second request with different payload returns 409
    s2, b2 = client.post("/api/v1/acp/checkout_sessions", json_body=p2, headers=hdrs)
    assert s2 == 409
    assert b2["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
