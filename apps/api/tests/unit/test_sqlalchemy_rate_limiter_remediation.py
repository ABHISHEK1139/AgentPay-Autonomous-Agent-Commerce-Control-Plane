"""Tests verifying remediation of Challenger G2.4 defects in SqlAlchemyRateLimiter & ReadinessService.

Defects Remediated:
1. ReadinessService attribute mismatch (_session_factory vs session_factory)
2. SqlAlchemyRateLimiter initial key insertion race condition (IntegrityError)
3. SqlAlchemyRateLimiter SQLite concurrency serialization (no token inflation)
4. Information leakage defense in DependencyUnavailableError handling (no DB host/IP/traceback leakage)
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from agentpay.adapters.in_memory.identity_repository import InMemoryCredentialRepository
from agentpay.adapters.in_memory.payment_repository import InMemoryIdempotencyStore
from agentpay.api.app import AgentPayApiApp
from agentpay.application.services.readiness_service import ReadinessService
from agentpay.config.config import AppConfig, Environment, PaymentProviderType
from agentpay.domain.identity import Credential, CredentialStatus, CredentialType
from agentpay.infrastructure.database.base import Base
from agentpay.infrastructure.database.models.rate_limit import RateLimitBucketModel
from agentpay.infrastructure.database.repositories.rate_limit_repository import (
    SqlAlchemyRateLimiter,
)


def _setup_sqlite_db() -> sessionmaker[Any]:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def test_readiness_service_production_attributes_and_health() -> None:
    """ReadinessService accepts SqlAlchemyRateLimiter via session_factory or _session_factory and passes in prod."""
    sm = _setup_sqlite_db()
    limiter = SqlAlchemyRateLimiter(sm)

    # 1. Attribute presence
    assert hasattr(limiter, "session_factory")
    assert hasattr(limiter, "_session_factory")
    assert limiter.session_factory is limiter._session_factory

    # 2. Production readiness check with valid rate_limit_buckets table
    prod_config = AppConfig(
        environment=Environment.PRODUCTION,
        payment_provider=PaymentProviderType.RAZORPAY,
        seed_demo_data=False,
        razorpay_key_id="rzp_live_realKey123",
        razorpay_key_secret="liveSecret_realValue456",
        razorpay_webhook_secret="rzp_webhook_secret_distinct_1",
        stripe_webhook_secret="stripe_webhook_secret_distinct_2",
        generic_webhook_secret="generic_webhook_secret_distinct_3",
        x402_signing_secret="x402_prod_signing_secret_32_bytes_val!",
        database_url="sqlite:///:memory:",
    )
    assert prod_config.is_production_like is True

    svc = ReadinessService(config=prod_config, rate_limiter=limiter, session_factory=sm)
    shared_check = svc._check_shared_state()
    assert shared_check.healthy is True

    # 3. Production readiness failure when table is unreachable
    empty_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    # Do NOT create rate_limit_buckets table
    empty_sm = sessionmaker(bind=empty_engine)
    failing_limiter = SqlAlchemyRateLimiter(empty_sm)

    failing_svc = ReadinessService(
        config=prod_config, rate_limiter=failing_limiter, session_factory=empty_sm
    )
    failing_shared_check = failing_svc._check_shared_state()
    assert failing_shared_check.healthy is False
    assert failing_shared_check.error_message == "Shared state rate limit table unreachable"

    report = failing_svc.check_readiness()
    assert report.ready is False
    assert "shared_state" in report.failed_checks


def test_initial_key_insertion_race_concurrency() -> None:
    """Concurrent requests racing on an uninitialized key do not raise IntegrityError."""
    sm = _setup_sqlite_db()
    limiter = SqlAlchemyRateLimiter(sm)

    key = "tenant:10.test_tenant:agent:new_agent:initial_race"
    num_threads = 20
    barrier = threading.Barrier(num_threads)
    allowed_count = 0
    denied_count = 0
    errors: list[Exception] = []
    lock = threading.Lock()

    def _worker() -> None:
        nonlocal allowed_count, denied_count
        barrier.wait()
        try:
            res = limiter.check_rate_limit(
                key=key,
                cost=1,
                capacity=10,
                refill_rate_per_sec=0.0,
            )
            with lock:
                if res.allowed:
                    allowed_count += 1
                else:
                    denied_count += 1
        except Exception as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(errors) == 0, f"Encountered unexpected errors during initial insert race: {errors}"
    assert allowed_count == 10
    assert denied_count == 10


def test_sqlite_concurrency_no_token_inflation() -> None:
    """50 concurrent threads against capacity=20 on SQLite allow exactly 20 and prevent token inflation."""
    sm = _setup_sqlite_db()
    now_fixed = datetime(2026, 11, 23, 12, 0, 0, tzinfo=UTC)
    limiter = SqlAlchemyRateLimiter(sm, time_func=lambda: now_fixed)

    key = "tenant:10.test_tenant:agent:worker:token_inflation_test"
    num_threads = 50
    capacity = 20
    barrier = threading.Barrier(num_threads)

    allowed_count = 0
    denied_count = 0
    lock = threading.Lock()

    def _worker() -> None:
        nonlocal allowed_count, denied_count
        barrier.wait()
        res = limiter.check_rate_limit(
            key=key,
            cost=1,
            capacity=capacity,
            refill_rate_per_sec=0.0,
        )
        with lock:
            if res.allowed:
                allowed_count += 1
            else:
                denied_count += 1

    threads = [threading.Thread(target=_worker) for _ in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert allowed_count == 20, f"Expected exactly 20 allowed, got {allowed_count}"
    assert denied_count == 30, f"Expected 30 denied, got {denied_count}"

    # Verify bucket in database has 0 remaining tokens
    with sm() as session:
        bucket = session.query(RateLimitBucketModel).filter_by(bucket_key=key).one()
        assert bucket.tokens_milli == 0


def test_information_leakage_defense_in_api_responses() -> None:
    """When a shared store outage occurs with internal host/IP details, client responses never leak them."""
    sensitive_db_err = (
        "could not connect to server: Connection refused\n"
        "Is the server running on host 'postgres.internal' (10.0.0.5) and accepting\n"
        "TCP/IP connections on port 5432?\n"
        "password authentication failed for user 'super_admin_secret'"
    )

    failing_sm = MagicMock()
    failing_sm.side_effect = OperationalError(
        sensitive_db_err,
        {},
        Exception("DB connection failure"),
    )

    limiter = SqlAlchemyRateLimiter(session_factory=failing_sm)

    credential_repo = InMemoryCredentialRepository()
    raw_secret = "secret_info_leak_key"
    secret_hash = Credential.hash_secret(raw_secret)
    credential_repo.save(
        "tenant_01",
        Credential(
            credential_id="cred_leak_test",
            tenant_id="tenant_01",
            principal_id="user_01",
            credential_type=CredentialType.API_KEY,
            secret_hash=secret_hash,
            scopes=("agent:read", "agent:act", "commerce:buy", "commerce:write", "commerce:read"),
            status=CredentialStatus.ACTIVE,
            expires_at=datetime(2030, 1, 1, tzinfo=UTC),
        ),
    )

    app = AgentPayApiApp(
        orchestrator=MagicMock(),
        credential_repo=credential_repo,
        rate_limiter=limiter,
        idempotency_store=InMemoryIdempotencyStore(),
    )

    req_headers = {
        "authorization": f"Bearer {raw_secret}",
        "x-tenant-id": "tenant_01",
        "content-type": "application/json",
    }

    # Execute mutating financial request
    status_code, body = app.handle_request(
        "POST",
        "/agent/checkout",
        headers=req_headers,
        body={"cart_id": "cart_test", "amount_minor": 1000},
    )

    assert status_code == 503
    assert body.get("error", {}).get("code") == "DEPENDENCY_UNAVAILABLE"
    error_msg = body.get("error", {}).get("message", "")
    assert error_msg == "Shared rate limiter store is currently unavailable"

    # Verify no sensitive leaks exist anywhere in the serialized payload
    body_str = json.dumps(body)
    forbidden_tokens = ["10.0.0.5", "5432", "postgres.internal", "super_admin_secret", "password"]
    for token in forbidden_tokens:
        assert token not in body_str, f"Found leaked token '{token}' in response: {body_str}"
