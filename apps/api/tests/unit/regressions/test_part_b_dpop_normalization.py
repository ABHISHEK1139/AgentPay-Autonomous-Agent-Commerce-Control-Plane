"""Part B DPoP htu normalization and real request-boundary regressions."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from agentpay.api.app import ApiTestClient
from agentpay.api.factory import create_app
from agentpay.application.ports.token_port import TokenRejected
from agentpay.config.config import AppConfig, Environment
from agentpay.security.tokens.dpop import DpopValidator, compute_ath, compute_jwk_thumbprint
from agentpay.security.tokens.jwks_cache import IssuerConfig, JwksCache
from agentpay.security.tokens.jwt_validator import JwtTokenValidator

BASE = "https://api.agentpay.local"
PATH = "/agent/catalog"


def _key_pair() -> tuple[ec.EllipticCurvePrivateKey, dict[str, Any]]:
    key = ec.generate_private_key(ec.SECP256R1())
    return key, json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))


def _proof(
    key: ec.EllipticCurvePrivateKey,
    jwk: dict[str, Any],
    token: str,
    htu: str,
) -> str:
    return jwt.encode(
        {
            "htm": "GET",
            "htu": htu,
            "ath": compute_ath(token),
            "iat": int(datetime.now(UTC).timestamp()),
            "jti": uuid.uuid4().hex,
        },
        key,
        algorithm="ES256",
        headers={"typ": "dpop+jwt", "jwk": jwk},
    )


@pytest.mark.parametrize("htu", [PATH, "//unrelated.example/agent/catalog"])
def test_dpop_proof_htu_must_be_an_absolute_http_uri(htu: str) -> None:
    key, jwk = _key_pair()
    token = "test-bound-access-token"
    with pytest.raises(TokenRejected):
        DpopValidator(public_base_url=BASE).validate_proof(
            _proof(key, jwk, token, htu),
            access_token=token,
            method="GET",
            url=BASE + PATH,
            expected_jkt=compute_jwk_thumbprint(jwk),
            tenant_id="tenant_01",
        )


@pytest.mark.parametrize(
    "htu",
    [
        "https://api.agentpay.local:443/agent/catalog",
        "https://api.agentpay.local/agent/%63atalog",
        "https://api.agentpay.local/agent/./catalog",
    ],
    ids=["default-https-port", "unreserved-percent-encoding", "dot-segment"],
)
def test_dpop_accepts_uri_equivalence_after_syntax_and_scheme_normalization(htu: str) -> None:
    key, jwk = _key_pair()
    token = "test-bound-access-token"
    thumbprint = compute_jwk_thumbprint(jwk)
    assert (
        DpopValidator(public_base_url=BASE).validate_proof(
            _proof(key, jwk, token, htu),
            access_token=token,
            method="GET",
            url=BASE + PATH,
            expected_jkt=thumbprint,
            tenant_id="tenant_01",
        )
        == thumbprint
    )


def test_dpop_preserves_host_case_and_query_normalization_controls() -> None:
    key, jwk = _key_pair()
    token = "test-bound-access-token"
    thumbprint = compute_jwk_thumbprint(jwk)
    assert (
        DpopValidator(public_base_url=BASE).validate_proof(
            _proof(key, jwk, token, "HTTPS://API.AGENTPAY.LOCAL/agent/catalog"),
            access_token=token,
            method="GET",
            url=BASE + PATH + "?q=example#fragment",
            expected_jkt=thumbprint,
            tenant_id="tenant_01",
        )
        == thumbprint
    )


def test_first_valid_dpop_api_request_is_not_rejected_as_replay() -> None:
    app = create_app(AppConfig(environment=Environment.LOCAL))
    issuer_key, issuer_jwk = _key_pair()
    issuer_jwk["kid"] = "test-issuer-key"
    issuer = "https://auth.agentpay.local"
    now = datetime.now(UTC)
    cache = JwksCache(issuers=[IssuerConfig(issuer=issuer, audience=BASE)])
    cache.load_keys(issuer, [issuer_jwk], now=now)
    app.token_validator = JwtTokenValidator(
        jwks_cache=cache,
        dpop_validator=DpopValidator(public_base_url=BASE),
        default_audience=BASE,
    )
    proof_key, proof_jwk = _key_pair()
    now_ts = int(now.timestamp())
    token = jwt.encode(
        {
            "iss": issuer,
            "aud": BASE,
            "sub": "user_01",
            "tenant_id": "tenant_01",
            "agent_id": "agent_01",
            "scope": "commerce:read commerce:write",
            "iat": now_ts,
            "exp": now_ts + 600,
            "cnf": {"jkt": compute_jwk_thumbprint(proof_jwk)},
        },
        issuer_key,
        algorithm="ES256",
        headers={"kid": "test-issuer-key"},
    )
    headers = {
        "Authorization": f"DPoP {token}",
        "DPoP": _proof(proof_key, proof_jwk, token, BASE + PATH),
        "x-tenant-id": "tenant_01",
    }
    client = ApiTestClient(app)
    first = client.get(PATH, headers=headers)
    assert first.status_code == 200, first.body
    replay = client.get(PATH, headers=headers)
    assert replay.status_code == 401, replay.body
    assert "replay" in replay.body["error"]["message"].lower(), replay.body
