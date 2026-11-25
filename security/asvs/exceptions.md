# OWASP ASVS 5.0.0 Formal Security Exceptions (§53, §108, §144)

> **Document Status**: Production Security Standard (Updated for Milestone G4)  
> **Governing Specifications**: `AGENTS.md` (§53 Application Baseline, §108/§144 Honesty Rules)  
> **Target Standard**: OWASP Application Security Verification Standard (ASVS) **5.0.0**  
> **Last Verified**: 2026-11-25 (Milestone G4)

---

## 1. Exception Governance Policy

In accordance with `AGENTS.md` §53 and §144:
- Every security control defined in ASVS 5.0.0 Level 2/3 that relies on test doubles or environment-specific boundaries in the hermetic test suite has a formal, documented exception.
- No exception may be approved to bypass failing tests or weaken invariants.
- Exceptions record the governing rationale, compensating controls, and escalation links (`ESC-01`–`ESC-09` in `docs/engineering/gap-register.md`).

---

## 2. Documented Exceptions

### EXC-001: In-Memory & SQLite Adapters for Hermetic CI Verification
- **ASVS Control**: V1.14 (Persistence & Database Hardening)
- **Status**: `EXCEPTION` / `BY DESIGN`
- **Scope**: The hermetic default `uv run pytest` run exercises thread-safe, lock-guarded in-memory repository adapters and in-memory/file-backed SQLite SQLAlchemy 2.0 repositories rather than requiring a live network PostgreSQL/Redis daemon.
- **Security Rationale**: Zero-dependency hermetic CI execution enables deterministic unit, migration, and concurrency testing without requiring external network services (`AGENTS.md` §0.2).
- **Compensating Controls**:
  - Exact repository interfaces defined via `@runtime_checkable Protocol` (`identity_port.py`, `commerce_port.py`, `approval_port.py`, `audit_port.py`).
  - Full SQLAlchemy 2.0 relational schema and Alembic migrations `0001_initial_schema` through `0009_shared_state_and_protocol_sessions` (`infrastructure/database/`) verified via `test_database_migrations.py`, `test_database_persistence.py`, `test_migration_0009.py`, and opt-in PostgreSQL tests (`test_round_trip_with_data.py`).
  - Cross-tenant access denial (`CrossTenantAccessError`), atomic checkout claims (`claim_for_checkout`), and shared emergency pause controls verified under concurrent contention (`test_m8_concurrency_saga.py`, `test_property_18_checkout_exclusivity.py`).
  - Production hosting/HA PostgreSQL selection escalated under `ESC-01`.

---

### EXC-002: Hermetic Payment Provider Default (`MockPaymentProvider`)
- **ASVS Control**: V11.6 (External Financial Integration)
- **Status**: `EXCEPTION` / `BY DESIGN`
- **Scope**: Hermetic CI tests execute against `MockPaymentProvider` rather than hitting live Razorpay/Stripe endpoints, while `StripeTestModeProvider` and `RazorpaySandboxProvider` are verified against provider contract tests (`test_payment_provider_contract.py`), fixture replays (`test_provider_fixtures.py`), and opt-in live suites (`apps/api/tests/live/test_razorpay_live.py`, `test_stripe_live.py`).
- **Security Rationale**: Automated CI runs must never move real money, require live credentials (`sk_live_`/`rzp_live_` aborted by `test_property_38_live_credential_guard.py`), or depend on third-party sandbox availability.
- **Compensating Controls**:
  - `PaymentProvider` protocol requires explicit idempotency keys and structured status returns.
  - Fail-closed config (`AppConfig`) rejects simulators in production (`F-06`) and rejects live keys in test-mode providers (`test_stripe_test_mode_provider.py`).
  - Flaky network simulations, gateway timeouts, duplicate charges, and saga refund compensations are exercised in `test_failure_engineering.py` and `test_reconciliation.py`.
  - Live payment credentials and §151 production autonomy default escalated under `ESC-03`.

---

### EXC-003: Hermetic Decision Engine Default (`MockDecisionEngine`)
- **ASVS Control**: V5.1 / V16.1 (AI Input Validation & Model Gating)
- **Status**: `EXCEPTION` / `BY DESIGN`
- **Scope**: Default hermetic tests utilize `MockDecisionEngine` and mocked HTTP transports for `JEVDecisionEngine` and `ModelGateway` rather than calling live external LLM or JEV endpoints; live model evaluation lives in opt-in `apps/api/tests/live/test_models_live.py` (`AGENTPAY_RUN_LIVE=1`).
- **Security Rationale**: Deterministic CI suites must execute quickly and reproducibly without external API keys, rate limits, or non-deterministic model outputs.
- **Compensating Controls**:
  - `JEVDecisionEngine` contract and failure modes (SSRF, timeout, HTTP error, oversized/malformed JSON) are verified via `test_decision_engine_contract.py` and `test_property_02_decision_engine_failures.py`.
  - Advisory AI outputs are strictly subordinate to the deterministic policy engine (`combine_with_advisory`, `test_property_01_advisory_combination.py`, `AGENTS.md` §2.2).
  - Prompt-injection corpus (`tests/fixtures/injection/corpus_v1.json`) is verified across all carriers (`test_injection_corpus.py`, `test_property_36_untrusted_text.py`).
  - Live JEV production endpoint access is escalated under `ESC-04`.
