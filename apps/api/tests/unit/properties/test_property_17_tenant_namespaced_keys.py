"""Property 17: Shared-state keys are tenant-namespaced.

# Feature: production-readiness-gap-closure, Property 17: Shared-state keys are tenant-namespaced
Validates: Requirements 1.4, 13.2
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from agentpay.infrastructure.database.base import Base
from agentpay.infrastructure.database.models.rate_limit import RateLimitBucketModel  # noqa: F401
from agentpay.infrastructure.database.repositories.rate_limit_repository import (
    SqlAlchemyRateLimiter,
    build_tenant_rate_limit_key,
)
from properties.strategies import distinct_tenant_pairs


@given(
    tenant_pair=distinct_tenant_pairs(),
    scope_key=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyz0123456789:%/._-", min_size=1, max_size=20
    ),
)
@settings(max_examples=100, deadline=None)
def test_property_17_shared_state_keys_tenant_namespaced(
    tenant_pair: tuple[str, str],
    scope_key: str,
) -> None:
    # Feature: production-readiness-gap-closure, Property 17: Shared-state keys are tenant-namespaced
    tenant_a, tenant_b = tenant_pair

    key_a = build_tenant_rate_limit_key(tenant_a, scope_key)
    key_b = build_tenant_rate_limit_key(tenant_b, scope_key)

    # 1. Distinct keys across distinct tenants even with separator characters
    assert key_a != key_b
    assert key_a.startswith(f"tenant:{len(tenant_a)}.")
    assert key_b.startswith(f"tenant:{len(tenant_b)}.")

    # 2. Database isolation: exhausting tenant A does not affect tenant B
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory: sessionmaker[Session] = sessionmaker(bind=engine)

    limiter = SqlAlchemyRateLimiter(session_factory=session_factory)
    capacity = 5

    # Exhaust tenant A's bucket
    for _ in range(capacity):
        res = limiter.check_rate_limit(key_a, cost=1, capacity=capacity, refill_rate_per_sec=0.0)
        assert res.allowed is True

    # Next check on tenant A must be denied
    denied_a = limiter.check_rate_limit(key_a, cost=1, capacity=capacity, refill_rate_per_sec=0.0)
    assert denied_a.allowed is False

    # Tenant B's bucket must be completely unaffected and permitted
    res_b = limiter.check_rate_limit(key_b, cost=1, capacity=capacity, refill_rate_per_sec=0.0)
    assert res_b.allowed is True
    assert res_b.remaining == capacity - 1
