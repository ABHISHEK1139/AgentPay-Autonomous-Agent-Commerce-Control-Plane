"""Property 1: Advisory decisions never loosen policy (Requirements 1.1, 17.4, 17.5, 27.3).

Feature: combine_with_advisory pure function in agentpay.domain.policy.

Invariant: AI sits below the authorization boundary (§2, §18, §134). Advisory recommendations
can tighten policy (e.g. ALLOW -> REVIEW or ALLOW -> DENY), but can NEVER loosen policy
(e.g. DENY -> ALLOW or REVIEW -> ALLOW is strictly impossible).
"""

from __future__ import annotations

import uuid

from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.domain.decision import (
    Decision,
    DecisionFactor,
    DecisionRecommendation,
    RiskLevel,
)
from agentpay.domain.policy import (
    PolicyDecision,
    PolicyEvaluationResult,
    PolicyReason,
    combine_with_advisory,
    decision_severity,
)


@st.composite
def policy_evaluation_results(draw: st.DrawFn) -> PolicyEvaluationResult:
    decision = draw(st.sampled_from(list(PolicyDecision)))
    policy_version = draw(st.sampled_from(["spending-policy-v1", "spending-policy-v2"]))
    reasons_count = draw(st.integers(min_value=0, max_value=3))
    reasons = tuple(
        PolicyReason(code=f"REASON_{i}", message=f"Policy reason {i}") for i in range(reasons_count)
    )
    return PolicyEvaluationResult(
        decision=decision,
        policy_version=policy_version,
        reasons=reasons,
    )


@st.composite
def decisions_strategy(draw: st.DrawFn) -> Decision:
    fallback = draw(st.booleans())
    if fallback:
        # Fallback cannot have ALLOW recommendation per invariant
        rec = draw(
            st.sampled_from(
                [
                    DecisionRecommendation.REVIEW,
                    DecisionRecommendation.ESCALATE,
                    DecisionRecommendation.DENY,
                ]
            )
        )
    else:
        rec = draw(st.sampled_from(list(DecisionRecommendation)))

    risk = draw(st.sampled_from(list(RiskLevel)))
    confidence = draw(st.floats(min_value=0.0, max_value=1.0))
    factors = (DecisionFactor(code="FACTOR_A", description="Factor description", weight=1.0),)
    return Decision(
        decision_id=f"dec_{uuid.uuid4().hex[:16]}",
        recommendation=rec,
        risk_level=risk,
        confidence=confidence,
        factors=factors,
        model_provider="advisory_engine",
        model_version="v1",
        fallback=fallback,
    )


@given(
    policy=policy_evaluation_results(),
    advisory=st.one_of(st.none(), decisions_strategy()),
)
@settings(max_examples=150)
def test_property_01_advisory_never_loosens_policy(
    policy: PolicyEvaluationResult,
    advisory: Decision | None,
) -> None:
    """Property 1: combine_with_advisory is strictly monotonic with respect to decision severity."""
    combined = combine_with_advisory(policy, advisory)

    # 1. Monotonicity: severity can only increase or remain equal, never decrease
    assert decision_severity(combined.decision) >= decision_severity(policy.decision)

    # 2. Policy version is preserved
    assert combined.policy_version == policy.policy_version

    # 3. If advisory is None, policy is unchanged
    if advisory is None:
        assert combined == policy
        return

    # 4. If policy was DENY, it must remain DENY regardless of advisory
    if policy.decision is PolicyDecision.DENY:
        assert combined.decision is PolicyDecision.DENY

    # 5. If policy was REVIEW, it cannot become ALLOW
    if policy.decision is PolicyDecision.REVIEW:
        assert combined.decision in (PolicyDecision.REVIEW, PolicyDecision.DENY)

    # 6. If advisory was ALLOW (and not fallback), policy is unchanged
    if not advisory.fallback and advisory.recommendation is DecisionRecommendation.ALLOW:
        assert combined == policy

    # 7. If advisory was DENY, combined decision must be DENY
    if advisory.recommendation is DecisionRecommendation.DENY:
        assert combined.decision is PolicyDecision.DENY

    # 8. If advisory is fallback, policy ALLOW must tighten to at least REVIEW
    if advisory.fallback and policy.decision is PolicyDecision.ALLOW:
        assert combined.decision in (PolicyDecision.REVIEW, PolicyDecision.DENY)
        assert any(r.code == "ADVISORY_FALLBACK" for r in combined.reasons)
