"""Regression tests for M2 backend & SDK bug remediations (BUG-02..BUG-05, BUG-07..BUG-12, G-06, G-08)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import urllib.error
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from agentpay.adapters.in_memory.identity_repository import (
    InMemoryAgentRepository,
    InMemoryCredentialRepository,
)
from agentpay.adapters.in_memory.payment_repository import InMemoryIdempotencyStore
from agentpay.adapters.razorpay_sandbox_provider import RazorpaySandboxProvider
from agentpay.adapters.webhooks.stripe_verifier import StripeWebhookVerifier
from agentpay.api.app import AgentPayApiApp, ApiTestClient
from agentpay.api.factory import create_app
from agentpay.api.serving import AsgiServingApp
from agentpay.application.services.readiness_service import ReadinessService, _get_alembic_head
from agentpay.config.config import AppConfig, Environment, PaymentProviderType
from agentpay.config.secrets import FileMountSecretProvider
from agentpay.domain.errors import DependencyUnavailableError
from agentpay.domain.identity import Agent, AgentStatus, UserRole
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentStatus
from agentpay.domain.protocols.acp import AcpCheckoutSession, AcpSessionStatus
from agentpay.infrastructure.database.base import Base
from agentpay.infrastructure.database.models.protocol_session import AcpCheckoutSessionModel
from agentpay.infrastructure.database.repositories.provider_mapping_repository import (
    SqlAlchemyProviderTransactionMappingRepository,
)
from agentpay.infrastructure.observability import otlp_export
from agentpay.infrastructure.observability.tracer import Span
from agentpay.security.tokens.dpop import (
    DpopValidator,
    InMemoryDpopReplayRepository,
    SqlAlchemyDpopReplayRepository,
    compute_ath,
    compute_jwk_thumbprint,
)
from agentpay.security.tokens.jwks_cache import IssuerConfig, JwksCache
from agentpay.security.tokens.jwt_validator import JwtTokenValidator


def test_bug02_asgi_serving_preserves_query_string() -> None:
    """BUG-02: AsgiServingApp must forward decoded scope['query_string'] to handle_request."""

    async def _run() -> None:
        app = create_app(AppConfig(environment=Environment.LOCAL))
        buyer_key = "apk_test_buyer_key_tenant_01"
        serving = AsgiServingApp(app=app)
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        scope: dict[str, Any] = {
            "type": "http",
            "method": "GET",
            "path": "/agent/catalog",
            "query_string": b"q=Server",
            "headers": [
                [b"x-api-key", buyer_key.encode("ascii")],
                [b"x-tenant-id", b"tenant_01"],
            ],
        }
        await serving(scope, receive, send)
        assert sent[0]["status"] == 200
        body = json.loads(sent[1]["body"].decode("utf-8"))
        names = [p["name"] for p in body["products"]]
        assert names == ["Enterprise Server Rack"]

    asyncio.run(_run())


def test_bug03_tool_execution_enforces_actor_identity() -> None:
    """BUG-03: Tool endpoints must enforce _check_actor_identity against impersonation."""
    app = create_app(AppConfig(environment=Environment.LOCAL))
    tenant_hdr = {"X-Tenant-ID": "tenant_01"}
    # agent_01 is bound to user_01; another buyer usr_other cannot invoke tools as agent_01
    impersonator = ApiTestClient(app).as_buyer(principal_id="usr_other")
    s1, b1 = impersonator.post(
        "/api/v1/tools/search_products/invoke",
        json_body={"agent_id": "agent_01", "parameters": {"query": "Laptop"}},
        headers=tenant_hdr,
    )
    assert s1 == 403
    assert b1["error"]["code"] == "AGENT_IMPERSONATION_DENIED"

    # agent_01 cannot invoke tools pretending to be agent_02
    agent_client = ApiTestClient(app).as_agent("agent_01")
    s2, b2 = agent_client.post(
        "/agent/tools/search_products/execute",
        json_body={"agent_id": "agent_02", "parameters": {"query": "Laptop"}},
        headers=tenant_hdr,
    )
    assert s2 == 403
    assert b2["error"]["code"] == "AGENT_IMPERSONATION_DENIED"

    # Valid principal user_01 succeeds
    owner = ApiTestClient(app).as_buyer(principal_id="user_01")
    s3, b3 = owner.post(
        "/api/v1/tools/search_products/invoke",
        json_body={"agent_id": "agent_01", "parameters": {"query": "Laptop"}},
        headers=tenant_hdr,
    )
    assert s3 == 200
    assert b3["status"] == "success"


def test_bug04_acp_checkout_sessions_enforce_actor_identity_and_credential_tenant() -> None:
    """BUG-04: ACP checkout sessions enforce _check_actor_identity on create/get/update/cancel/expire."""
    app = create_app(AppConfig(environment=Environment.LOCAL))
    owner = ApiTestClient(app).as_buyer(principal_id="user_01")
    other_buyer = ApiTestClient(app).as_buyer(principal_id="usr_impersonator")
    tenant_hdr = {"X-Tenant-ID": "tenant_01"}

    # 1. Impersonation rejected on create
    s_imp, b_imp = other_buyer.post(
        "/api/v1/acp/checkout_sessions",
        json_body={"items": [{"variant_id": "var_01", "quantity": 1}]},
        headers={"API-Version": "2026-04-17", "Idempotency-Key": "idem_imp_1", **tenant_hdr},
    )
    assert s_imp == 403
    assert b_imp["error"]["code"] == "PRINCIPAL_IMPERSONATION_DENIED"

    # 2. Owner creates session without X-Tenant-ID (uses cred.tenant_id, ignoring body buyer.tenant_id per ADR-0016)
    owner_token = owner.create_token(
        tenant_id="tenant_01", principal_id="user_01", role=UserRole.BUYER
    )
    s_ok, b_ok = owner.post(
        "/api/v1/acp/checkout_sessions",
        json_body={
            "items": [{"variant_id": "var_01", "quantity": 1}],
            "buyer": {"tenant_id": "tenant_spoofed"},
        },
        headers={
            "Authorization": f"Bearer {owner_token}",
            "API-Version": "2026-04-17",
            "Idempotency-Key": "idem_owner_1",
        },
    )
    assert s_ok == 201
    session_id = b_ok["id"]
    assert b_ok["buyer"]["tenant_id"] == "tenant_01"

    # 3. Other buyer cannot get/update/complete/cancel/expire owner's session
    for method, suffix, extra_hdr in (
        ("GET", "", {}),
        ("POST", "", {"Idempotency-Key": "idem_imp_upd"}),
        ("POST", "/complete", {"Idempotency-Key": "idem_imp_cmp"}),
        ("POST", "/cancel", {"Idempotency-Key": "idem_imp_can"}),
        ("POST", "/expire", {"Idempotency-Key": "idem_imp_exp"}),
    ):
        hdrs = {"API-Version": "2026-04-17", **tenant_hdr, **extra_hdr}
        if method == "GET":
            st_code, err_b = other_buyer.get(
                f"/api/v1/acp/checkout_sessions/{session_id}{suffix}", headers=hdrs
            )
        else:
            st_code, err_b = other_buyer.post(
                f"/api/v1/acp/checkout_sessions/{session_id}{suffix}",
                json_body={"items": [{"variant_id": "var_01", "quantity": 1}]},
                headers=hdrs,
            )
        assert st_code == 403
        assert err_b["error"]["code"] in (
            "PRINCIPAL_IMPERSONATION_DENIED",
            "AGENT_IMPERSONATION_DENIED",
        )


def test_bug05_dpop_metrics_and_sbom_single_authentication() -> None:
    """BUG-05: DPoP-bound admin token succeeds once on /metrics and /security/sbom without double-auth replay."""
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key()
    jwk_dict = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(pub))
    jwk_dict["kid"] = "k1"
    jwk_dict["alg"] = "ES256"

    dpop_priv = ec.generate_private_key(ec.SECP256R1())
    dpop_jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(dpop_priv.public_key()))
    jkt = compute_jwk_thumbprint(dpop_jwk)

    issuer = "https://auth.agentpay.local"
    audience = "agentpay"
    jwks_cache = JwksCache(
        issuers=[IssuerConfig(issuer=issuer, audience=audience, tenant_claim="tenant_id")]
    )
    now_dt = datetime.now(UTC)
    jwks_cache.load_keys(issuer, [jwk_dict], now=now_dt)

    dpop_validator = DpopValidator(
        replay_repo=InMemoryDpopReplayRepository(),
        public_base_url="https://api.agentpay.local",
    )
    validator = JwtTokenValidator(
        jwks_cache=jwks_cache,
        dpop_validator=dpop_validator,
        environment="development",
        default_audience=audience,
        dpop_required=True,
    )

    agent_repo = InMemoryAgentRepository()
    agent_repo.save(
        "tenant_01",
        Agent(
            agent_id="agent_obs_01",
            tenant_id="tenant_01",
            principal_id="usr_admin",
            issuer=issuer,
            capabilities=("admin",),
            scopes=("admin", "operator"),
            created_at=now_dt,
            expires_at=now_dt + timedelta(days=1),
            status=AgentStatus.ACTIVE,
        ),
    )
    orch = MagicMock()
    orch._agent_repo = agent_repo

    app = AgentPayApiApp(
        orchestrator=orch,
        credential_repo=InMemoryCredentialRepository(),
        idempotency_store=InMemoryIdempotencyStore(),
        token_validator=validator,
        require_observability_auth=False,
    )

    now_ts = int(now_dt.timestamp())
    access_token = jwt.encode(
        {
            "iss": issuer,
            "aud": audience,
            "sub": "usr_admin",
            "tenant_id": "tenant_01",
            "agent_id": "agent_obs_01",
            "scope": "admin operator",
            "iat": now_ts - 5,
            "nbf": now_ts - 5,
            "exp": now_ts + 300,
            "cnf": {"jkt": jkt},
        },
        priv,
        algorithm="ES256",
        headers={"kid": "k1", "alg": "ES256"},
    )

    for endpoint in ("/api/v1/metrics", "/api/v1/security/sbom"):
        proof = jwt.encode(
            {
                "htm": "GET",
                "htu": f"https://api.agentpay.local{endpoint}",
                "iat": now_ts,
                "jti": f"jti_{endpoint}_{now_ts}",
                "ath": compute_ath(access_token),
            },
            dpop_priv,
            algorithm="ES256",
            headers={"typ": "dpop+jwt", "alg": "ES256", "jwk": dpop_jwk},
        )
        # First call passes (previously failed with 401 due to double _authenticate_request!)
        resp = app.handle_request(
            "GET",
            endpoint,
            {"Authorization": f"DPoP {access_token}", "DPoP": proof},
        )
        assert resp.status_code == 200

        # Replaying the same DPoP proof fails closed
        replay_resp = app.handle_request(
            "GET",
            endpoint,
            {"Authorization": f"DPoP {access_token}", "DPoP": proof},
        )
        assert replay_resp.status_code == 401


def test_g08_secret_provider_get_rotating_wired_in_webhook_handlers(tmp_path: Any) -> None:
    """G-08: AgentPayApiApp uses SecretProvider.get_rotating() for rotating webhook secrets."""
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "STRIPE_WEBHOOK_SECRET").write_text("whsec_new_secret_123\n", encoding="utf-8")
    (secrets_dir / "STRIPE_WEBHOOK_SECRET_PREVIOUS").write_text(
        "whsec_old_secret_456\n", encoding="utf-8"
    )
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    (secrets_dir / "STRIPE_WEBHOOK_SECRET_PREVIOUS_VALID_UNTIL").write_text(
        f"{future}\n", encoding="utf-8"
    )

    provider = FileMountSecretProvider(secrets_dir=secrets_dir, enforce_permissions=False)
    app = create_app(AppConfig(environment=Environment.LOCAL), secret_provider=provider)

    ts = int(time.time())
    payload = {
        "id": "evt_rot_01",
        "type": "payment_intent.succeeded",
        "data": {"object": {"id": "pi_unmapped_rot", "amount": 500, "currency": "usd"}},
    }
    raw = json.dumps(payload).encode("utf-8")
    # Signed with the PREVIOUS secret within validity window
    old_sig = hmac.new(b"whsec_old_secret_456", f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    resp = app.handle_request(
        "POST",
        "/api/v1/webhooks/stripe",
        {"Content-Type": "application/json", "Stripe-Signature": f"t={ts},v1={old_sig}"},
        payload,
        raw_body=raw,
    )
    # Signature accepted (202 QUARANTINED for unmapped, not 401 INVALID_WEBHOOK_SIGNATURE)
    assert resp.status_code == 202


def test_bug07_readiness_alembic_head_and_sandbox_providers() -> None:
    """BUG-07: ReadinessService locates repo-root alembic.ini and checks all provider enum values."""
    head = _get_alembic_head()
    assert head is not None

    cfg_rzp_sb = AppConfig(
        environment=Environment.SANDBOX,
        payment_provider=PaymentProviderType.RAZORPAY_SANDBOX,
        database_url="sqlite:///:memory:",
        seed_demo_data=False,
        razorpay_key_id="rzp_test_valid1234",
        razorpay_key_secret="rzp_sec_valid_32_bytes_secret_val",
        razorpay_webhook_secret="whsec_rzp_32bytes_secret_value_1",
        stripe_webhook_secret="whsec_str_32bytes_secret_value_2",
        x402_signing_secret="x402_sandbox_signing_secret_32_bytes!",
    )
    svc = ReadinessService(config=cfg_rzp_sb)
    assert svc._check_payment_provider().healthy is True

    cfg_stripe_tm = AppConfig(
        environment=Environment.SANDBOX,
        payment_provider=PaymentProviderType.STRIPE_TEST_MODE,
        database_url="sqlite:///:memory:",
        seed_demo_data=False,
        stripe_api_key="sk_test_valid_key_1234567890abcdef",
        razorpay_webhook_secret="whsec_rzp_32bytes_secret_value_1",
        stripe_webhook_secret="whsec_str_32bytes_secret_value_2",
        x402_signing_secret="x402_sandbox_signing_secret_32_bytes!",
    )
    assert ReadinessService(config=cfg_stripe_tm)._check_payment_provider().healthy is True


def test_bug08_acp_session_model_normalizes_naive_sqlite_datetimes() -> None:
    """BUG-08: AcpCheckoutSessionModel.to_domain() normalizes naive datetimes to UTC."""
    naive_now = datetime(2026, 11, 25, 12, 0, 0, tzinfo=UTC).replace(tzinfo=None)
    model = AcpCheckoutSessionModel(
        tenant_id="tenant_01",
        session_id="cs_naive_01",
        cart_id="cart_01",
        status=AcpSessionStatus.OPEN.value,
        api_version="2026-04-17",
        created_at=naive_now,
        updated_at=naive_now,
        expires_at=naive_now + timedelta(hours=1),
    )
    domain_obj: AcpCheckoutSession = model.to_domain()
    assert domain_obj.created_at.tzinfo == UTC
    assert domain_obj.updated_at.tzinfo == UTC
    assert domain_obj.expires_at.tzinfo == UTC
    assert isinstance(domain_obj.is_expired(), bool)


def test_bug09_razorpay_sandbox_attempt_to_provider_id_mapping() -> None:
    """BUG-09: RazorpaySandboxProvider maps internal attempt_id to provider order/payment IDs."""
    called_urls: list[str] = []
    capture_completed = False

    def mock_transport(req: Any) -> tuple[int, bytes, dict[str, str]]:
        nonlocal capture_completed
        called_urls.append(f"{req.get_method()} {req.full_url}")
        if req.get_method() == "POST" and req.full_url.endswith("/orders"):
            return (
                201,
                json.dumps(
                    {
                        "id": "order_RzpBug09",
                        "amount": 15000,
                        "currency": "INR",
                        "status": "created",
                        "notes": {
                            "tenant_id": "tenant_01",
                            "intent_id": "int_09",
                            "idempotency_key": "idem_09",
                        },
                    }
                ).encode("utf-8"),
                {},
            )
        if req.get_method() == "GET" and req.full_url.endswith("/orders/order_RzpBug09"):
            return (
                200,
                json.dumps(
                    {
                        "id": "order_RzpBug09",
                        "amount": 15000,
                        "currency": "INR",
                        "status": "created",
                        "notes": {
                            "tenant_id": "tenant_01",
                            "intent_id": "int_09",
                            "idempotency_key": "idem_09",
                        },
                    }
                ).encode("utf-8"),
                {},
            )
        if req.get_method() == "GET" and req.full_url.endswith("/orders/order_RzpBug09/payments"):
            return (
                200,
                json.dumps(
                    {
                        "items": [
                            {
                                "id": "pay_RealRzp09",
                                "order_id": "order_RzpBug09",
                                "status": "authorized",
                                "amount": 15000,
                                "currency": "INR",
                                "notes": {"tenant_id": "tenant_01"},
                            }
                        ]
                    }
                ).encode("utf-8"),
                {},
            )
        if req.get_method() == "GET" and req.full_url.endswith("/payments/pay_RealRzp09"):
            return (
                200,
                json.dumps(
                    {
                        "id": "pay_RealRzp09",
                        "order_id": "order_RzpBug09",
                        "amount": 15000,
                        "currency": "INR",
                        "status": "captured" if capture_completed else "authorized",
                        "notes": {
                            "tenant_id": "tenant_01",
                            "intent_id": "int_09",
                            "idempotency_key": "idem_09",
                        },
                    }
                ).encode("utf-8"),
                {},
            )
        if req.get_method() == "POST" and req.full_url.endswith("/payments/pay_RealRzp09/capture"):
            capture_completed = True
            return (
                200,
                json.dumps(
                    {
                        "id": "pay_RealRzp09",
                        "amount": 15000,
                        "currency": "INR",
                        "status": "captured",
                    }
                ).encode("utf-8"),
                {},
            )
        return 404, b"{}", {}

    provider = RazorpaySandboxProvider(
        key_id="rzp_test_real12345",
        key_secret="sec_real_secret_123456",
        transport=mock_transport,
        auto_capture=False,
    )
    attempt = provider.create_payment("tenant_01", "int_09", Money(15000, "INR"), "idem_09")
    assert attempt.provider_payment_id == "order_RzpBug09"

    fetched = provider.get_payment("tenant_01", attempt.attempt_id)
    assert fetched.provider_payment_id == "order_RzpBug09"

    captured = provider.capture_payment("tenant_01", attempt.attempt_id)
    assert captured.status == PaymentStatus.CAPTURED
    assert any(u.endswith("/orders/order_RzpBug09") for u in called_urls)
    assert any(u.endswith("/payments/pay_RealRzp09/capture") for u in called_urls)


def test_bug10_stripe_verifier_uses_amount_refunded_for_charge_refunded() -> None:
    """BUG-10: StripeWebhookVerifier reports amount_refunded on partial charge.refunded events."""
    secret = "whsec_bug10_test"
    verifier = StripeWebhookVerifier(secret=secret)
    now = int(time.time())
    payload = {
        "id": "evt_bug10_partial",
        "type": "charge.refunded",
        "created": now,
        "data": {
            "object": {
                "id": "ch_bug10",
                "payment_intent": "pi_bug10",
                "amount": 5000,
                "amount_refunded": 1200,
                "currency": "usd",
            }
        },
    }
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), f"{now}.".encode() + raw, hashlib.sha256).hexdigest()
    verified = verifier.verify({"stripe-signature": f"t={now},v1={sig}"}, raw)
    assert verified.canonical_event_type == "payment.refunded"
    assert verified.amount_minor == 1200


def test_bug11_dpop_operational_error_otlp_events_and_mapping_empty_tx() -> None:
    """BUG-11: DPoP OperationalError raises DependencyUnavailableError; mapping ignores empty tx id."""
    failing_sm = MagicMock()
    failing_sm.side_effect = OperationalError("db down", {}, Exception("conn refused"))
    dpop_repo = SqlAlchemyDpopReplayRepository(failing_sm)
    with pytest.raises(DependencyUnavailableError):
        dpop_repo.record_jti("tenant_01", "h" * 64, datetime.now(UTC) + timedelta(seconds=60))

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    sm = sessionmaker(bind=engine)
    mapping_repo = SqlAlchemyProviderTransactionMappingRepository(sm)
    assert mapping_repo.find_all_by_provider_transaction("stripe", "   ") == []

    # BUG-11c: OtlpSpanExporterWrapper exports redacted events=clean_events
    captured: list[dict[str, Any]] = []

    def fake_readable_span(**kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs)
        return kwargs

    wrapper = object.__new__(otlp_export.OtlpSpanExporterWrapper)
    wrapper._processor = MagicMock()
    span = Span(name="checkout", trace_id="a" * 32, span_id="b" * 16)
    span.add_event("payment_attempt", {"api_key": "sk_live_secret_value"})
    with (
        patch.object(otlp_export, "HAS_OTEL", True),
        patch.object(otlp_export, "ReadableSpan", side_effect=fake_readable_span, create=True),
        patch.object(otlp_export, "SpanContext", side_effect=lambda **kw: kw, create=True),
        patch.object(otlp_export, "TraceFlags", MagicMock(SAMPLED=1), create=True),
        patch.object(otlp_export, "TraceState", return_value={}, create=True),
    ):
        wrapper.on_span_finished(span)
    assert len(captured) == 1
    assert len(captured[0]["events"]) == 1
    ev = captured[0]["events"][0]
    ev_attrs = ev["attributes"] if isinstance(ev, dict) else ev.attributes
    assert ev_attrs["api_key"] != "sk_live_secret_value"
    assert "[REDACTED" in str(ev_attrs["api_key"])


def test_bug12_sdk_client_timeout_and_non_json_error_handling() -> None:
    """BUG-12: SDK client sends explicit timeout and safely handles non-JSON HTTPError bodies."""
    from agentpay_sdk.client import AgentPay, AgentPayClientError

    client = AgentPay(base_url="http://127.0.0.1:9999", timeout=7.5)
    http_err = urllib.error.HTTPError(
        "http://127.0.0.1:9999/agent/catalog",
        504,
        "Gateway Timeout",
        hdrs={},  # type: ignore[arg-type]
        fp=None,
    )
    with (
        patch("urllib.request.urlopen", side_effect=http_err) as mock_open,
        pytest.raises(AgentPayClientError) as exc_info,
    ):
        client.catalog.list_products(query="laptop")
    assert mock_open.call_args.kwargs.get("timeout") == 7.5
    assert exc_info.value.status_code == 504
    assert exc_info.value.code == "HTTP_ERROR"
