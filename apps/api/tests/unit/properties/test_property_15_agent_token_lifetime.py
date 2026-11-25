"""Property 15: Production bounds agent token lifetime.

# Feature: production-readiness-gap-closure, Property 15: Production bounds agent token lifetime
Validates: Requirements 12.6
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.application.ports.token_port import TokenRejected
from agentpay.security.tokens.jwks_cache import IssuerConfig, JwksCache
from agentpay.security.tokens.jwt_validator import JwtTokenValidator


def _generate_ec_keypair() -> tuple[ec.EllipticCurvePrivateKey, dict[str, str]]:
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key()
    jwk_dict = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(pub))
    jwk_dict["kid"] = "key-lifetime-1"
    jwk_dict["alg"] = "ES256"
    return priv, jwk_dict


@given(
    remaining_lifetime=st.integers(min_value=1, max_value=7200),
    max_lifetime=st.integers(min_value=60, max_value=3600),
    env=st.sampled_from(["production", "local", "development", "staging"]),
)
@settings(max_examples=100, deadline=None)
def test_property_15_production_bounds_agent_token_lifetime(
    remaining_lifetime: int,
    max_lifetime: int,
    env: str,
) -> None:
    # Feature: production-readiness-gap-closure, Property 15: Production bounds agent token lifetime
    priv, jwk_dict = _generate_ec_keypair()
    issuer = "https://auth.example.com"
    audience = "https://api.agentpay.com"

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
        environment=env,
        max_agent_token_lifetime_seconds=max_lifetime,
    )

    claims = {
        "iss": issuer,
        "aud": audience,
        "sub": "agent_identity_1",
        "tenant_id": "tenant_prop15",
        "agent_id": "agent_prop15",
        "iat": now_ts - 10,
        "nbf": now_ts - 10,
        "exp": now_ts + remaining_lifetime,
    }
    headers = {"kid": "key-lifetime-1", "alg": "ES256"}
    token = jwt.encode(claims, priv, algorithm="ES256", headers=headers)

    if env == "production":
        if remaining_lifetime <= max_lifetime:
            principal = validator.validate(token, now=now_dt)
            assert principal.agent_id == "agent_prop15"
        else:
            try:
                validator.validate(token, now=now_dt)
                raise AssertionError(
                    f"Expected TokenRejected in production for lifetime {remaining_lifetime} > {max_lifetime}"
                )
            except TokenRejected:
                pass
    else:
        # Outside production, lifetime alone does not cause rejection
        principal = validator.validate(token, now=now_dt)
        assert principal.agent_id == "agent_prop15"
