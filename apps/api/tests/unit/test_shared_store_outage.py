"""Example test for shared store outage resilience (Req 13.5, F-09).

IF the Shared_State_Store is unreachable, THEN THE AgentPay_API SHALL reject financial
and mutating requests with HTTP 503 and error code DEPENDENCY_UNAVAILABLE, and SHALL
continue to serve read-only catalog requests.

Validates: Requirements 13.5
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

from sqlalchemy.exc import OperationalError

from agentpay.adapters.in_memory.identity_repository import InMemoryCredentialRepository
from agentpay.adapters.in_memory.payment_repository import InMemoryIdempotencyStore
from agentpay.api.app import AgentPayApiApp
from agentpay.domain.identity import Credential, CredentialStatus, CredentialType
from agentpay.infrastructure.database.repositories.rate_limit_repository import (
    SqlAlchemyRateLimiter,
)


def test_shared_store_outage_fails_closed_on_mutating_and_serves_read_only() -> None:
    # 1. Mock session_factory that raises OperationalError to simulate database outage
    failing_session_factory = MagicMock()
    failing_session_factory.side_effect = OperationalError(
        "connection refused", {}, Exception("DB down")
    )

    rate_limiter = SqlAlchemyRateLimiter(session_factory=failing_session_factory)

    credential_repo = InMemoryCredentialRepository()
    raw_secret = "secret_outage_test_key"
    secret_hash = Credential.hash_secret(raw_secret)
    credential_repo.save(
        "tenant_01",
        Credential(
            credential_id="cred_outage_test",
            tenant_id="tenant_01",
            principal_id="user_01",
            credential_type=CredentialType.API_KEY,
            secret_hash=secret_hash,
            scopes=(
                "agent:read",
                "agent:act",
                "commerce:buy",
                "commerce:write",
                "commerce:read",
                "catalog:read",
                "tool:read",
            ),
            status=CredentialStatus.ACTIVE,
            expires_at=datetime.now(UTC) + timedelta(days=30),
        ),
    )

    orch = MagicMock()
    orch._product_repo = MagicMock()
    orch._product_repo.search.return_value = []

    app = AgentPayApiApp(
        orchestrator=orch,
        credential_repo=credential_repo,
        rate_limiter=rate_limiter,
        idempotency_store=InMemoryIdempotencyStore(),
    )

    req_headers = {
        "authorization": f"Bearer {raw_secret}",
        "x-tenant-id": "tenant_01",
        "content-type": "application/json",
    }

    # 2. Mutating request (POST /agent/checkout) must return HTTP 503 DEPENDENCY_UNAVAILABLE
    status_mutating, body_mutating = app.handle_request(
        "POST",
        "/agent/checkout",
        headers=req_headers,
        body={"cart_id": "cart_123", "amount_minor": 1000},
    )
    assert status_mutating == 503
    assert body_mutating.get("error", {}).get("code") == "DEPENDENCY_UNAVAILABLE"
    assert "unavailable" in body_mutating.get("error", {}).get("message", "").lower()

    # 3. Read-only catalog request (GET /agent/catalog) must fall back to in-memory and succeed (200)
    status_read, body_read = app.handle_request(
        "GET",
        "/agent/catalog",
        headers=req_headers,
    )
    assert status_read == 200
    assert "products" in body_read
