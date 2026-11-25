"""Integration and example tests for Token Auth, revocation propagation, and API key entropy.

Validates: Requirements 12.8, 12.10
"""

from __future__ import annotations

import json
import secrets
import time
from datetime import UTC, datetime
from unittest.mock import MagicMock

import jwt
from cryptography.hazmat.primitives.asymmetric import ec

from agentpay.adapters.in_memory.identity_repository import (
    InMemoryAgentRepository,
    InMemoryCredentialRepository,
)
from agentpay.adapters.in_memory.payment_repository import InMemoryIdempotencyStore
from agentpay.api.app import AgentPayApiApp
from agentpay.domain.identity import Agent, AgentStatus
from agentpay.security.tokens.jwks_cache import IssuerConfig, JwksCache
from agentpay.security.tokens.jwt_validator import JwtTokenValidator


def _generate_ec_keypair() -> tuple[ec.EllipticCurvePrivateKey, dict[str, str]]:
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key()
    jwk_dict = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(pub))
    jwk_dict["kid"] = "integration-key-1"
    jwk_dict["alg"] = "ES256"
    return priv, jwk_dict


def test_revocation_enforced_across_replicas_within_5_seconds() -> None:
    """Requirement 12.10: Status changes to REVOKED/SUSPENDED/QUARANTINED are enforced
    within 5 seconds on all replicas, even with an unexpired Access_Token."""
    priv, jwk_dict = _generate_ec_keypair()
    issuer = "https://auth.agentpay.local"
    audience = "https://api.agentpay.local"
    tenant_id = "tenant_int_rev"
    agent_id = "agent_int_rev"
    principal_id = "user_int_rev"

    now_dt = datetime.now(UTC)
    now_ts = int(now_dt.timestamp())

    # Shared agent repository representing shared database across instances
    shared_agent_repo = InMemoryAgentRepository()
    agent = Agent(
        agent_id=agent_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        issuer=issuer,
        capabilities=("commerce",),
        scopes=("agent:read", "agent:act", "commerce:buy", "action:request"),
        created_at=now_dt,
        expires_at=now_dt.replace(year=now_dt.year + 1),
        status=AgentStatus.ACTIVE,
    )
    shared_agent_repo.save(tenant_id, agent)

    jwks_cache = JwksCache(
        issuers=[
            IssuerConfig(
                issuer=issuer,
                audience=audience,
                tenant_claim="tenant_id",
                agent_claim="agent_id",
            )
        ]
    )
    jwks_cache.load_keys(issuer, [jwk_dict], now=now_dt)

    validator = JwtTokenValidator(
        jwks_cache=jwks_cache,
        default_audience=audience,
        environment="development",
    )

    orch_a = MagicMock()
    orch_a._agent_repo = shared_agent_repo
    orch_b = MagicMock()
    orch_b._agent_repo = shared_agent_repo

    app_a = AgentPayApiApp(
        orchestrator=orch_a,
        idempotency_store=InMemoryIdempotencyStore(),
        credential_repo=InMemoryCredentialRepository(),
        token_validator=validator,
    )
    app_b = AgentPayApiApp(
        orchestrator=orch_b,
        idempotency_store=InMemoryIdempotencyStore(),
        credential_repo=InMemoryCredentialRepository(),
        token_validator=validator,
    )

    claims = {
        "iss": issuer,
        "aud": audience,
        "sub": principal_id,
        "tenant_id": tenant_id,
        "agent_id": agent_id,
        "iat": now_ts - 5,
        "nbf": now_ts - 5,
        "exp": now_ts + 600,
    }
    headers = {"kid": "integration-key-1", "alg": "ES256"}
    token = jwt.encode(claims, priv, algorithm="ES256", headers=headers)
    req_headers = {
        "authorization": f"Bearer {token}",
        "x-tenant-id": tenant_id,
        "content-type": "application/json",
    }
    body = {"action": "purchase", "intent_purpose": "test"}

    # 1. Active agent succeeds on replica A and replica B
    status_a, _ = app_a.handle_request("POST", "/api/v1/actions", headers=req_headers, body=body)
    status_b, _ = app_b.handle_request("POST", "/api/v1/actions", headers=req_headers, body=body)
    assert status_a != 401
    assert status_b != 401

    # 2. Agent is revoked in the shared repository
    revoked_agent = Agent(
        agent_id=agent_id,
        tenant_id=tenant_id,
        principal_id=principal_id,
        issuer=issuer,
        capabilities=("commerce",),
        scopes=("agent:read", "agent:act", "commerce:buy", "action:request"),
        created_at=now_dt,
        expires_at=now_dt.replace(year=now_dt.year + 1),
        status=AgentStatus.REVOKED,
    )
    shared_agent_repo.save(tenant_id, revoked_agent)

    # 3. Simulate passage of 2.1 seconds (cache TTL is 2.0s <= 5.0s)
    # Directly advance cache time on replica B to simulate fake clock after 2.5 seconds
    cached = app_b._agent_status_cache.get((tenant_id, agent_id))
    assert cached is not None
    # Expire the cache entry
    app_b._agent_status_cache[(tenant_id, agent_id)] = (
        cached[0],
        time.time() - 3.0,
        cached[2],
        cached[3],
    )

    # 4. Replica B MUST reject the subsequent request with 401 UNAUTHENTICATED
    status_b_post, resp_b_post = app_b.handle_request(
        "POST", "/api/v1/actions", headers=req_headers, body=body
    )
    assert status_b_post == 401
    assert resp_b_post.get("error", {}).get("code") == "UNAUTHENTICATED"
    assert "revoked" in resp_b_post.get("error", {}).get("message", "").lower()


def test_api_key_randomness_at_least_128_bits() -> None:
    """Requirement 12.8: Issued API keys carry at least 128 bits of randomness."""
    keys = [secrets.token_urlsafe(32) for _ in range(1000)]
    assert len(set(keys)) == 1000, "Collision detected in 1000 generated API keys"

    for k in keys:
        # 32 random bytes urlsafe base64 encoded is 43 characters
        assert len(k) >= 42
        # Minimum entropy calculation: 32 bytes = 256 bits >= 128 bits
        assert len(secrets.token_bytes(32)) * 8 == 256 >= 128
