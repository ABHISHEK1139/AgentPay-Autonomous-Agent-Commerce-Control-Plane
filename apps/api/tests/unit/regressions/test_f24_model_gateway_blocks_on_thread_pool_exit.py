"""Regression reproduction for Finding F-24 (Task 12.1).

Validates: Requirements 2.2, 2.3, 17.2, 27.4.
Issue: ModelGateway.evaluate waits on ThreadPoolExecutor shutdown, causing timeouts to block.
"""

from __future__ import annotations

import time

from agentpay.adapters.model_gateway.model_gateway import ModelGateway
from agentpay.domain.decision import Decision, DecisionContext, DecisionRecommendation, RiskLevel


class HangingModelProvider:
    """Mock provider that blocks for 0.8s before returning."""

    def evaluate(self, context: DecisionContext) -> Decision:
        time.sleep(0.8)
        return Decision("dec_hang", DecisionRecommendation.ALLOW, RiskLevel.LOW, 0.9)


def test_f24_gateway_timeout_does_not_block_on_shutdown() -> None:
    """F-24: ModelGateway.evaluate must return promptly on timeout (<0.35s) without waiting for thread exit."""
    gateway = ModelGateway(provider=HangingModelProvider(), timeout_seconds=0.1)
    context = DecisionContext(action_id="act_f24", tenant_id="tenant_01", agent_id="agent_01")

    start = time.perf_counter()
    decision = gateway.evaluate(context)
    elapsed = time.perf_counter() - start

    # UNMODIFIED: blocks for ~0.8s waiting for ThreadPoolExecutor.__exit__ to join the sleeping thread
    # FIXED: returns in <0.35s with MODEL_TIMEOUT fallback
    assert elapsed < 0.35, (
        f"Gateway evaluate blocked for {elapsed:.2f}s on timeout (expected <0.35s)"
    )
    factor_codes = [f.code for f in decision.factors]
    assert "MODEL_TIMEOUT" in factor_codes
