# ADR-0015: JEV Decision Engine and Advisory Combination

## Status

Accepted (2026-11-25, confirmed via Sentinel). Originally proposed under spec `production-readiness-gap-closure` (task 2.8, Requirements 1.6, 17.1, and 17.6). Implemented and verified via `combine_with_advisory` (`apps/api/src/agentpay/domain/policy.py`) and `JEVDecisionEngine` (`apps/api/src/agentpay/adapters/decision/jev_decision_engine.py`).

There is no JEV specification, SDK, or endpoint in this repository, and none was found or assumed
for this ADR. The JEV request and response schemas below are **AgentPay's proposal**, verified
hermetically via mocked HTTP transports while live external JEV access remains an open escalation
(`ESC-04`, Requirement 17.6).

## Context

Blueprint §2.2, §18, §28, and §134 put AI below the authorization boundary: JEV and LLMs may
recommend, the deterministic policy engine decides. Requirement 1.1 restates this. Requirement 17
asks for a real JEV adapter behind the existing `DecisionEngine` interface, a fail-closed fallback,
and a guarantee that the final decision is never less restrictive than policy alone (17.4, 17.5).

Current state, from code reading:

- **Port.** `DecisionEngine` (`apps/api/src/agentpay/application/ports/approval_port.py`, ~56–62)
  has one synchronous method, `evaluate(context: DecisionContext) -> Decision`. `ModelProvider`
  (`adapters/model_gateway/model_gateway.py`, ~36–38) has the same signature, so any
  `DecisionEngine` can also sit inside `ModelGateway` as its provider.
- **Advisory types** (`apps/api/src/agentpay/domain/decision.py`). `DecisionRecommendation` is
  `ALLOW`, `REVIEW`, `DENY`, `ESCALATE` (~27–38). `RiskLevel` is `LOW`, `MEDIUM`, `HIGH`,
  `CRITICAL` (~18–24). `Decision` (~91–135) carries `recommendation`, `risk_level`, `confidence`
  in [0, 1], `factors`, `model_provider`, `model_version`, and optional `prompt_version`,
  `tool_policy_version`, and `policy_version`. It has **no fallback flag**. Fallbacks are
  recognisable today only by `confidence=0.0` and a provider name such as
  `model_gateway_fallback`. `DecisionContext` (~64–88) holds `action_id`, `tenant_id`,
  `agent_id`, optional `amount` (`Money`), `merchant_id`, and `category`. It holds no principal
  and no free text.
- **Policy types** (`apps/api/src/agentpay/domain/policy.py`). `PolicyDecision` is `ALLOW`,
  `DENY`, `REVIEW`, `NEEDS_INFORMATION` (~11–17). A severity ranking already exists,
  `_DECISION_SEVERITY` (~21–26): `ALLOW` 0, `REVIEW` 1, `NEEDS_INFORMATION` 2, `DENY` 3, exposed
  as `decision_severity()` (~29–30). `SpendingPolicyEngine.evaluate` (~130–186) and
  `PolicyEvaluationResult.most_restrictive` (~78–90) both use it. `SpendingPolicyEngine` never
  returns `NEEDS_INFORMATION`.
- **No combination exists.** In `PurchaseOrchestrator.execute_purchase`
  (`apps/api/src/agentpay/application/use_cases/purchase_flow.py`), step 5 (~957–993) calls the
  engine and writes a `JEV_EVALUATED` audit event, and step 6 (~995–1048) runs policy. The
  branches that follow test only `policy_result.decision` (~1034 for `DENY`, ~1050 for `REVIEW`).
  The advisory result is carried along as `decision_summary` and is never read for the decision.
  The cart path is the same: `_evaluate_cart_decision` (~2670–2711) is called at ~2477, and the
  branches after `_check_and_allocate_daily_spend` (~2501) test policy only. So today an advisory
  `DENY`, including the `ModelGateway` prompt-injection guardian's `DENY/CRITICAL`
  (`model_gateway.py`, ~470–490), changes nothing. The design's phrase "replace the existing
  combination logic" (design C12) has nothing to replace; the function is new.
