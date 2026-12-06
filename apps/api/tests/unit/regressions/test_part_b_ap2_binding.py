"""Part B AP2 checkout binding regressions using real local ECDSA signatures."""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from agentpay.adapters.protocols.ap2_mandates import Ap2MandateVerifier
from agentpay.adapters.protocols.base import MandateVerificationError
from agentpay.api.app import AgentPayApiApp, ApiTestClient
from agentpay.api.factory import create_app
from agentpay.config.config import AppConfig, Environment
from agentpay.domain.identity import UserRole

TENANT = "tenant_01"
ACP = "/api/v1/acp/checkout_sessions"


def _checkout_hash(checkout_jwt: str) -> str:
    return (
        base64.urlsafe_b64encode(hashlib.sha256(checkout_jwt.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )


def _bundle(
    key: ec.EllipticCurvePrivateKey,
    session_id: str,
    *,
    amount: int = 129900,
    currency: str = "INR",
    merchant_id: str = "merch_01",
    variant_id: str = "var_01",
    co_hash: str | None = None,
    co_constraints: dict[str, Any] | None = None,
    pm_constraints: dict[str, Any] | None = None,
) -> dict[str, str]:
    now = int(datetime.now(UTC).timestamp())
    checkout_jwt = jwt.encode(
        {
            "session_id": session_id,
            "order_id": session_id,
            "merchant_id": merchant_id,
            "line_items": [{"variant_id": variant_id, "quantity": 1}],
            "iat": now,
            "exp": now + 600,
        },
        key,
        algorithm="ES256",
    )
    checkout_hash = _checkout_hash(checkout_jwt)
    checkout_mandate = {
        "vct": "mandate.checkout.1",
        "checkout_jwt": checkout_jwt,
        "checkout_hash": co_hash if co_hash is not None else checkout_hash,
        "merchant_id": merchant_id,
        "iat": now,
        "exp": now + 600,
        "constraints": co_constraints or {},
    }
    payment_mandate = {
        "vct": "mandate.payment.1",
        "transaction_id": checkout_hash,
        "payment_amount": {"amount": amount, "currency": currency},
        "payee": {"id": merchant_id},
        "iat": now,
        "exp": now + 600,
        "constraints": pm_constraints or {},
    }
    return {
        "checkout_jwt": checkout_jwt,
        "checkout_mandate_sd_jwt": jwt.encode(checkout_mandate, key, algorithm="ES256") + "~",
        "payment_mandate_sd_jwt": jwt.encode(payment_mandate, key, algorithm="ES256") + "~",
    }


def _app_and_session() -> tuple[AgentPayApiApp, str, ec.EllipticCurvePrivateKey]:
    app = create_app(AppConfig(environment=Environment.LOCAL))
    key = ec.generate_private_key(ec.SECP256R1())
    app._ap2_trust_anchors[TENANT] = (key.public_key(),)
    status, body = (
        ApiTestClient(app)
        .as_agent("agent_01")
        .post(
            ACP,
            json_body={"items": [{"variant_id": "var_01", "quantity": 1}]},
            headers={"API-Version": "2026-04-17", "Idempotency-Key": "create-session-for-ap2"},
        )
    )
    assert status == 201, body
    assert body["cart"]["total_minor"] == 129900, body
    return app, body["id"], key


def test_ap2_route_rejects_a_nonexistent_checkout() -> None:
    app, _, key = _app_and_session()
    nonexistent_id = "cs_never_created"
    status, body = (
        ApiTestClient(app)
        .as_agent("agent_01")
        .post(
            f"/api/v1/protocols/ap2/v0.2/checkouts/{nonexistent_id}/mandates",
            json_body=_bundle(key, nonexistent_id),
        )
    )
    assert 400 <= status < 500, body


@pytest.mark.parametrize(
    "mutation",
    [
        {"amount": 1},
        {"currency": "USD"},
        {"merchant_id": "merchant_other"},
        {"variant_id": "variant_other"},
    ],
    ids=["amount", "currency", "merchant", "line-items"],
)
def test_ap2_route_binds_mandate_to_server_checkout_even_with_body_expectations(
    mutation: dict[str, Any],
) -> None:
    app, session_id, key = _app_and_session()
    payload: dict[str, Any] = _bundle(key, session_id, **mutation)
    payload.update(
        expected_amount_minor=mutation.get("amount", 129900),
        expected_currency=mutation.get("currency", "INR"),
        expected_merchant_id=mutation.get("merchant_id", "merch_01"),
    )
    status, body = (
        ApiTestClient(app)
        .as_agent("agent_01")
        .post(
            f"/api/v1/protocols/ap2/v0.2/checkouts/{session_id}/mandates",
            json_body=payload,
        )
    )
    assert 400 <= status < 500, body


def test_ap2_route_denies_another_buyers_checkout_before_consuming_mandate() -> None:
    app, session_id, key = _app_and_session()
    status, body = (
        ApiTestClient(app)
        .as_buyer(principal_id="user_other")
        .post(
            f"/api/v1/protocols/ap2/v0.2/checkouts/{session_id}/mandates",
            json_body=_bundle(key, session_id),
        )
    )
    assert status == 403, body


@pytest.mark.parametrize("role", [UserRole.AUDITOR, UserRole.MERCHANT_ADMIN])
def test_ap2_mandate_consumption_denies_roles_without_commerce_authority(role: UserRole) -> None:
    app, session_id, key = _app_and_session()
    client = ApiTestClient(app)
    token = client.create_token(
        tenant_id=TENANT,
        principal_id="role_probe",
        role=role,
        scopes=("commerce:read", "commerce:write"),
    )
    status, body = client.post(
        f"/api/v1/protocols/ap2/v0.2/checkouts/{session_id}/mandates",
        headers={"Authorization": f"Bearer {token}"},
        json_body=_bundle(key, session_id),
    )
    assert status == 403, body


def test_ap2_mandate_cannot_move_between_identical_checkout_sessions() -> None:
    app, original_session, key = _app_and_session()
    client = ApiTestClient(app).as_agent("agent_01")
    created_status, other = client.post(
        ACP,
        json_body={"items": [{"variant_id": "var_01", "quantity": 1}]},
        headers={"API-Version": "2026-04-17", "Idempotency-Key": "second-identical-session"},
    )
    assert created_status == 201, other
    assert other["id"] != original_session
    payload = _bundle(key, original_session)
    wrong = client.post(
        f"/api/v1/protocols/ap2/v0.2/checkouts/{other['id']}/mandates", json_body=payload
    )
    assert wrong.status_code == 422, wrong.body
    # A rejected presentation cannot burn the mandate for its intended checkout.
    correct = client.post(
        f"/api/v1/protocols/ap2/v0.2/checkouts/{original_session}/mandates", json_body=payload
    )
    assert correct.status_code == 200, correct.body


def test_checkout_mandate_hash_must_bind_to_the_supplied_checkout() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    payload = _bundle(key, "cs_test", co_hash="hash-of-a-different-checkout")
    with pytest.raises(MandateVerificationError):
        Ap2MandateVerifier().verify_mandate(
            TENANT,
            payload["checkout_jwt"],
            payload["checkout_mandate_sd_jwt"],
            payload["payment_mandate_sd_jwt"],
            trusted_keys=[key.public_key()],
        )


def test_payment_mandate_cannot_overwrite_checkout_merchant_constraint() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    payload = _bundle(
        key,
        "cs_test",
        co_constraints={"checkout.allowed_merchants": ["only_authorized_merchant"]},
        pm_constraints={"checkout.allowed_merchants": ["merch_01"]},
    )
    with pytest.raises(MandateVerificationError):
        Ap2MandateVerifier().verify_mandate(
            TENANT,
            payload["checkout_jwt"],
            payload["checkout_mandate_sd_jwt"],
            payload["payment_mandate_sd_jwt"],
            trusted_keys=[key.public_key()],
        )
