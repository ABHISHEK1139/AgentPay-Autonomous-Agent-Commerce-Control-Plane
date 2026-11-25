"""Property 13: Token validation rejects any single defect.

# Feature: production-readiness-gap-closure, Property 13: Token validation rejects any single defect
Validates: Requirements 12.2, 12.3, 12.4
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import jwt
from cryptography.hazmat.primitives import serialization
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
    jwk_dict["kid"] = "test-key-1"
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "ES256"
    return priv, jwk_dict


@given(
    mutation=st.sampled_from(
        [
            "changed_iss",
            "bad_aud",
            "expired",
            "not_yet_valid",
            "missing_tenant",
            "altered_tenant",
            "tampered_sig",
            "alg_none",
            "alg_hs256_key_confusion",
        ]
    ),
    tenant_suffix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=3, max_size=8),
)
@settings(max_examples=100, deadline=None)
def test_property_13_token_validation_rejects_single_defect(
    mutation: str,
    tenant_suffix: str,
) -> None:
    # Feature: production-readiness-gap-closure, Property 13: Token validation rejects any single defect
    priv, jwk_dict = _generate_ec_keypair()
    issuer = "https://auth.example.com"
    audience = "https://api.agentpay.com"
    tenant_id = f"tenant_{tenant_suffix}"

    jwks_cache = JwksCache(
        issuers=[
            IssuerConfig(
                issuer=issuer,
                audience=audience,
                tenant_claim="tenant_id",
            )
        ]
    )
    now_dt = datetime.now(UTC)
    jwks_cache.load_keys(issuer, [jwk_dict], now=now_dt)

    validator = JwtTokenValidator(
        jwks_cache=jwks_cache,
        default_audience=audience,
        environment="production",
    )

    now_ts = int(now_dt.timestamp())
    valid_claims = {
        "iss": issuer,
        "aud": audience,
        "sub": "user_123",
        "tenant_id": tenant_id,
        "agent_id": "agent_456",
        "exp": now_ts + 300,
        "nbf": now_ts - 10,
        "iat": now_ts - 10,
    }

    # Baseline valid token must be accepted
    headers = {"kid": "test-key-1", "alg": "ES256"}
    valid_token = jwt.encode(valid_claims, priv, algorithm="ES256", headers=headers)
    principal = validator.validate(valid_token, now=now_dt)
    assert principal.tenant_id == tenant_id
    assert principal.agent_id == "agent_456"

    # Now apply the single mutation
    mutated_claims = dict(valid_claims)
    mutated_headers = dict(headers)
    mutated_token = None

    if mutation == "changed_iss":
        mutated_claims["iss"] = "https://untrusted.issuer.com"
        mutated_token = jwt.encode(mutated_claims, priv, algorithm="ES256", headers=mutated_headers)

    elif mutation == "bad_aud":
        mutated_claims["aud"] = "https://wrong.audience.com"
        mutated_token = jwt.encode(mutated_claims, priv, algorithm="ES256", headers=mutated_headers)

    elif mutation == "expired":
        mutated_claims["exp"] = now_ts - 100
        mutated_token = jwt.encode(mutated_claims, priv, algorithm="ES256", headers=mutated_headers)

    elif mutation == "not_yet_valid":
        mutated_claims["nbf"] = now_ts + 100
        mutated_token = jwt.encode(mutated_claims, priv, algorithm="ES256", headers=mutated_headers)

    elif mutation == "missing_tenant":
        del mutated_claims["tenant_id"]
        mutated_token = jwt.encode(mutated_claims, priv, algorithm="ES256", headers=mutated_headers)

    elif mutation == "altered_tenant":
        mutated_claims["tenant_id"] = ""
        mutated_token = jwt.encode(mutated_claims, priv, algorithm="ES256", headers=mutated_headers)

    elif mutation == "tampered_sig":
        parts = valid_token.split(".")
        # Tamper last characters of the signature part
        tampered_sig = parts[2][:-4] + "AAAA"
        mutated_token = f"{parts[0]}.{parts[1]}.{tampered_sig}"

    elif mutation == "alg_none":
        mutated_headers["alg"] = "none"
        mutated_token = jwt.encode(mutated_claims, "", algorithm="none", headers=mutated_headers)

    elif mutation == "alg_hs256_key_confusion":
        mutated_headers["alg"] = "HS256"
        pub_pem = priv.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        import base64
        import hmac

        def _b64url(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")

        h_b64 = _b64url(json.dumps(mutated_headers).encode("utf-8"))
        p_b64 = _b64url(json.dumps(mutated_claims).encode("utf-8"))
        signing_input = f"{h_b64}.{p_b64}".encode()
        sig = hmac.new(pub_pem, signing_input, "sha256").digest()
        mutated_token = f"{h_b64}.{p_b64}.{_b64url(sig)}"

    assert mutated_token is not None

    try:
        validator.validate(mutated_token, now=now_dt)
        raise AssertionError(f"Expected TokenRejected for mutation '{mutation}' but it succeeded")
    except TokenRejected:
        pass