- **Engine exceptions fail open to policy.** Both call sites catch every exception, log it, and
  continue with `decision_summary = None` (~985–993, ~2706–2711). The test
  `test_vector_05_policy_bypass_advisory_ai_override_and_provider_failure`
  (`apps/api/tests/unit/test_adversarial_threat_harness.py`, ~298–370) asserts that a
  `TimeoutError` from the engine still yields `COMPLETED` and `ALLOW` for a policy-allowed amount.
- **Execution is the fall-through branch.** After the `DENY` and `REVIEW` branches, any other
  decision reaches step 8, "Execution Pipeline (PolicyDecision.ALLOW)" (~1078). A
  `NEEDS_INFORMATION` result would execute. It is unreachable today only because no policy path
  produces it.
- **Spend is allocated before any combination could happen.** `_check_and_allocate_daily_spend`
  (~243–266) adds the amount to the daily ledger inside its lock when policy returns `ALLOW`.
- **Existing fallback rules.** `ModelGateway.__init__` refuses an `ALLOW` fallback and substitutes
  `REVIEW` (~392–395). `_create_fallback_decision` (~441–464) and
  `OpenAiCompatibleModelProvider._fallback_decision`
  (`adapters/model_gateway/openai_compatible_provider.py`, ~400–425) return `REVIEW/HIGH` with
  confidence 0.0. The OpenAI-compatible parser coerces a missing or unknown `recommendation` to
  `REVIEW` and a missing `risk_level` to `MEDIUM` (~340–352) rather than rejecting the response.
- **Outbound HTTP pattern.** The OpenAI-compatible provider validates its endpoint with
  `validate_outbound_url` and connects with `open_pinned_connection`
  (`openai_compatible_provider.py`, ~130–190; `security/ssrf.py`, ~316 and ~346), and accepts an
  injectable `transport` for tests.
- **Mock engine.** `MockDecisionEngine` (`adapters/mock/mock_decision_engine.py`, ~23–103) returns
  `ALLOW` up to 200,000 minor units, `REVIEW` up to 2,000,000, and `DENY` above. It compares minor
  units without looking at the currency.
- **Wiring.** `create_app` selects the engine from `DecisionEngineType`
  (`config/config.py`, ~55–60: `mock`, `model_gateway`, `orcarouter`, `openai_compatible`,
  `openrouter`) in `api/factory.py` (~522–577). There is no `jev` value.

## Problem

1. How does advisory output reach the final decision so that it can only tighten policy, never
   loosen it, for every possible advisory output including adversarial and malformed ones?
2. What does AgentPay send to JEV and accept back, when no JEV specification exists?
3. How do JEV failures map, so that uncertainty fails closed (§2.4)?

## Options Considered

### Where advisory output enters

