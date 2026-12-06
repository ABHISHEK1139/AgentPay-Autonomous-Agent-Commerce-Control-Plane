"""Property 24: AP2 Mandates are Verified and Bound Before Use (§18.4, §18.5).

Verifies:
1. Closed SD-JWT disclosures are parsed and validated against _sd digests (CVE-2026-62374 mitigation).
2. Unmatched disclosures fail verification with MANDATE_VERIFICATION_FAILED.
3. checkout_hash is cryptographically bound to transaction_id in Payment Mandate.
4. Non-ECDSA algorithms (e.g. Ed25519/EdDSA) are rejected per AP2 v0.2 spec.
5. Unknown or violated constraints fail verification with unresolved_constraint.
6. Single-use enforcement prevents replay of leaf mandate tokens.
7. Missing ISO 4217 currency is rejected with MissingCurrencyError.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from agentpay.adapters.in_memory.payment_repository import InMemoryIdempotencyStore
from agentpay.adapters.protocols.ap2_mandates import Ap2MandateVerifier, _base64url_encode
from agentpay.adapters.protocols.base import MandateVerificationError, MissingCurrencyError
from agentpay.api.app import ApiTestClient
from agentpay.api.factory import create_app
from agentpay.config.config import AppConfig, Environment


def _create_test_key_pair() -> tuple[ec.EllipticCurvePrivateKey, ec.EllipticCurvePublicKey]:
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_key = private_key.public_key()
    return private_key, public_key


def _make_sd_jwt(
    claims: dict[str, Any],
    disclosures: list[tuple[str, str, Any]],
    private_key: ec.EllipticCurvePrivateKey,
    alg: str = "ES256",
) -> str:
    """Create an RFC 9901 SD-JWT with disclosure strings and _sd digests."""
    disc_strings: list[str] = []
    sd_digests: list[str] = []

    for salt, name, value in disclosures:
        disc_json = json.dumps([salt, name, value], separators=(",", ":")).encode("utf-8")
        disc_b64 = _base64url_encode(disc_json)
        disc_strings.append(disc_b64)
        digest = _base64url_encode(hashlib.sha256(disc_b64.encode("ascii")).digest())
        sd_digests.append(digest)

    issuer_claims = dict(claims)
    if sd_digests:
        existing_sd = list(issuer_claims.get("_sd", []))
        issuer_claims["_sd"] = existing_sd + sd_digests

    issuer_jwt = jwt.encode(issuer_claims, private_key, algorithm=alg)
    return f"{issuer_jwt}~" + "~".join(disc_strings) + "~"


def test_ap2_mandate_verification_success() -> None:
    priv_key, pub_key = _create_test_key_pair()
    now = datetime.now(UTC)
    exp = int((now + timedelta(minutes=10)).timestamp())
    iat = int(now.timestamp())

    # 1. Create checkout_jwt
    checkout_payload = {
        "order_id": "ord_ap2_123",
        "merchant_id": "merch_01",
        "iat": iat,
        "exp": exp,
    }
    checkout_jwt = jwt.encode(checkout_payload, priv_key, algorithm="ES256")
    checkout_hash = _base64url_encode(hashlib.sha256(checkout_jwt.encode("ascii")).digest())

    # 2. Create Checkout Mandate SD-JWT (vct: mandate.checkout.1)
    co_claims = {
        "vct": "mandate.checkout.1",
        "merchant_id": "merch_01",
        "iat": iat,
        "exp": exp,
        "constraints": {
            "checkout.allowed_merchants": ["merch_01", "merch_02"],
        },
    }
    co_disclosures = [("salt1", "customer_name", "Alice")]
    co_sd_jwt = _make_sd_jwt(co_claims, co_disclosures, priv_key)

    # 3. Create Payment Mandate SD-JWT (vct: mandate.payment.1)
    pm_claims = {
        "vct": "mandate.payment.1",
        "transaction_id": checkout_hash,  # Bound to checkout_jwt!
        "payment_amount": {
            "amount": 2500,
            "currency": "USD",
        },
        "iat": iat,
        "exp": exp,
        "constraints": {
            "payment.amount_range": {"min": 100, "max": 5000},
        },
    }
    pm_disclosures = [("salt2", "shipping_address", "123 Main St")]
    pm_sd_jwt = _make_sd_jwt(pm_claims, pm_disclosures, priv_key)

    idempotency_store = InMemoryIdempotencyStore()
    verifier = Ap2MandateVerifier(idempotency_store=idempotency_store)

    verified = verifier.verify_mandate(
        tenant_id="tenant_01",
        checkout_jwt_str=checkout_jwt,
        checkout_mandate_sd_jwt=co_sd_jwt,
        payment_mandate_sd_jwt=pm_sd_jwt,
        public_key=pub_key,
    )

    assert verified.checkout_hash == checkout_hash
    assert verified.transaction_id == checkout_hash
    assert verified.amount_minor == 2500
    assert verified.currency == "USD"
    assert verified.merchant_id == "merch_01"
    assert verified.order_ref == "ord_ap2_123"
    assert verified.disclosures.get("customer_name") == "Alice"
    assert verified.disclosures.get("shipping_address") == "123 Main St"


def test_ap2_mandate_unmatched_disclosure_fails_cve_2026_62374() -> None:
    """Reject unmatched SD-JWT disclosures under configured trust anchor (BUG-06 Option A)."""
    priv_key, pub_key = _create_test_key_pair()
    now = datetime.now(UTC)
    exp = int((now + timedelta(minutes=10)).timestamp())
    iat = int(now.timestamp())

    checkout_jwt = jwt.encode(
        {"order_id": "ord_1", "iat": iat, "exp": exp}, priv_key, algorithm="ES256"
    )
    checkout_hash = _base64url_encode(hashlib.sha256(checkout_jwt.encode("ascii")).digest())

    co_claims = {"vct": "mandate.checkout.1", "iat": iat, "exp": exp}
    co_sd_jwt = _make_sd_jwt(co_claims, [("salt", "real_claim", "val")], priv_key)

    # Injected disclosure not in _sd digests
    fake_disc = _base64url_encode(b'["fakesalt","injected_claim","dangerous"]')
    tampered_co_sd_jwt = co_sd_jwt + fake_disc + "~"

    pm_claims = {
        "vct": "mandate.payment.1",
        "transaction_id": checkout_hash,
        "payment_amount": {"amount": 1000, "currency": "USD"},
        "iat": iat,
        "exp": exp,
    }
    pm_sd_jwt = _make_sd_jwt(pm_claims, [], priv_key)

    verifier = Ap2MandateVerifier()
    with pytest.raises(MandateVerificationError) as exc_info:
        verifier.verify_mandate(
            tenant_id="tenant_01",
            checkout_jwt_str=checkout_jwt,
            checkout_mandate_sd_jwt=tampered_co_sd_jwt,
            payment_mandate_sd_jwt=pm_sd_jwt,
            trusted_keys=[pub_key],
        )
    assert exc_info.value.details.get("reason") == "invalid_mandate"
    assert "Unmatched disclosure digest" in str(exc_info.value)


def test_ap2_mandate_binding_mismatch_rejected() -> None:
    """Reject payment mandate whose transaction_id does not match checkout_hash (BUG-06 Option A)."""
    priv_key, pub_key = _create_test_key_pair()
    now = datetime.now(UTC)
    exp = int((now + timedelta(minutes=10)).timestamp())
    iat = int(now.timestamp())

    checkout_jwt = jwt.encode(
        {"order_id": "ord_1", "iat": iat, "exp": exp}, priv_key, algorithm="ES256"
    )
    co_sd_jwt = _make_sd_jwt({"vct": "mandate.checkout.1", "iat": iat, "exp": exp}, [], priv_key)

    # payment mandate transaction_id bound to wrong hash!
    pm_claims = {
        "vct": "mandate.payment.1",
        "transaction_id": "wrong_checkout_hash",
        "payment_amount": {"amount": 1000, "currency": "USD"},
        "iat": iat,
        "exp": exp,
    }
    pm_sd_jwt = _make_sd_jwt(pm_claims, [], priv_key)

    verifier = Ap2MandateVerifier()
    with pytest.raises(MandateVerificationError) as exc_info:
        verifier.verify_mandate(
            tenant_id="tenant_01",
            checkout_jwt_str=checkout_jwt,
            checkout_mandate_sd_jwt=co_sd_jwt,
            payment_mandate_sd_jwt=pm_sd_jwt,
            trusted_keys=[pub_key],
        )
    assert exc_info.value.details.get("reason") == "invalid_mandate"
    assert "does not match checkout_hash" in str(exc_info.value)


def test_ap2_mandate_eddsa_rejected_per_spec() -> None:
    """Edwards-curve algorithms rejected per AP2 v0.2 spec even when trust anchors are configured."""
    now = datetime.now(UTC)
    exp = int((now + timedelta(minutes=10)).timestamp())
    iat = int(now.timestamp())

    # Build header with alg: Ed25519
    header_b64 = _base64url_encode(b'{"alg":"EdDSA","typ":"JWT"}')
    payload_b64 = _base64url_encode(
        json.dumps({"order_id": "ord_1", "iat": iat, "exp": exp}).encode("utf-8")
    )
    eddsa_jwt = f"{header_b64}.{payload_b64}.fakesig"

    priv_key, pub_key = _create_test_key_pair()
    co_sd_jwt = _make_sd_jwt({"vct": "mandate.checkout.1", "iat": iat, "exp": exp}, [], priv_key)
    pm_sd_jwt = _make_sd_jwt(
        {
            "vct": "mandate.payment.1",
            "transaction_id": "any",
            "payment_amount": {"amount": 10, "currency": "USD"},
        },
        [],
        priv_key,
    )

    verifier = Ap2MandateVerifier()
    with pytest.raises(MandateVerificationError) as exc_info:
        verifier.verify_mandate(
            tenant_id="tenant_01",
            checkout_jwt_str=eddsa_jwt,
            checkout_mandate_sd_jwt=co_sd_jwt,
            payment_mandate_sd_jwt=pm_sd_jwt,
            trusted_keys=[pub_key],
        )
    assert "must use ECDSA ES256 or ES384" in str(exc_info.value)


def test_ap2_mandate_unknown_constraint_fails_closed() -> None:
    """Unknown constraints fail closed with unresolved_constraint under signed trust anchor (BUG-06 Option A)."""
    priv_key, pub_key = _create_test_key_pair()
    now = datetime.now(UTC)
    exp = int((now + timedelta(minutes=10)).timestamp())
    iat = int(now.timestamp())

    checkout_jwt = jwt.encode(
        {"order_id": "ord_1", "iat": iat, "exp": exp}, priv_key, algorithm="ES256"
    )
    checkout_hash = _base64url_encode(hashlib.sha256(checkout_jwt.encode("ascii")).digest())

    co_claims = {
        "vct": "mandate.checkout.1",
        "iat": iat,
        "exp": exp,
        "constraints": {
            "unsupported.custom_constraint": "some_value",
        },
    }
    co_sd_jwt = _make_sd_jwt(co_claims, [], priv_key)
    pm_sd_jwt = _make_sd_jwt(
        {
            "vct": "mandate.payment.1",
            "transaction_id": checkout_hash,
            "payment_amount": {"amount": 500, "currency": "USD"},
            "iat": iat,
            "exp": exp,
        },
        [],
        priv_key,
    )

    verifier = Ap2MandateVerifier()
    with pytest.raises(MandateVerificationError) as exc_info:
        verifier.verify_mandate(
            tenant_id="tenant_01",
            checkout_jwt_str=checkout_jwt,
            checkout_mandate_sd_jwt=co_sd_jwt,
            payment_mandate_sd_jwt=pm_sd_jwt,
            trusted_keys=[pub_key],
        )
    assert exc_info.value.details.get("reason") == "unresolved_constraint"


def test_ap2_mandate_single_use_replay_rejection() -> None:
    """Single-use replay check with real trust-anchor signature verification (BUG-06 Option A)."""
    priv_key, pub_key = _create_test_key_pair()
    now = datetime.now(UTC)
    exp = int((now + timedelta(minutes=10)).timestamp())
    iat = int(now.timestamp())

    checkout_jwt = jwt.encode(
        {"order_id": "ord_1", "iat": iat, "exp": exp}, priv_key, algorithm="ES256"
    )
    checkout_hash = _base64url_encode(hashlib.sha256(checkout_jwt.encode("ascii")).digest())

    co_sd_jwt = _make_sd_jwt({"vct": "mandate.checkout.1", "iat": iat, "exp": exp}, [], priv_key)
    pm_sd_jwt = _make_sd_jwt(
        {
            "vct": "mandate.payment.1",
            "transaction_id": checkout_hash,
            "payment_amount": {"amount": 500, "currency": "USD"},
            "iat": iat,
            "exp": exp,
        },
        [],
        priv_key,
    )

    store = InMemoryIdempotencyStore()
    verifier = Ap2MandateVerifier(idempotency_store=store)

    # First presentation succeeds
    v1 = verifier.verify_mandate(
        "tenant_01",
        checkout_jwt,
        co_sd_jwt,
        pm_sd_jwt,
        trusted_keys=[pub_key],
    )
    assert v1.amount_minor == 500

    # Second presentation of same Payment Mandate fails single-use check (§20)
    with pytest.raises(MandateVerificationError) as exc_info:
        verifier.verify_mandate(
            "tenant_01",
            checkout_jwt,
            co_sd_jwt,
            pm_sd_jwt,
            trusted_keys=[pub_key],
        )
    assert exc_info.value.details.get("reason") == "mandate_already_used"


def test_ap2_mandate_missing_currency_fails() -> None:
    """Missing ISO 4217 currency fails closed under configured trust anchor (BUG-06 Option A)."""
    priv_key, pub_key = _create_test_key_pair()
    now = datetime.now(UTC)
    exp = int((now + timedelta(minutes=10)).timestamp())
    iat = int(now.timestamp())

    checkout_jwt = jwt.encode(
        {"order_id": "ord_1", "iat": iat, "exp": exp}, priv_key, algorithm="ES256"
    )
    checkout_hash = _base64url_encode(hashlib.sha256(checkout_jwt.encode("ascii")).digest())

    co_sd_jwt = _make_sd_jwt({"vct": "mandate.checkout.1", "iat": iat, "exp": exp}, [], priv_key)
    pm_sd_jwt = _make_sd_jwt(
        {
            "vct": "mandate.payment.1",
            "transaction_id": checkout_hash,
            "payment_amount": {"amount": 500},
            "iat": iat,
            "exp": exp,
        },
        [],
        priv_key,
    )

    verifier = Ap2MandateVerifier()
    with pytest.raises(MissingCurrencyError):
        verifier.verify_mandate(
            "tenant_01",
            checkout_jwt,
            co_sd_jwt,
            pm_sd_jwt,
            trusted_keys=[pub_key],
        )


def test_ap2_mandate_fails_closed_without_trust_anchor_and_verifies_http_endpoint() -> None:
    """BUG-06 Option A: Fail closed when trust anchor missing, reject forged/body-key payloads, accept configured tenant anchor."""
    priv_key, pub_key = _create_test_key_pair()
    attacker_priv, attacker_pub = _create_test_key_pair()
    now = datetime.now(UTC)
    exp = int((now + timedelta(minutes=10)).timestamp())
    iat = int(now.timestamp())

    checkout_jwt = jwt.encode(
        {"order_id": "ord_http_1", "merchant_id": "merch_01", "iat": iat, "exp": exp},
        priv_key,
        algorithm="ES256",
    )
    checkout_hash = _base64url_encode(hashlib.sha256(checkout_jwt.encode("ascii")).digest())
    co_sd_jwt = _make_sd_jwt(
        {"vct": "mandate.checkout.1", "merchant_id": "merch_01", "iat": iat, "exp": exp},
        [],
        priv_key,
    )
    pm_sd_jwt = _make_sd_jwt(
        {
            "vct": "mandate.payment.1",
            "transaction_id": checkout_hash,
            "payment_amount": {"amount": 2500, "currency": "USD"},
            "iat": iat,
            "exp": exp,
        },
        [],
        priv_key,
    )

    # 1. Direct verifier without trust anchor must fail closed
    verifier = Ap2MandateVerifier()
    with pytest.raises(MandateVerificationError) as exc_no_key:
        verifier.verify_mandate("tenant_01", checkout_jwt, co_sd_jwt, pm_sd_jwt)
    assert exc_no_key.value.details.get("reason") == "untrusted_mandate"

    # 2. Tampered SD-JWT issuer signature must fail closed even if checkout_jwt is validly signed
    forged_pm_sd_jwt = _make_sd_jwt(
        {
            "vct": "mandate.payment.1",
            "transaction_id": checkout_hash,
            "payment_amount": {"amount": 2500, "currency": "USD"},
            "iat": iat,
            "exp": exp,
        },
        [],
        attacker_priv,
    )
    with pytest.raises(MandateVerificationError) as exc_forged:
        verifier.verify_mandate(
            "tenant_01",
            checkout_jwt,
            co_sd_jwt,
            forged_pm_sd_jwt,
            trusted_keys=[pub_key],
        )
    assert exc_forged.value.details.get("reason") == "invalid_mandate"

    # 3. HTTP endpoint without configured tenant trust anchor fails closed
    app_no_anchor = create_app(AppConfig(environment=Environment.LOCAL))
    client_no_anchor = ApiTestClient(app_no_anchor).as_buyer(principal_id="user_01")
    s_no_anchor, b_no_anchor = client_no_anchor.post(
        "/api/v1/protocols/ap2/v0.2/checkouts/cs_01/mandates",
        json_body={
            "checkout_jwt": checkout_jwt,
            "checkout_mandate_sd_jwt": co_sd_jwt,
            "payment_mandate_sd_jwt": pm_sd_jwt,
        },
    )
    assert s_no_anchor == 422
    assert b_no_anchor["error"]["code"] == "MANDATE_VERIFICATION_FAILED"

    # 4. HTTP endpoint rejects untrusted request-body public_key
    attacker_pem = attacker_pub.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("utf-8")
    pub_jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(pub_key))
    cfg = AppConfig.from_env(
        {
            "AGENTPAY_ENVIRONMENT": "local",
            "AGENTPAY_AP2_TRUST_ANCHORS": json.dumps({"tenant_01": {"keys": [pub_jwk]}}),
        }
    )
    app_with_anchor = create_app(cfg)
    client = ApiTestClient(app_with_anchor).as_buyer(principal_id="user_01")

    s_body_key, b_body_key = client.post(
        "/api/v1/protocols/ap2/v0.2/checkouts/cs_01/mandates",
        json_body={
            "checkout_jwt": checkout_jwt,
            "checkout_mandate_sd_jwt": co_sd_jwt,
            "payment_mandate_sd_jwt": pm_sd_jwt,
            "public_key": attacker_pem,
        },
    )
    assert s_body_key == 422
    assert b_body_key["error"]["code"] == "INVALID_REQUEST_BODY"

    # 5. HTTP endpoint verifies against configured tenant trust anchor.
    # F-62 / ADR-0016 §3 step 8 / ADR-0025: the mandate must bind to a server-side checkout,
    # so an unknown checkout id is rejected and the mandate is built from a real ACP session
    # (amount, currency, payee, and line items all come from that AgentPay-priced cart).
    s_unknown, b_unknown = client.post(
        "/api/v1/protocols/ap2/v0.2/checkouts/cs_01/mandates",
        json_body={
            "checkout_jwt": checkout_jwt,
            "checkout_mandate_sd_jwt": co_sd_jwt,
            "payment_mandate_sd_jwt": pm_sd_jwt,
        },
    )
    assert s_unknown == 404
    assert b_unknown["error"]["code"] == "CHECKOUT_NOT_FOUND"

    s_cs, b_cs = (
        ApiTestClient(app_with_anchor)
        .as_agent("agent_01")
        .post(
            "/api/v1/acp/checkout_sessions",
            json_body={"items": [{"variant_id": "var_01", "quantity": 1}]},
            headers={"API-Version": "2026-04-17", "Idempotency-Key": "p24-ap2-session"},
        )
    )
    assert s_cs == 201, b_cs
    session_id = b_cs["id"]
    assert b_cs["cart"]["total_minor"] == 129900
    bound_checkout_jwt = jwt.encode(
        {
            "order_id": session_id,
            "merchant_id": "merch_01",
            "line_items": [{"variant_id": "var_01", "quantity": 1}],
            "iat": iat,
            "exp": exp,
        },
        priv_key,
        algorithm="ES256",
    )
    bound_hash = _base64url_encode(hashlib.sha256(bound_checkout_jwt.encode("ascii")).digest())
    bound_co_sd_jwt = _make_sd_jwt(
        {
            "vct": "mandate.checkout.1",
            "merchant_id": "merch_01",
            "checkout_hash": bound_hash,
            "iat": iat,
            "exp": exp,
        },
        [],
        priv_key,
    )
    bound_pm_sd_jwt = _make_sd_jwt(
        {
            "vct": "mandate.payment.1",
            "transaction_id": bound_hash,
            "payment_amount": {"amount": 129900, "currency": "INR"},
            "payee": {"id": "merch_01"},
            "iat": iat,
            "exp": exp,
        },
        [],
        priv_key,
    )
    s_ok, b_ok = client.post(
        f"/api/v1/protocols/ap2/v0.2/checkouts/{session_id}/mandates",
        json_body={
            "checkout_jwt": bound_checkout_jwt,
            "checkout_mandate_sd_jwt": bound_co_sd_jwt,
            "payment_mandate_sd_jwt": bound_pm_sd_jwt,
        },
    )
    assert s_ok == 200, b_ok
    assert b_ok["status"] == "VERIFIED"
    assert b_ok["amount_minor"] == 129900
    assert b_ok["currency"] == "INR"
