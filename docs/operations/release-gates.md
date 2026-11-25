# AgentPay — Release Verification Gates & Operational Checklist

> **Document Status**: Production Operational Standard (`ADR-0007`..`ADR-0018`, Milestone M2d)  
> **Governing Specifications**: `AGENTS.md` (§77, §98, §176)  
> **Last Updated**: 2026-11-25 local verification refresh

---

## 1. Release Philosophy (§77)

No artifact or release candidate may be tagged, packaged, or deployed until **all automated verification gates are 100% green**.
- Zero unexpected skips. Explicitly opt-in live-provider tests may be skipped when
  credentials or external infrastructure are intentionally unavailable.
- Zero xfail workarounds for genuine failures.
- Zero weakened assertions or lowered type checking strictness.
- Zero unauthorized modifications to `AGENTS.md` or domain boundaries.

---

## 2. Mandatory Verification Battery

The following suite must pass locally and in GitHub Actions CI (`.github/workflows/ci.yml`) on every pull request to `main`:

```powershell
# 1. Dependency Synchronization
uv sync --frozen

# 2. Code Style & Formatting (393 files clean)
uv run ruff format --check .

# 3. Static Analysis & Linting (including Bandit S rules, clean)
uv run ruff check .
uv run ruff check --select S .

# 4. Strict Type Checking (374 files clean, 0 errors)
uv run mypy

# 5. Full Pytest Suite (1417 passed, 0 failed, 8 opt-in skips)
uv run pytest

# 6. Web UI & Accessibility Suite (9 passed, §121 ARIA, CSP & live API contracts)
node --test tests/web.test.mjs

# 7. Web UI production build and TypeScript check
npm --prefix apps/web ci
npm --prefix apps/web run build

# 8. Database Migration & Schema Integrity (0001..0009)
uv run pytest apps/api/tests/unit/test_database_migrations.py

# 9. All 17 Dedicated Adversarial Stress Suites (17/17 passed)
uv run python tests/adversarial/stress_test_client_privilege.py
uv run python tests/adversarial/stress_test_concurrency.py
uv run python tests/adversarial/stress_test_m1_tenant_isolation.py
uv run python tests/adversarial/stress_test_m2_durable_webhooks.py
uv run python tests/adversarial/stress_test_m2_saga_concurrency.py
uv run python tests/adversarial/stress_test_m3_sandbox_config.py
uv run python tests/adversarial/stress_test_m4_approval_binding.py
uv run python tests/adversarial/stress_test_m4_challenger_edge_cases.py
uv run python tests/adversarial/stress_test_m6_shared_operational_controls.py
uv run python tests/adversarial/stress_test_m7_auth_deployment_profile.py
uv run python tests/adversarial/stress_test_m8_sandbox_e2e_reconciliation.py
uv run python tests/adversarial/stress_test_model_gateway_resilience.py
uv run python tests/adversarial/stress_test_money.py
uv run python tests/adversarial/stress_test_protocols.py
uv run python tests/adversarial/stress_test_ssrf_resilience.py
uv run python tests/adversarial/stress_test_webhook_crypto.py
uv run python tests/adversarial/stress_test_webhooks.py

# 10. Live TCP Socket E2E Verification (27 passed)
uv run python scripts/test_api_live.py

# 11. Cryptographic Audit Chain CLI
uv run python scripts/verify_audit_chain.py --help

# 12. CycloneDX 1.7 SBOM (59 components) & SLSA 1.2 Build Provenance Attestation
uv run python scripts/generate_sbom.py --verify

# 13. Blueprint Immutability Guard
git diff --name-only HEAD -- AGENTS.md
```

---

## 3. Database Migration & Deployment Lifecycle

### 3.1 Migration Execution Strategy
1. **Pre-Deployment Check**:
   - Inspect pending migrations:
     ```powershell
     uv run alembic current
     ```
2. **Execute Schema Migration**:
   - Apply migrations as an isolated deployment step prior to web service startup:
     ```powershell
     uv run alembic upgrade head
     ```
   - All migrations (`0001_initial_schema` … `0009_shared_state_and_protocol_sessions`) must execute cleanly via `agentpay migrate` or `uv run alembic upgrade head`. Pre-`0006` approval rows carry `agent_id=''` and cannot load (fail-closed); expire and re-issue them per ADR-0007.
3. **Application Readiness**:
   - `GET /api/v1/ready` / `GET /ready` verifies database connectivity and migration head revision; if pending migrations exist, readiness returns HTTP 503 `NOT_READY`.

### 3.2 Rollback Procedure
If a deployment incident occurs:
1. Trigger Emergency Kill Switch to halt in-flight agent transactions:
   ```powershell
   curl -X POST http://127.0.0.1:8000/api/v1/emergency/pause -H "Authorization: Bearer <ADMIN_TOKEN>"
   ```
2. Roll back application binary or container image to previous release tag.
3. Downgrade database schema if migration rollback is safe and documented:
   ```powershell
   uv run alembic downgrade -1
   ```
4. Resume operations:
   ```powershell
   curl -X POST http://127.0.0.1:8000/api/v1/emergency/resume -H "Authorization: Bearer <ADMIN_TOKEN>"
   ```

---

## 4. Hard Stop Conditions (Abort Release)

Deployment must immediately halt and abort if any of the following occur:
1. **Live-Money Exposure (§151)**: Any configuration attempting to route transactions to production live payment endpoints without separate executive authorization.
2. **Domain Pollution**: Any external web, ORM, or payment SDK import detected in `apps/api/src/agentpay/domain/`.
3. **Approval Binding Flaw**: Any approval object missing any of the 9 canonical fields (`action_id`, `amount`, `currency`, `merchant_id`, `resource_id`, `action_version`, `principal_id`, `tenant_id`, `agent_id`; ADR-0007).
4. **Tenant Isolation Breach**: Any repository query executing without an explicit `tenant_id` scope.
5. **Secret Leak**: Any API key, provider secret, or private key detected in application logs or audit ledger payloads.