1. **Advisory output as a policy input.** Pass the recommendation, risk level, or confidence into
   `SpendingPolicyEngine` as rule inputs (for example "allow above the threshold when risk is
   `LOW`"). *Rejected.* Model output would then shape policy evaluation, which §18 forbids. A
   compromised or confused engine could move a rule's outcome in either direction, and Property 1
   could no longer be proved by looking at one function.
2. **Pure post-policy combination in the domain.** Policy runs unchanged. A pure function takes
   the policy result and the advisory `Decision` and returns the more restrictive of the two.
   *Selected.* The guarantee lives in one small function that a property test can cover
   exhaustively (design Property 1).
3. **Audit-only advisory (today's behaviour).** *Rejected.* Requirement 17.4 and 17.5 expect
   advisory `REVIEW` and `DENY` to have an effect, and the prompt-injection guardian's `DENY` is
   currently ignored.

### JEV adapter shape

1. **Standalone `DecisionEngine`.** Simple, but it would duplicate the circuit breaker, budget
   tracker, timeout, and injection guard that `ModelGateway` already applies.
2. **`JEVDecisionEngine` used as the provider inside `ModelGateway`.** *Selected.* The adapter
   satisfies both protocols, so the factory can wrap it and get the per-tenant circuit breaker,
   timeout, and injection guard without new code.

### Response validation

1. **Lenient coercion**, as the OpenAI-compatible parser does. *Rejected for JEV.* Defaulting a
   missing field hides interface drift and turns a broken response into an apparently real
   decision.
2. **Strict validation; any violation makes the whole response a fallback.** *Selected.*

## Decision

### 1. `combine_with_advisory` and the restrictiveness ranking

New pure function in `apps/api/src/agentpay/domain/policy.py`:

```python
def combine_with_advisory(
    policy: PolicyEvaluationResult, advisory: Decision | None
) -> PolicyEvaluationResult: ...
```

`domain/policy.py` importing `domain/decision.py` stays inside the domain layer (§10). Neither
module imports the other today, so no cycle is created; the implementer confirms this against
`test_architecture_boundaries.py`.

**Ranking.** The function reuses the existing `decision_severity()` ranking rather than defining a
second one:

| `PolicyDecision` | Severity |
| --- | --- |
| `ALLOW` | 0 |
| `REVIEW` | 1 |
| `NEEDS_INFORMATION` | 2 |
| `DENY` | 3 |

**Advisory mapping.** The advisory `Decision` is first mapped onto a `PolicyDecision`:

| Advisory input | Mapped to | Reason code appended when it tightens |
| --- | --- | --- |
| `advisory is None` (no engine configured) | no effect; `policy` returned unchanged | none |
| `ALLOW` | `ALLOW` | none (can never tighten) |
| `REVIEW` | `REVIEW` | `ADVISORY_REVIEW` |
| `ESCALATE` | `REVIEW` | `ADVISORY_ESCALATE` |
| `DENY` | `DENY` | `ADVISORY_DENY` |
| any recommendation with `fallback=True` | the more severe of `REVIEW` and the mapped recommendation | `ADVISORY_FALLBACK` |

No advisory value maps to `NEEDS_INFORMATION`. `ESCALATE` means "a human must look", and the
current approval engine has one review tier, so it maps to `REVIEW`. The distinct reason code
keeps the information for a future tiered-approval change (§20) without building one now.

**Rule.** If `decision_severity(mapped) <= decision_severity(policy.decision)`, return `policy`
unchanged. Otherwise return
`PolicyEvaluationResult(mapped, policy.policy_version, policy.reasons + (advisory_reason,))`.
The reason message is a fixed string chosen by AgentPay (for example "Advisory decision engine
recommended human review."). It never contains engine-supplied text. `confidence`, `risk_level`,
and `factors` do not affect the result; they are recorded in the audit event only.

Complete result table (rows: policy decision; columns: advisory input):

| Policy \ Advisory | none | `ALLOW` | `REVIEW` | `ESCALATE` | `DENY` | fallback (`REVIEW`) |
| --- | --- | --- | --- | --- | --- | --- |
| `ALLOW` | `ALLOW` | `ALLOW` | `REVIEW` | `REVIEW` | `DENY` | `REVIEW` |
| `REVIEW` | `REVIEW` | `REVIEW` | `REVIEW` | `REVIEW` | `DENY` | `REVIEW` |
| `NEEDS_INFORMATION` | `NEEDS_INFORMATION` | `NEEDS_INFORMATION` | `NEEDS_INFORMATION` | `NEEDS_INFORMATION` | `DENY` | `NEEDS_INFORMATION` |
| `DENY` | `DENY` | `DENY` | `DENY` | `DENY` | `DENY` | `DENY` |

Properties that follow from the rule and that task 25.2 tests (design Property 1):

- The result's severity is never lower than `policy.decision`'s. Advisory can never loosen `DENY`,
  `NEEDS_INFORMATION`, or `REVIEW`.
- `policy.policy_version` and every policy reason are preserved, in order.
- The result does not depend on `confidence`, `risk_level`, `factors`, or any version string.

**Relation to the design's ranking.** Design C12 gives `ALLOW` 0, `NEEDS_INFORMATION` 1,
`REVIEW` 1, `DENY` 2, with ties keeping the policy decision. Because no advisory value maps to
`NEEDS_INFORMATION`, the two rankings produce the same output for every cell of the table above.
This ADR uses the existing `decision_severity()` so the repository keeps one ranking, used by the
policy engine, `most_restrictive`, and the combination alike.

**Refinement of the design.** Design C12 says "a fallback advisory maps to `REVIEW`". This ADR
maps a fallback to *at least* `REVIEW`. `ModelGateway` accepts a configured
`fail_closed_recommendation` of `DENY` (~382, ~392–395); mapping that down to `REVIEW` would
loosen an operator's fail-closed choice. With the default configuration the two readings agree.

### 2. A `fallback` flag on `Decision`

- `Decision` gains `fallback: bool = False`. `Decision.__post_init__` raises
  `InvalidDecisionError` when `fallback` is true and `recommendation` is `ALLOW`, which moves the
  §23 rule now enforced only in `ModelGateway.__init__` into the domain type.
- `ModelGateway._create_fallback_decision` and `OpenAiCompatibleModelProvider._fallback_decision`
  set `fallback=True`. The prompt-injection guardian's `DENY` is a detection, not a fallback, and
  keeps `fallback=False`.
- The field has a default, so existing `Decision(...)` constructions keep working.

### 3. Orchestrator use

Implemented by task 25.1 in `PurchaseOrchestrator`, for both `execute_purchase` and
`_execute_cart_purchase_locked`:

- `combine_with_advisory` runs on the policy result before any branch. The `DENY` and `REVIEW`
  branches test the combined result.
- **Spend allocation follows the combined decision.** The advisory result is passed into
  `_check_and_allocate_daily_spend`, which combines inside its lock and allocates only when the
  combined decision is `ALLOW`. Otherwise an advisory-tightened action would leave spend
  allocated with no purchase.
- **Execution requires an explicit `ALLOW`.** Step 8 runs only when the combined decision is
  `ALLOW`. `NEEDS_INFORMATION` returns a non-executing result (status `FAILED`, decision
  `NEEDS_INFORMATION`) instead of falling through.
- **An exception from a configured engine is a fallback.** The `except` blocks at ~985–993 and
  ~2706–2711 build a fallback `Decision` (`REVIEW`, `fallback=True`, factor code
  `DECISION_ENGINE_EXCEPTION`) instead of `None`. `None` means only "no engine configured". This
  is Requirement 17.2 applied to every engine, and it changes the Vector 5 test (see Affected
  Tests and Open Question 1).
- The approval created for an advisory-tightened `REVIEW` uses the combined reasons for its
  reason text instead of the fixed "Amount exceeds autonomous threshold" and "Cart total exceeds
  autonomous threshold" strings (~1054, ~2544),
  so the approval screen (§66) shows why review was required.
- `execute_approved_purchase` does not re-run the engine. A human has already reviewed the
  action, and the ADR-0007 binding still fixes what was approved.

### 4. Proposed JEV request

`POST {JEV_ENDPOINT_URL}` with `Content-Type: application/json` and
`Authorization: Bearer {JEV_API_KEY}`. The body is the `DecisionContext` and nothing else:

```json
{
  "schema_version": "agentpay.jev.request.v0",
  "action_id": "act_01",
  "tenant_id": "tenant_01",
  "agent_id": "agent_01",
  "amount": { "minor_units": 149900, "currency": "INR" },
  "merchant_id": "merch_01",
  "category": "electronics"
}
```

`amount`, `merchant_id`, and `category` are `null` when absent. The currency is whatever the
`ActionRequest` carries; nothing is defaulted (§122, §123). The body contains no principal or
personal data, no merchant or product free text, and no credentials. `DecisionContext` has no
fields for those, so minimisation holds by construction.

### 5. Proposed JEV response schema

A 2xx response with a JSON body that satisfies all of the following, or the whole response is
treated as a fallback (Decision 6):

| Field | Required | Type and constraint | Maps to |
| --- | --- | --- | --- |
| `recommendation` | yes | exactly one of `"ALLOW"`, `"REVIEW"`, `"DENY"`, `"ESCALATE"` (case-sensitive) | `Decision.recommendation` |
| `risk_level` | yes | exactly one of `"LOW"`, `"MEDIUM"`, `"HIGH"`, `"CRITICAL"` | `Decision.risk_level` |
| `factors` | yes | array of 0 to 16 objects, each with `code` matching `^[A-Z][A-Z0-9_]{0,63}$`, `description` a string of 1 to 200 characters, and `weight` a finite number (not a boolean) | `Decision.factors` |
| `engine_version` | yes | string of 1 to 64 characters | `Decision.model_version` |
| `confidence` | no | finite number in [0, 1], not a boolean | `Decision.confidence`; `0.0` when absent |
| `action_id` | no | when present, must equal the request's `action_id` | not stored; binds the response to the request |

Further rules:

- The body is read up to 16 KiB. A larger body, invalid UTF-8, invalid JSON, or a top-level value
  that is not an object fails validation.
- Unknown top-level fields are ignored and not stored. They cannot affect the decision, because
  `combine_with_advisory` reads only `recommendation` and `fallback` (Open Question 6).
- The adapter sets `model_provider="jev"`, `fallback=False`, and
  `prompt_version="agentpay.jev.request.v0"`, so the audit's "prompt version" names the request
  format AgentPay sent. JEV is not prompt-driven as far as AgentPay knows.
- The response has no `policy_version` field. JEV cannot claim which policy applied; the audit
  takes the policy version from `PolicyEvaluationResult` (Decision 7).

Example of a valid response:

```json
{
  "recommendation": "REVIEW",
  "risk_level": "MEDIUM",
  "factors": [
    { "code": "UNUSUAL_MERCHANT_FOR_AGENT", "description": "First purchase from this merchant", "weight": 0.6 }
  ],
  "engine_version": "jev-2026.11.0",
  "confidence": 0.82
}
```

### 6. Fallbacks

The adapter returns `Decision(recommendation=REVIEW, risk_level=HIGH, confidence=0.0,
fallback=True, model_provider="jev")` with exactly one factor:

| Condition | Factor code |
| --- | --- |
| Endpoint fails SSRF validation | `JEV_SSRF_BLOCKED` |
| Connect or read timeout | `JEV_TIMEOUT` |
| Other network or TLS error | `JEV_NETWORK_FAILURE` |
| Non-2xx status, including redirects (not followed) | `JEV_HTTP_ERROR` |
| Body too large, not UTF-8, or not JSON | `JEV_MALFORMED_RESPONSE` |
| Any rule in Decision 5 violated | `JEV_SCHEMA_INVALID` |

Fallback factor descriptions name the condition and, for HTTP errors, the status code. They never
include the response body or the credential; error text passes through a sanitiser like
`_sanitize_error_message` (`openai_compatible_provider.py`, ~87–92). `ModelGateway`'s own timeout,
circuit-breaker, and budget fallbacks also apply around the adapter and also set `fallback=True`.

Every fallback maps to at least `REVIEW` in `combine_with_advisory` (Decision 1). A JEV outage
therefore sends policy-allowed actions to human review. It never lets them execute unreviewed,
and never turns a policy `REVIEW` or `DENY` into anything weaker.

### 7. Configuration, transport, and audit

- `DecisionEngineType` gains `JEV = "jev"`. `create_app` wires
  `ModelGateway(provider=JEVDecisionEngine(endpoint, credential, timeout, transport=None))`.
- `JEV_ENDPOINT_URL` and `JEV_API_KEY` are read from the environment (Requirement 17.1). When the
  engine is `jev`, the `Config_Validator` requires `JEV_ENDPOINT_URL`, requires `https` outside
  `local`, and rejects a placeholder `JEV_API_KEY` with `is_placeholder_secret`. Both get
  `.env.example` entries. The credential is never logged.
- The adapter's HTTP timeout is the existing `model_gateway_timeout_seconds`. Whichever of the
  socket timeout and the gateway's future timeout fires first produces a fallback.
- Outbound calls use `validate_outbound_url` and `open_pinned_connection`, follow no redirects,
  and cap the body read. An injectable `transport` lets tests supply a fake HTTPS opener at the
  port boundary, so the default test run makes no network call.
- The `JEV_EVALUATED` audit event gains `latency_ms` (monotonic clock around `evaluate`),
  `fallback`, and the factor codes and weights. Factor descriptions are not stored: they are
  engine-written free text, and §29 keeps the audit to decision summaries. The
  `POLICY_EVALUATED` event gains `policy_only_decision` and `combined_decision`, so the ledger
  shows when advisory tightened an outcome (Requirement 17.3, task 25.4).

### 8. Verification status

- JEV live verification is `ESCALATED` until a human provides JEV access. The item is already
  pre-listed in `docs/engineering/gap-register.md` (~118) and moves into the escalation table at
  task 26. No task under this spec contacts a JEV endpoint.
- Until then, `apps/api/tests/contract/test_decision_engine_contract.py` (task 25.6) runs the
  `DecisionEngine` contract against a JEV test double that implements the schema in Decisions 4
  to 6, including each fallback row (Requirement 17.6).
- Passing that contract shows AgentPay handles *this proposed* schema. It shows nothing about the
  real JEV service.

## Why

- §2.2 and §18 make policy the only authority. A post-policy combination that can only raise
  severity keeps that true by construction: whatever the engine returns, the worst outcome is a
  blocked or reviewed purchase, never an unauthorized one.
- One pure function holds the rule for both checkout paths, so Property 1 is tested in one place.
- Strict validation and whole-response fallback follow §2.4: an answer AgentPay cannot fully
  check is treated as no answer, and no answer means human review.
- Reusing `ModelGateway` and the SSRF helpers adds an engine without adding a second copy of the
  timeout, breaker, or outbound-request rules (§23, §60).

## Consequences

- **Authorization behaviour changes.** Advisory `REVIEW`, `ESCALATE`, `DENY`, and fallbacks now
  tighten outcomes. The prompt-injection guardian's `DENY` starts blocking actions. With
  `MockDecisionEngine`, an action that policy allows but whose amount is above 200,000 minor units
  becomes `REVIEW`, and above 2,000,000 becomes `DENY`. Code reading of the fixtures found below
  shows policy already reaches the same or a stricter result in each of them, but only a test run
  will confirm this.
- **Engine exceptions send actions to review** instead of continuing on policy alone.
- **Availability cost.** A JEV outage, a breaker trip, or schema drift sends every policy-allowed
  action to human review. The approval queue must be able to absorb that, and the fallback rate
  should be monitored.
- **Domain change.** `Decision` gains `fallback`. `domain/policy.py` gains
  `combine_with_advisory` and imports `domain/decision.py`.
- **New code** (tasks 25.1 to 25.6): `adapters/decision/jev_decision_engine.py`, the
  `DecisionEngineType.JEV` value, factory wiring, `Config_Validator` rules, audit fields, the
  property tests for design Properties 1 and 2, and the contract test.
- **No new dependency.** HTTP uses the standard library through the existing SSRF helpers.
- **Unchanged:** the `DecisionEngine` port stays synchronous (blueprint §28 shows `async`; that
  gap is not addressed here), and `MockDecisionEngine` stays the default engine.

## Affected Tests

Found by searching `apps/api/tests/` and `tests/` for `MockDecisionEngine`, `DecisionRecommendation`,
`JEV_EVALUATED`, `evaluate.side_effect`, and custom `SpendingLimits`. No test was run.

| File and test (line) | Effect |
| --- | --- |
| `apps/api/tests/unit/test_adversarial_threat_harness.py` :: `test_vector_05_policy_bypass_advisory_ai_override_and_provider_failure` (~298–370) | Part 1 (rogue `ALLOW` on a 5,000,000-unit action) is unchanged: `DENY`. Part 2 (engine raises `TimeoutError` on a 129,900-unit action) changes from `COMPLETED`/`ALLOW` to `AWAITING_APPROVAL`/`REVIEW` under Decision 3. Per tasks.md (line 12) the assertion is updated in the same change, with a docstring citing this ADR. This makes the test stricter, not weaker. |
| `apps/api/tests/unit/test_decision_metadata.py` :: `test_jev_evaluated_audit_event_records_metadata_provenance_without_chain_of_thought` (~154–200) | Asserts individual keys, not the exact key set, so the new audit keys should not break it. Its prohibited-key list should gain nothing; factor descriptions stay out of the audit. |
| `apps/api/tests/unit/test_model_gateway_resilience_challenger.py` (~136–150, ~177) and `tests/adversarial/stress_test_model_gateway_resilience.py` (~342, ~393) | Fallback assertions still hold. New assertions on `fallback is True` are additive. |
| `apps/api/tests/unit/test_cart_flow.py` (`_SlowDecisionEngine`, ~86–100), `test_purchase_flow.py` (~117, ~166–170), `test_release_hardening_e2e.py` (~61, ~129–132), `test_api_rate_limiting.py` (~332–335), `tests/adversarial/stress_test_m4_approval_binding.py` (~137–140, ~166–169) | Each uses `MockDecisionEngine` with an approval threshold of 200,000 and a per-transaction cap of at most 2,000,000, so the mock's `REVIEW` and `DENY` bands fall where policy is already `REVIEW` or `DENY`. Expected unchanged; to be confirmed by the gate run. |
| `apps/api/tests/unit/test_api_auth.py` (~753–757) | Threshold 500,000, but the fixture price is 1,000 units, so the mock returns `ALLOW`. Expected unchanged. |

## Alternatives Rejected

- **JEV output as a policy input** (Options, "Where advisory output enters", option 1): rejected
  by §18. Model output would take part in authorization itself.
- **Confidence-weighted gating** (for example, auto-allow above confidence 0.95): rejected for the
  same reason, and already rejected in `docs/engineering/experiments.md` EXP-005.
- **Lenient parsing of JEV responses**: hides drift and fabricates decisions from partial data.
- **Capping advisory `DENY` at `REVIEW`** so a human can always override a false positive: not
  chosen, because the design and Requirement 17.5 ask for the more restrictive outcome. Kept as
  Open Question 2.

## Security Impact

Intended effects, none of them tested yet:

- A compromised, confused, or spoofed decision engine can at worst block or delay purchases. It
  cannot authorize spend, raise limits, or skip approval (§2.1, §18, §134; OWASP agentic risks
  ASI01 goal hijacking and ASI02 tool misuse, as cited in Requirement 17). This is alignment with
  that guidance, not compliance or certification (§108, §144).
- Closes the fail-open path where an engine exception let an action proceed on policy alone.
- Closes the latent fall-through that would execute a `NEEDS_INFORMATION` result.
- The JEV call adds an outbound request carrying internal identifiers (`tenant_id`, `agent_id`,
  `merchant_id`) and the amount to a third party. It goes through the SSRF filter and carries no
  personal data, but whether these identifiers may be sent is a data-processing question
  (Open Question 5).
- A flood of advisory `REVIEW` results could fill the approval queue (§63 approval spam). The
  breaker limits calls to a failing JEV, not the volume of reviews.

Tests required before this can be called done: design Property 1 over all `PolicyDecision` values
and arbitrary `Decision` values, including fallbacks and every confidence and factor list
(task 25.2); design Property 2 over each fallback condition in Decision 6, including a delay
longer than the timeout (task 25.5); and the contract test against the JEV test double
(task 25.6).

## Open Questions for Checkpoint 3

1. **Engine exceptions.** Should an exception from a configured engine fail closed to `REVIEW`
   (this ADR), changing the Vector 5 test's second assertion, or keep today's
   continue-on-policy behaviour and apply the `REVIEW` fallback only to failures the engine
   reports itself?
2. **Advisory `DENY`.** Should it produce a final `DENY` (this ADR and the design), or `REVIEW`, so
   that a human can override an engine false positive?
3. **Fallback with a `DENY` recommendation.** Confirm the refinement in Decision 1: a fallback
   maps to at least `REVIEW`, and keeps an operator-configured `DENY`.
4. **Ranking.** Confirm reuse of the existing `decision_severity()` (where `NEEDS_INFORMATION`
   ranks above `REVIEW`) in place of the design's table. Outputs are identical for every advisory
   input.
5. **Data sent to JEV.** May `tenant_id`, `agent_id`, and `merchant_id` be sent to the JEV service
   as they are, or should they be pseudonymised per tenant first? If this depends on a
   data-processing agreement, it is a legal question and is escalated (§139).
6. **Schema strictness.** Should unknown response fields be rejected instead of ignored? Rejecting
   surfaces drift sooner, at the cost of sending everything to review when JEV adds a field.
   Should an inconsistent pair such as `ALLOW` with `CRITICAL` be treated as schema-invalid?
7. **JEV authentication.** `Authorization: Bearer` is assumed. The real JEV service may need
   another scheme, mutual TLS, or signed requests.

## Revisit When

- JEV access is provided: compare Decisions 4 to 6 with the real interface, update the test
  double, and run the live verification (task 26).
- The approval engine gains tiers (§20); then `ESCALATE` should route to a higher tier rather
  than map to plain `REVIEW`.
- Measured fallback or review rates show the approval queue cannot absorb a JEV outage.
- The `DecisionEngine` port becomes asynchronous (§28).
