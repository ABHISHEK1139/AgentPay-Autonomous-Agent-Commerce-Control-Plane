# Current State

## Jury portability and reviewer onboarding — 2026-12-07

This follow-up starts from `85e25a98658014a065f9e30bd5cb51b6836792cf`. The existing
annotated `v0.1.0` tag resolves to `3588f09aab5c23910a7218cee631ee755033a967`
(2026-11-25); the exact jury-assessed commit and its eleven reported failure node IDs
have not been established. The findings below do not retroactively identify that submission.

### Published revision and outstanding evidence

The portability and onboarding follow-up was committed and pushed to `origin/main` as
`802772b4ca8b771e1d798c4098703941b61f5edb` on **December 7, 2026**. A post-push
`git ls-remote --heads origin refs/heads/main` matched the local commit. The existing
`v0.1.0` release tag was preserved; these changes are listed as
[unreleased](../../CHANGELOG.md#unreleased).

The results below are local verification of that implementation. The later documentation
follow-up records publication and release notes; it does not represent another full-suite run.
A completed credentialed sandbox purchase through AgentPay and the exact jury-assessed
revision remain outstanding. Local mocks, adapter observations and CI configuration do not
establish those missing results or a successful hosted CI run.

### Final Windows verification

`uv sync --frozen`, `uv run ruff format --check .`, `uv run ruff check .`, `uv run mypy`,
and plain `uv run pytest` all passed on **Windows/Python 3.12.10**. The full test result is
**2517 passed, 7 skipped in 442.28s (0:07:22)**, with **2524 collected**. Formatting covered
**461 files** and strict mypy **442 source files**. Fourteen regression nodes were added;
no existing assertion or strict warning filter was weakened.

The test URLs target an isolated local PostgreSQL 17 database, with
`AGENTPAY_REQUIRE_POSTGRES_TESTS=1`; all PostgreSQL-dependent tests ran. The seven skips are
one existing mock-provider contract case and six opt-in live provider/model tests.
No provider calls, hosted CI results, deployed recovery, or external assessment are established.
After updating the recorded counts, the governance/blueprint documentation selection passed
**24 tests in 0.66s**; `git diff --check` also passed.

### Final Linux portability verification

Clean Linux containers passed `uv sync --frozen`, the same Ruff format/lint and strict
mypy gates, and plain `uv run pytest` on both interpreters:

| Interpreter | Full default suite result |
| --- | --- |
| Python 3.12.16 | **2478 passed, 46 skipped in 647.49s (0:10:47)** |
| Python 3.13.18 | **2478 passed, 46 skipped in 649.56s (0:10:49)** |

Both collected **2524 tests**. No pytest-configuration or warning overrides were supplied;
`filterwarnings = ["error"]` remains unchanged. `UV_PYTHON=/usr/local/bin/python`
was set for both synchronization and every subsequent `uv run`, so the repository's
`.python-version` could not silently change the interpreter.

The containers had no PostgreSQL service or provider credentials. Each run's 46 skips comprise
**39 PostgreSQL-dependent cases**, **6 opt-in live provider/model tests**, and **1 existing
mock-provider contract case**. The PostgreSQL cases passed in the Windows run above;
the Linux result establishes the default suite's portability without external services.
The exported implementation tree was `e0bce52c4052816431f80f68c4e15ba332b697b0`;
staged application/test code, root fixture, dependency files, currency fixture/metadata,
checkout attributes and CI configuration were checked against that tree before publication.
Subsequent changes only update documentation and recorded counts.

### Running-server quickstart verification

The documented PowerShell `Invoke-RestMethod` requests also passed against a separately
started local CLI HTTP server on an ephemeral loopback port: health, autonomous purchase,
high-value review, approval inspection/grant/execution, stable order/payment replay,
tenant pause with HTTP 503 `EMERGENCY_PAUSE_ACTIVE`, resume and stable purchase replay.
The server used seeded demo credentials, in-memory state and the mock provider; it was
stopped after the check. This verifies the PowerShell HTTP examples beyond the in-process
regressions and does not establish real-provider execution.

### Reproduced defects

- The currency fixture's recorded SHA-256 matched the Windows CRLF working copy, while
  the committed XML uses LF. A new LF-checkout regression failed before correction with
  expected hash `33139b438657d1cee116ba737807ea71d19d6de4b90f799a09c56f0cc6a1b0ff`
  and actual hash `0a02b74bc807b11dccfb6402d9e9d39b3b0fd0d02d20306172c1b5c69d9cbe36`.
  `.gitattributes` now fixes this XML to LF and metadata records the committed-byte digest;
  the previous CRLF digest is retained as historical fixture metadata. XML content is unchanged
  and raw-byte integrity validation is retained.
- A Windows-created `git archive` initially exported the fixture with CRLF, so that archive
  did **not** reproduce a fresh Linux checkout's currency defect. Comparing it with the
  committed blob exposed the difference; `git -c core.autocrlf=false archive` exports the
  actual committed LF bytes. Evidence from the first archive must be read with this limit.
- The first container invocation created a Python 3.13 environment, but the later `uv run`
  honored `.python-version` and switched to **Python 3.12.15**. Its strict default run produced
  **1 failed, 2463 passed, 46 skipped in 387.67s**: the concurrent replay stress test expected
  every active request to complete rather than permitting the documented in-progress result.
  The replacement synchronizes one blocked provider submission, checks 19 in-progress responses,
  then verifies all completed replays share order/payment identities and exactly one reservation.
- With `UV_PYTHON=/usr/local/bin/python` held for the whole container, the baseline actually used
  **Python 3.13.18**. It produced **42 failed, 2419 passed, 46 skipped, 4 errors in 353.82s**
  plus teardown warnings. Unclosed SQLite connections surfaced as `ResourceWarning` and
  `PytestUnraisableExceptionWarning` under the existing warnings-as-errors configuration.
  This is a separate resource-lifecycle issue, not evidence of money-arithmetic failures at the
  unrelated tests where garbage collection reported the leaks. CI now selects Python 3.12/3.13
  through `UV_PYTHON` for both synchronization and execution.
  The root autouse fixture now owns SQLAlchemy resources for each test: connections close before
  pools and engines are disposed, old pools remain tracked after engine replacement, and the
  event listener is removed on exit. Eight new regression nodes check pool variants, failure exits,
  garbage collection, and engine reuse. The author's SQL-heavy selection passed **85 tests on
  Windows/Python 3.12** and **84 passed, 1 skipped on Linux/Python 3.13.18** (PostgreSQL unavailable
  in that container). No production code or warning filters changed.
- The opt-in Razorpay harness still asserted `AUTHORIZED` for newly created unpaid orders.
  Two offline regressions reproduced the stale assertions; they now require `CREATED`, matching
  ADR-0023 and the existing adapter. The legacy E2E-named test/report explicitly records an
  adapter order/status observation, a synthetic local webhook check, and unverified completion,
  capture, delivered webhook, timeout recovery, and provider-side idempotency.
- The quickstart's obsolete bearer credential, variant price, approval payload, and response
  states are synchronized with the existing demo factory. Three new API/SDK regression nodes use
  the seeded demo credentials directly, including approval execution and replay; the focused
  quickstart selection passed **3 tests**. The README now links policy, execution, focused tests,
  version context and evidence limits near the top.

The corrected currency, concurrent replay, and live-harness selection passed **27 tests in 1.40s**
on Windows/Python 3.12.10 and **27 tests in 2.18s** in an isolated Linux/Python 3.13.18 container.
A fresh Windows checkout using `core.autocrlf=true` also retained LF XML bytes and matched the
recorded digest. The README's policy/purchase/release-hardening command passed **41 tests in 3.53s**;
the subsequent local Ruff format/lint and strict mypy gates passed (461/442 files).
These are focused offline results, not full-suite or real-provider runs.
Independent read-only review found no material defect or weakened assertion in the changed
fixture, concurrency, live-harness, CI, SQL lifecycle, and onboarding paths. The first review
passed **21 focused tests**; the SQL/API follow-up passed **52 tests in 4.46s** and **9 concurrency
tests in 10.34s**, including all **7 generated checkout-exclusivity cases**. These selections
overlap the suite and must not be added to its unique test count. All retained strict warnings.
No provider request has been made in this follow-up. A completed real sandbox purchase through
AgentPay remains unverified because provider credentials are not configured for this session.
The [sandbox runbook](../operations/sandbox-runbook.md) separates a minimal credentialed
adapter observation from the additional steps needed to establish control-plane settlement.

## Final ownership and recovery verification — 2026-12-06

The final repository-wide Python run passed: **2503 passed, 7 skipped in 475.14s (0:07:55)**,
with local PostgreSQL tests enabled. The skips are one existing mock-provider contract case and
six opt-in live provider/model tests. Ruff format/lint and strict mypy also passed. The results
  below describe the settled shared implementation; later historical checkpoints are retained as
dated evidence and do not describe the latest implementation.

Two preceding full runs exposed test-fixture errors rather than a reason to weaken the guards:
**1 failed, 2459 passed, 7 skipped in 643.70s** used mixed SQL-cart/in-memory execution authorities;
**2 failed, 2501 passed, 7 skipped in 644.99s** had loaded the new PostgreSQL recovery tests before
their synthetic ownership timestamps were made stale. The first correction preserves every
checkout-exclusivity assertion. The second changes only test setup, and the corrected 59-test
PostgreSQL selection passed. The successful final full rerun used both settled corrections.

- Locked Ruff format: **461 files already formatted**. Ruff lint and security (`S`) rules pass.
  Strict mypy: **442 source files clean**. Seven test-only optional-value type errors from the
  first static run were corrected with explicit non-null assertions; no assertion was weakened.
- PostgreSQL-enabled ownership, refund schema, and migration selection: **59 passed, 0 skipped
  in 83.74s**. This includes both AUTOCOMMIT engine paths, lock-through-CAS races, ownership
  retirement, and tenant-bound refund relationships. The initial two new stale-recovery tests
  used fresh ownership timestamps; the synthetic records now meet the existing stale threshold.
- Checkout-exclusivity property: **1 test passed**, covering all **7 generated contender counts**
  in 14.58s. SQL carts now share their execution store's Engine; all assertions are unchanged.
- Independent final F-67 review: **232 existing tests passed in 131.84s** and **24/24 external
  memory/SQLite contract probes passed**. The reviewer found no material blocker within that
  scope. These runs overlap other selections and are not additional unique-test totals.
- F-65 author handoff: **205 tests passed in 157.87s**, including effective/raw-driver AUTOCOMMIT
  and transaction-loss cases. F-67 author handoff: **278 focused tests passed**, including
  **24 authorization/replay cases**. Lead-owned PostgreSQL and final gate evidence are separate.
- Approval-purpose access correction: eight new cases failed before the fix; the corrected
  API selection passed **139 tests**. Caller access is checked before stored purpose is compared
  or restored. A delegated follow-up review was blocked by automatic approval review; no verdict
  from that blocked review is claimed.
- All **17 adversarial harnesses** from `Makefile` passed, as did **34 web contract tests** and
  **27 ephemeral local TCP HTTP checks**. Web client transports are stubbed; the TCP harness
  uses a running local server and mock payments. These do not establish live-provider behavior.
- Final web production build: `npm run build` in `apps/web` passed TypeScript checking and Vite
  compilation (**53 modules**, build phase **9.81s**) using the copied local esbuild executable.
- After updating final counts and finding statuses, the governance, blueprint-count and model-budget
  documentation selection passed **25 tests in 1.00s**. Its first run caught a removed limitations
  reference in the F-45 row (**1 failed, 24 passed**); the reference was restored and no test changed.
- CycloneDX **1.7 SBOM (59 components)** and SLSA **1.2** provenance generation/verification passed.
  The pinned `pip-audit==2.10.1` check of exported locked runtime/optional dependencies reported
  **no known vulnerabilities**. A location-only scan reviewed **216 changed text files** and
  found five synthetic test-fixture candidates; this is limited evidence, not a full secret scan.

F-65/F-67 use durable tenant/key ownership with owner-fenced `CLAIMED`, `EFFECTS_STARTED`,
`DISPATCH_STARTED`, `FINISHED`, and `CANCELLED` phases (ADR-0033, migration `0016`). Both workers
sweep bounded stale ownership records, retiring only demonstrably untouched executions. Fresh
authorization precedes key acquisition; completed replay validates the canonical request.
Guarded SQL cart claims require the identical Engine and a verified actual transaction. Missing
results after effects begin, ambiguous dispatch/refund outcomes, and unprovable partial inventory
effects remain fenced for reconciliation. A missing payment row or elapsed TTL never authorizes
another submission. Refund ORM tenant binding matches migration `0001` (ADR-0034).

Reproduce the PostgreSQL selection with a synthetic local database:

```powershell
$env:AGENTPAY_REQUIRE_POSTGRES_TESTS='1'
$env:POSTGRES_TEST_URL='postgresql://agentpay:agentpay_local_only@127.0.0.1:5432/agentpay_migration_test'
$env:AGENTPAY_TEST_POSTGRES_URL=$env:POSTGRES_TEST_URL
uv run pytest -q --tb=short apps/api/tests/integration/test_execution_ownership_postgres.py apps/api/tests/integration/test_refund_tenant_schema.py apps/api/tests/migrations/test_migration_0016.py apps/api/tests/unit/test_database_migrations.py
```

This run used Python 3.12.10 and the existing UV environment under the approved OpenCode temporary
directory. Ruff used the copied locked-version executable with `--no-cache` because of normal
tool/cache path access errors. Earlier local PostgreSQL/Redis and provider/model experiments are
historical evidence; no live Stripe/Razorpay call, deployed recovery, hosted CI rerun, or external
security assessment is claimed for this refresh. The repository now has **29 relational tables**,
**55 OpenAPI path templates**, and **57 operations**. TD-006–TD-009 record remaining module/runtime
consolidation, durable inventory ownership, budget windows, and running frontend/backend tests.

## Historical worker checkpoint — 2026-12-06

This checkpoint preceded the ownership/recovery and final review corrections above.
`uv run pytest -q --tb=short` passed **2007 tests, 8 skipped in 259.13s** after the delayed-claim
guard and F-99 cap validation correction, before the final provider-boundary guard. The expanded
retry, worker, migration, and runtime-parity suite passed **116 tests**. The final provider-boundary,
recovery, and parity selection passed **100 tests**; independent review passed **126 focused tests**.
Skips in the prior full run remain
one mock contract case, six opt-in live tests, and one PostgreSQL integration test whose local
connection timed out. No live Stripe or Razorpay requests were made.

`uv run mypy` passed across **428 source files**; locked Ruff lint and format checks passed across
**447 files**. Ruff ran with `--no-cache` using the previously copied locked-version executable
under the approved OpenCode temporary directory because the normal cache/tool path had access
errors. `git diff --check` passed. The UV environment was the existing external evidence environment.

Database-configured CLI workers persist reconciliation budgets/backoff in `reconciliation_retries`
(migration `0015`); claims reserve a slot before polling and fence late completions. Tests cover
worker/engine recreation, crashes, concurrent claims, timezone offsets, fresh per-payment leases,
claims expired during storage waits, integer-only retry caps, lease expiry during actual-reconciler
payment reload/provider-ID setup, tenant isolation, storage failures, and additive migration
round-trip. Both runtimes keep observing
`AUTHORIZED` until capture/failure within the same bounded budget. Defaults for custom/local
workers remain in-memory. ADR-0032 and the payment-timeout runbook describe retention, exhausted
budgets, and operational limits. F-65 stale checkout recovery and F-67 concurrent idempotency were
still open at this checkpoint. These earlier SQLite results did not verify live PostgreSQL behavior.

> **Historical evidence:** 2026-11-25 (Milestone G4). The table below is the component map;
> final verification counts are recorded at the top of this file.

Verified on this machine (Windows, PowerShell 5.1) with Python 3.12.10, Node v24.14.0, npm 11.9.0, uv 0.12.22,
ruff 0.16.10, mypy 2.4.0, pytest 9.1.1, hypothesis 6.168.5.

## What exists

| Component | State | Scope & Verification |
| --- | --- | --- |
| `pyproject.toml`, `uv.lock` | locked | Dependencies locked (including `sqlalchemy>=2.0.0`, `pyjwt[crypto]`), zero forbidden imports in domain |
| Monorepo layout (§9) | verified | `apps/api`, `apps/web`, `apps/worker`, `packages/*`, `scripts/`, `security/`, `tests/`, `docs/*`. |
| Version Control | active | Git initialized, provenance tracked |
| Domain: `Money` & ISO 4217 `currencies` | implemented | 57 ISO 4217 registry codes aligned with SIX Amendment 180 (`BGN` removed; `XTS` documented test-only exception `ESC-07`; 121 unsupported active codes documented in `gap-register.md`), integer decimal parsing (`from_decimal`), rational `ExchangeRate` (§122, §123, TD-002 resolved) |
| Domain: `ActionRequest` | implemented | Canonical lifecycle abstraction (§6, §7) |
| Domain: `Identity & Tenancy` | implemented | Tenant, User, Agent, AgentPermissions, Credential, TokenClaims, `JwtTokenValidator` (JWKS via SSRF filter, `RS256`/`PS256`/`ES256`/`EdDSA` allowlist, RFC 9449 DPoP with `dpop_proof_jtis`, 900s production agent lifetime cap), cross-replica revocation <= 5s, >= 128-bit dev API keys (§14, §15, §16, §49) |
| Domain: `Commerce & Evidence` | implemented | Merchant, Product, Variant, Inventory, Conflict Detector, persisted catalog evidence snapshots via `EvidenceRepository`, Open Prices catalog loader (`open_data_loader.py` + `synthetic_open_prices.json`, §30, §32) |
| Domain: `Cart` | implemented | `Cart`, `CartItem`, `CartStatus` single-merchant aggregate (ADR-0006); merge/remove/lifecycle invariants; atomic DB-level checkout claims (`CartRepository.claim_for_checkout`); pure domain (no imports beyond `errors`) |
| Domain: `Decision & Approval` | implemented | `JEVDecisionEngine` + `combine_with_advisory` deterministic policy priority (§2, §18, §29, §118), 9-field `ApprovalBinding` (ADR-0007), single-use atomic consumption (§20) |
| Domain: `Payments & Orders` | implemented | PaymentAttempt, Order (with persisted `cancellation_reason`), Idempotency, Saga compensation (§39, §41, §42) |
| Domain: `Audit Ledger` | implemented | SHA-256 hash chaining (`scripts/verify_audit_chain.py`), recursive sensitive field redaction (§29, §45) |
| Domain: `Safety & Protection` | implemented | Loop tracker, tool call budget, financial safety budget, `SqlAlchemyRateLimiter` (Migration `0009`) + in-memory `RateLimiter`, DB-backed emergency pause with 1s TTL and fail-closed shared-store outage handling (§52, §62, §64, §65) |
| Domain: `Tool Registry` | implemented | Fixed tool registry, ToolSpec/ToolDefinition, capability gating, risk classification; implemented tools execute against real data and unbuilt ones fail closed with `TOOL_EXECUTION_UNAVAILABLE` (§26, §27) |
| Domain: `Outbox & SecurityEvent` | implemented | `OutboxEvent` transactional lifecycle (§106), `SecurityEvent` abuse detection models, `ClientIpResolver` trusted proxy boundary (ADR-0009, §62, §63) |
| Application Layer | implemented | `AgentAuthorizationService`, `ApprovalService`, `PaymentReconciler`, `PurchaseOrchestrator`, `EventBus`, `AbuseDetector` |
| Resilience & SSRF Filter | implemented | `CircuitBreaker` (3-state machine), `RetryPolicy` (financial non-retryability), Outbound SSRF validator + `open_pinned_connection` (§60, §102, §103) |
| AI Model Gateway & Evaluation | implemented | `ModelGateway` with persistent thread pool (`F-24`), `TokenBudgetTracker`, fail-closed fallback, `corpus_v1.json` prompt-injection corpus (hash-only audit `F-25`), and versioned evaluation dataset (`dataset_v1.json`, §23, §117) |
| Background Worker Runtime | implemented | `OutboxDispatcher`, `BackgroundWorker` single-tick and loop execution with exponential backoff & max-retry quarantine in `apps/worker` and `apps/api/workers` (§104, §106) |
| Observability Subsystem | implemented | Zero-dependency OpenTelemetry-aligned `Tracer` (2,048-span ring buffer, W3C `trace_context.py`), `Meter`, structured JSON logs (`json_log_formatter.py`), `redaction.py`, OTLP HTTP exporter (`otlp_export.py`), and `GET /api/v1/metrics` (§47) |
| Supply Chain & Provenance | implemented | CycloneDX 1.7 JSON SBOM (59 components) & SLSA v1.2 Build Track provenance CLI generator (`scripts/generate_sbom.py --verify`), `.github/workflows/release.yml`, CI gitleaks / `pip-audit` / Trivy / CodeQL (§57, §130) |
| Protocol Adapters | implemented | ACP (`2026-04-17` checkout sessions), AP2 (`v0.2` PyJWT `ES256`/`ES384` mandate verification against per-tenant `AGENTPAY_AP2_TRUST_ANCHORS` per `BUG-06 Option A`), x402 (`v2` header codec + SSRF-pinned facilitator + fail-closed empty asset map `ESC-05`), UAP (`experimental internal format` `ESC-06`) mapping to canonical `ActionRequest` (§107, §108) |
| Developer SDK | implemented | Thin typed Python client (`from agentpay import AgentPay`, §109) |
| Web Control Center | implemented | `apps/web/`: 10-step inspectable pipeline, live API client integration (§14, §21, §66, §67), fail-closed approval grant→execute round-trip (§66), kill switch UI (§67), ARIA accessibility & keyboard navigation (§121) |
| Ports & Adapters | implemented | Thread-safe in-memory repositories, `StripeTestModeProvider`, `RazorpaySandboxProvider`, `MockPaymentProvider`, `WebhookIngestionService` with raw-byte HMAC-SHA256 & replay locks, `JEVDecisionEngine`, `MockDecisionEngine` |
| Relational Persistence (§49) | implemented | SQLAlchemy 2.0 models and tenant-scoped repositories (`infrastructure/database/`), 29 relational tables, Alembic migrations `0001_initial_schema` … `0016_execution_ownership`, SQLite and isolated local PostgreSQL ownership/schema/migration evidence recorded above |
| HTTP API, Webhooks & Serving | implemented | `RouteTable` + complete OpenAPI 3.2.0 (`docs/api/openapi.json`), `AsgiServingApp` (concurrency limit 503, read timeout 408, graceful lifespan), `ReadinessService` (`GET /api/v1/ready` and `GET /ready`), `Dockerfile`, `agentpay migrate`, `FileMountSecretProvider`, agent cart & checkout endpoints, HMAC-SHA256 webhooks (`POST /api/v1/webhooks/{generic,razorpay,stripe}`), Kill switch (`POST /api/v1/emergency/pause`), least-privilege `ApiTestClient` |
| Operational Runbooks | implemented | All named runbooks in `docs/runbooks/` plus `docs/operations/production-serving.md` and `scripts/restore_drill.py` (§133) |
| Engineering Journal | implemented | `docs/engineering/experiments.md`, `gap-register.md`, `gap-closure-report.md` (§87) |
| Security Assurance | implemented | OWASP ASVS 5.0.0 verification matrix (`docs/security/asvs-5.0.0-mapping.md`, `security/asvs/{asvs-v4-mapping.md,verification.yaml,exceptions.md}`), `standards-matrix.md` (with ASI01–ASI10), `threat-model.md` (§53) |
| Live Opt-In Suite | implemented | `apps/api/tests/live/` (`test_razorpay_live.py`, `test_stripe_live.py`, `test_models_live.py`) gated on `AGENTPAY_RUN_LIVE=1` + live-credential abort guard (`test_property_38_live_credential_guard.py`) |
| Standalone Packages | implemented | `packages/sdk`, `packages/protocol-types`, `packages/schemas`, `packages/test-utils` per §9 |
| Architecture Boundary Guard | verified | 15 tests enforce domain & application purity (§10) with zero external imports |

Verified command results (2026-11-25, Milestone M2d):

```text
uv run ruff format --check .                                               393 files already formatted (exit 0)
uv run ruff check .                                                        All checks passed! (exit 0)
uv run ruff check --select S .                                             All checks passed! (exit 0)
uv run mypy                                                                Success: no issues found in 374 source files (exit 0)
uv run pytest                                                              1417 passed, 8 skipped in 50.19s (exit 0)
uv run pytest --hypothesis-show-statistics apps/api/tests/unit/properties    90 passed in 14.95s (exit 0)
node --test tests/web.test.mjs                                             9 passed, 0 failed in 261.72ms (exit 0)
uv run python scripts/test_api_live.py                                     27 passed, 0 failed (exit 0)
uv run python scripts/verify_audit_chain.py --help                         Verified working (exit 0)
uv run python scripts/generate_sbom.py --verify                             CycloneDX 1.7 SBOM (59 components) & SLSA 1.2 Build Provenance verified (exit 0)
uv run python tests/adversarial/stress_test_client_privilege.py             passed (exit 0)
uv run python tests/adversarial/stress_test_concurrency.py                  passed (exit 0)
uv run python tests/adversarial/stress_test_m1_tenant_isolation.py          4/4 passed (exit 0)
uv run python tests/adversarial/stress_test_m2_durable_webhooks.py          passed (exit 0)
uv run python tests/adversarial/stress_test_m2_saga_concurrency.py          8/8 passed (exit 0)
uv run python tests/adversarial/stress_test_m3_sandbox_config.py            104/104 checks passed (exit 0)
uv run python tests/adversarial/stress_test_m4_approval_binding.py          passed (exit 0)
uv run python tests/adversarial/stress_test_m4_challenger_edge_cases.py     passed (exit 0)
uv run python tests/adversarial/stress_test_m6_shared_operational_controls.py passed (exit 0)
uv run python tests/adversarial/stress_test_m7_auth_deployment_profile.py   5/5 passed (exit 0)
uv run python tests/adversarial/stress_test_m8_sandbox_e2e_reconciliation.py passed (exit 0)
uv run python tests/adversarial/stress_test_model_gateway_resilience.py     6/6 passed (exit 0)
uv run python tests/adversarial/stress_test_money.py                        passed (exit 0)
uv run python tests/adversarial/stress_test_protocols.py                    70/70 passed (exit 0)
uv run python tests/adversarial/stress_test_ssrf_resilience.py              9/9 passed (exit 0)
uv run python tests/adversarial/stress_test_webhook_crypto.py               54 probes passed (exit 0)
uv run python tests/adversarial/stress_test_webhooks.py                     passed (exit 0)
```

Note on Docker:
- All **17/17 adversarial scripts** in `Makefile`/`.github/workflows/ci.yml` pass (`exit 0`).
- Docker Desktop Linux Engine daemon was stopped on this host during verification (`docker info` exited 1: `failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine`), so live `docker build` and PostgreSQL container restore drills were not re-executed in this pass (`docker compose config --quiet` exited 0).

The eight skips in that historical run were:
1 contract skip (`test_payment_provider_contract.py:380` — `MockPaymentProvider` does not validate positive minor units),
6 live opt-in skips (`apps/api/tests/live/` when `AGENTPAY_RUN_LIVE=1` is unset), and
1 unavailable-PostgreSQL skip (`test_round_trip_with_data.py`).

## Environment constraints

- `make` and `just` are **installed via winget but not on the default PATH**; prepend
  `C:\Users\ak612\AppData\Local\Microsoft\WinGet\Packages\ezwinports.make_Microsoft.Winget.Source_8wekyb3d8bbwe\bin`
  and the `Casey.Just` package bin directory, or use the `uv run` / `node --test` commands directly.
  `Makefile` and `justfile` exist and delegate to the verified commands (TD-003 resolved).
- `psql` is **not installed**; use `docker exec` into a Postgres container for live PostgreSQL validation.
- The default domain, application, API, protocol adapter, chaos, contract, data, and security suites remain hermetic with zero outbound network calls.
- The project directory is named `platfrom` (one `a`). That is the intended path.
- Shell is PowerShell 5.1: no `&&`, no heredocs.
