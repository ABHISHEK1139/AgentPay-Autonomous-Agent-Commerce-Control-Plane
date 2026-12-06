"""F-40: daily spend must survive restarts and be shared by every database-backed replica."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agentpay.api.factory import create_app
from agentpay.domain.money import Money
from agentpay.domain.policy import PolicyDecision, SpendingLimits


def test_daily_spend_is_shared_and_durable_across_replicas(tmp_path: Path) -> None:
    db_url = f"sqlite:///{tmp_path / 'f40_shared_spend.db'}"
    app_a = create_app(database_url=db_url, seed_demo_data=True)
    app_b = create_app(database_url=db_url, seed_demo_data=False)

    limits = SpendingLimits(daily_minor=100000)
    policy_a, combined_a = app_a.orchestrator._check_and_allocate_daily_spend(
        "tenant_01", "agent_01", Money(60000, "INR"), limits
    )
    assert policy_a.decision is PolicyDecision.ALLOW
    assert combined_a.decision is PolicyDecision.ALLOW

    policy_b, combined_b = app_b.orchestrator._check_and_allocate_daily_spend(
        "tenant_01", "agent_01", Money(50000, "INR"), limits
    )
    assert policy_b.decision is PolicyDecision.DENY, (
        "replica B received an independent daily allowance instead of the shared balance"
    )
    assert combined_b.decision is PolicyDecision.DENY

    restarted_app = create_app(database_url=db_url, seed_demo_data=False)
    assert restarted_app.orchestrator._get_spent_today_minor("tenant_01", "agent_01") == 60000

    isolated_policy, _ = restarted_app.orchestrator._check_and_allocate_daily_spend(
        "tenant_02", "agent_01", Money(60000, "INR"), limits
    )
    assert isolated_policy.decision is PolicyDecision.ALLOW


def test_daily_spend_concurrent_replicas_cannot_overspend(tmp_path: Path) -> None:
    db_url = f"sqlite:///{tmp_path / 'f40_concurrent_spend.db'}"
    apps = [
        create_app(database_url=db_url, seed_demo_data=True),
        create_app(database_url=db_url, seed_demo_data=False),
    ]
    limits = SpendingLimits(daily_minor=100000)

    def attempt(index: int) -> PolicyDecision:
        _, result = apps[index % 2].orchestrator._check_and_allocate_daily_spend(
            "tenant_01", "agent_01", Money(10000, "INR"), limits
        )
        return result.decision

    with ThreadPoolExecutor(max_workers=20) as pool:
        decisions = list(pool.map(attempt, range(20)))

    assert decisions.count(PolicyDecision.ALLOW) == 10
    assert decisions.count(PolicyDecision.DENY) == 10
    assert apps[0].orchestrator._get_spent_today_minor("tenant_01", "agent_01") == 100000
