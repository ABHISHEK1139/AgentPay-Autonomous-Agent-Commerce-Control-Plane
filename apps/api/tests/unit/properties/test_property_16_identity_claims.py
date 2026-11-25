"""Property 16: Identity comes from token claims.

# Feature: production-readiness-gap-closure, Property 16: Identity comes from token claims
Validates: Requirements 12.7
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from hypothesis import given, settings
from hypothesis import strategies as st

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
    jwk_dict["kid"] = "key-prop16"
    jwk_dict["alg"] = "ES256"
    return priv, jwk_dict


@given(
    field_to_mismatch=st.sampled_from(["tenant_id", "agent_id", "principal_id", "none"]),
    differing_value=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=4, max_size=10
    ),
)
@settings(max_examples=100, deadline=None)
def test_property_16_identity_comes_from_token_claims(
    field_to_mismatch: str,
    differing_value: str,
) -> None:
    # Feature: production-readiness-gap-closure, Property 16: Identity comes from token claims
    now_dt = datetime.now(UTC)
    now_ts = int(now_dt.timestamp())
    priv, jwk_dict = _generate_ec_keypair()
    issuer = "https://auth.example.com"
    audience = "https://api.agentpay.com"

    token_tenant = "tenant_token_real"
    token_agent = "agent_token_real"
    token_principal = "principal_token_real"

    agent_repo = InMemoryAgentRepository()
    agent_repo.save(
        token_tenant,
        Agent(
            agent_id=token_agent,
            tenant_id=token_tenant,
            principal_id=token_principal,
            issuer=issuer,
            capabilities=("commerce",),
            scopes=("agent:read", "agent:act", "commerce:buy", "action:request"),
            created_at=now_dt,
            expires_at=now_dt.replace(year=now_dt.year + 1),
            status=AgentStatus.ACTIVE,
        ),
    )

    from unittest.mock import MagicMock

    orch = MagicMock()
    orch._agent_repo = agent_repo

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
    now_dt = datetime.now(UTC)
    now_ts = int(now_dt.timestamp())
    jwks_cache.load_keys(issuer, [jwk_dict], now=now_dt)

    validator = JwtTokenValidator(
        jwks_cache=jwks_cache,
        default_audience=audience,
        environment="development",
    )

    app = AgentPayApiApp(
        orchestrator=orch,
        idempotency_store=InMemoryIdempotencyStore(),
        credential_repo=InMemoryCredentialRepository(),
        token_validator=validator,
    )

    claims = {
        "iss": issuer,
        "aud": audience,
        "sub": token_principal,
        "tenant_id": token_tenant,
        "agent_id": token_agent,
        "iat": now_ts - 5,
        "nbf": now_ts - 5,
        "exp": now_ts + 600,
    }
    headers_jwt = {"kid": "key-prop16", "alg": "ES256"}
    token = jwt.encode(claims, priv, algorithm="ES256", headers=headers_jwt)

    request_headers = {
        "authorization": f"Bearer {token}",
        "x-tenant-id": token_tenant,
        "content-type": "application/json",
    }

    body: dict[str, str] = {
        "action": "purchase",
        "intent_purpose": "test",
    }

    if field_to_mismatch == "tenant_id":
        body["tenant_id"] = f"other_{differing_value}"
    elif field_to_mismatch == "agent_id":
        body["agent_id"] = f"other_{differing_value}"
    elif field_to_mismatch == "principal_id":
        body["principal_id"] = f"other_{differing_value}"
    elif field_to_mismatch == "none":
        # Body supplies exact matching identities or omits them
        body["tenant_id"] = token_tenant
        body["agent_id"] = token_agent
        body["principal_id"] = token_principal

    status, resp_body = app.handle_request(
        "POST",
        "/api/v1/actions",
        headers=request_headers,
        body=body,
    )

    if field_to_mismatch != "none":
        # A body-supplied mismatching identity MUST be rejected with 403 IDENTITY_MISMATCH
        assert status == 403
        assert resp_body.get("error", {}).get("code") == "IDENTITY_MISMATCH"
    else:
        # When identity matches, it must never be rejected for IDENTITY_MISMATCH
        if status == 403:
            assert resp_body.get("error", {}).get("code") != "IDENTITY_MISMATCH"
