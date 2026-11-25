"""Property 14: DPoP proofs are bound and single-use.

# Feature: production-readiness-gap-closure, Property 14: DPoP proofs are bound and single-use
Validates: Requirements 12.5
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.application.ports.token_port import TokenRejected
from agentpay.security.tokens.dpop import (
    DpopValidator,
    InMemoryDpopReplayRepository,
    compute_ath,
    compute_jwk_thumbprint,
)


def _generate_client_keypair() -> tuple[ec.EllipticCurvePrivateKey, dict[str, str]]:
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key()
    jwk_dict = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(pub))
    jwk_dict["alg"] = "ES256"
    return priv, jwk_dict


@given(
    mutation=st.sampled_from(
        [
            "changed_htm",
            "changed_htu",
            "changed_ath",
            "mismatched_thumbprint",
            "replay_second_use",
        ]
    ),
    method=st.sampled_from(["POST", "GET", "PUT", "DELETE"]),
    path=st.sampled_from(["/api/v1/agent/action", "/api/v1/agent/checkout", "/api/v1/agent/carts"]),
)
@settings(max_examples=100, deadline=None)
def test_property_14_dpop_proofs_bound_and_single_use(
    mutation: str,
    method: str,
    path: str,
) -> None:
    # Feature: production-readiness-gap-closure, Property 14: DPoP proofs are bound and single-use
    client_priv, client_jwk = _generate_client_keypair()
    expected_thumbprint = compute_jwk_thumbprint(client_jwk)

    replay_repo = InMemoryDpopReplayRepository()
    validator = DpopValidator(
        replay_repo=replay_repo,
        public_base_url="https://api.agentpay.local",
    )

    access_token = f"at_{uuid.uuid4().hex}"
    ath = compute_ath(access_token)
    now_dt = datetime.now(UTC)
    now_ts = int(now_dt.timestamp())
    jti = f"jti_{uuid.uuid4().hex}"

    proof_headers = {
        "typ": "dpop+jwt",
        "alg": "ES256",
        "jwk": client_jwk,
    }

    base_url = "https://api.agentpay.local"
    full_url = f"{base_url}{path}"

    proof_payload = {
        "jti": jti,
        "htm": method,
        "htu": full_url,
        "iat": now_ts,
        "ath": ath,
    }

    if mutation == "replay_second_use":
        valid_proof = jwt.encode(
            proof_payload, client_priv, algorithm="ES256", headers=proof_headers
        )
        # First use must succeed
        thumbprint = validator.validate_proof(
            valid_proof,
            access_token=access_token,
            method=method,
            url=full_url,
            expected_jkt=expected_thumbprint,
            tenant_id="tenant_dpop_test",
            now=now_dt,
        )
        assert thumbprint == expected_thumbprint

        # Second presentation of same proof MUST be rejected with TokenRejected
        try:
            validator.validate_proof(
                valid_proof,
                access_token=access_token,
                method=method,
                url=full_url,
                expected_jkt=expected_thumbprint,
                tenant_id="tenant_dpop_test",
                now=now_dt,
            )
            raise AssertionError("Expected replay to be rejected with TokenRejected")
        except TokenRejected:
            return

    # Handle mutated proof
    mutated_payload = dict(proof_payload)
    mutated_jkt = expected_thumbprint

    if mutation == "changed_htm":
        other_method = "GET" if method != "GET" else "POST"
        mutated_payload["htm"] = other_method

    elif mutation == "changed_htu":
        mutated_payload["htu"] = f"{base_url}/other/path"

    elif mutation == "changed_ath":
        mutated_payload["ath"] = compute_ath("different_token")

    elif mutation == "mismatched_thumbprint":
        mutated_jkt = "other_thumbprint_hash_abc"

    proof_token = jwt.encode(mutated_payload, client_priv, algorithm="ES256", headers=proof_headers)

    try:
        validator.validate_proof(
            proof_token,
            access_token=access_token,
            method=method,
            url=full_url,
            expected_jkt=mutated_jkt,
            tenant_id="tenant_dpop_test",
            now=now_dt,
        )
        raise AssertionError(f"Expected TokenRejected for mutation '{mutation}' but it succeeded")
    except TokenRejected:
        pass
