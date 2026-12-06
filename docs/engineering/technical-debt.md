# Technical Debt Register

Every entry needs an id, a reason, an impact, and a planned resolution. An entry without a
resolution is a decision to accept the debt, and should say so explicitly.

## TD-001 — Blueprint §9 monorepo layout is not built

- **Reason:** creating empty directories would look like progress. Only the parts that hold real
  files exist.
- **Impact:** the repository does not yet look like its own specification. A new engineer may look
  for `apps/web` or `adapters/` and find nothing.
- **Resolution:** create each directory in the sprint that first needs it, with content. `apps/web`
  and `adapters/protocols` arrived with Sprints 10–11; `apps/api` and `tests/` contain production code.
- **Status:** **Resolved** (Monorepo structure fully initialized per §9 with workspaces, apps, and packages).

## TD-002 — `Money` does not model the minor-unit exponent

- **Reason:** the MVP is single-currency, and embedding an ISO 4217 exponent table in the domain
  core would hard-code currency knowledge (§122) and create a second thing to keep current.
- **Impact:** a currency whose smallest unit is not 1/100 (JPY, KRW) cannot be represented
  correctly. Formatting a JPY amount would be wrong by a factor of 100.
- **Resolution:** Resolved in Sprint 14 Milestone 2. Implemented pure standard library `CurrencyRegistry`
  in `apps/api/src/agentpay/domain/currencies.py` mapping ISO 4217 3-letter codes to their minor-unit exponents
  (0, 2, 3, 4) with zero third-party dependencies, preserving domain purity (§10). Enhanced `Money` with
  `exponent` property, zero-drift decimal formatting (`to_decimal_str`, `format_amount`), strict decimal parsing
  (`from_decimal`, `from_major`), and exact rational cross-currency exchange conversions (`ExchangeRate`, `convert`)
  with round-half-up integer scaling. Cross-currency operations fail closed without explicit rate.
- **Status:** **Resolved** (Sprint 14 Milestone 2; 100% verified via unit and Hypothesis property test suites).

## TD-003 — No `Makefile` or `justfile`

- **Reason:** `make` and `just` were not installed on the development machine, and a task runner
  that cannot run is worse than none.
- **Impact:** the commands were not discoverable from a single entry point; a new engineer had to
  read this file or `README.md`.
- **Resolution:** `make` and `just` are now installed (winget) and a `Makefile` and `justfile`
  were added, delegating to the verified `uv run` / `node --test` commands. `make all` (and
  `just all`) runs the full gate battery and was verified green.
- **Status:** **Resolved** (`Makefile`, `justfile`; verified via `make all` → 951 passed tests).

## TD-004 — No automated commercial security scanning in CI

- **Reason:** the pipeline originally ran only format, lint, type check, and tests. Commercial
  external scanning tools (Snyk, SonarQube, Prisma) were not integrated.
- **Impact:** no automated external evidence for secret scanning, dependency CVE risk, or binary
  analysis.
- **Mitigation in Sprint 12:** comprehensive internal adversarial harnesses (`test_adversarial_threat_harness.py`,
  `test_cryptographic_tamper_challenger.py`, `test_concurrency_stress_challenger.py`, `test_protocol_adversarial_challenger.py`)
  exercise all 14 Section 177 attack vectors directly in pytest.
- **Resolution:** Resolved. CI now runs a dedicated `security-scan` job with **gitleaks** (secret
  scanning, configured in `.gitleaks.toml`, verified 0 findings), **`scripts/dependency_audit.py`**
  (pip-audit against `uv.lock`, fails closed on any known advisory), and **Trivy** filesystem
  scanning (`aquasecurity/trivy-action@0.28.0`, HIGH/CRITICAL fail the build). CodeQL analysis
  runs in a separate workflow. These are open-source scanners, not the commercial tools named
  above; commercial scanners and external penetration testing remain deployment-owner items.
- **Status:** **Resolved** (CI `security-scan` job green; secret, dependency, and filesystem
  vulnerability scanning now automated).

## TD-005 — Repository is not under version control

- **Reason:** `git init` had not been run initially.
- **Impact:** no history, no review trail, no CI run history, and blueprint §85 commit conventions
  and §84 worktrees could not be followed. AI-generated-code provenance (§175) could not be recorded.
- **Resolution:** initialise git, commit the skeleton, and record provenance.
- **Status:** **Resolved** (Git repository initialized, provenance tracked).

## TD-006 — Two oversized files concentrate change risk

- **Reason:** `apps/api/src/agentpay/api/app.py` and
  `apps/api/src/agentpay/application/use_cases/purchase_flow.py` concentrate route dispatch
  and four long purchase entrypoints in two modules. Splitting them in
  the same batch as security fixes would have risked swapping one defect for another.
- **Impact:** every route or financial-pipeline change touches one of two files; review
  and merge risk is the highest in the repository. A second, already-diverged copy of
  the worker runtime (`apps/api/.../workers` vs `apps/worker/agentpay_worker`) and of
  the SDK client (`apps/api/.../client.py` vs `packages/sdk/...`) compounds the risk:
  fixes in one copy do not reach the other.
- **Owner:** API, application, worker, and SDK maintainers.
- **Planned resolution:** mechanically split (no behavior change) `app.py` into
  `api/routes/{approvals,carts,checkout,protocols,tools,catalog,emergency,well_known}.py`,
  `api/webhooks/{base,razorpay,stripe}.py`, `api/auth.py`, and `api/test_client.py`;
  split `purchase_flow.py` into `purchase/{single_purchase,cart_checkout,saga_pipeline,tool_executor}.py`
  behind a thin `PurchaseOrchestrator` facade; converge each duplicated copy to a single
  canonical implementation with the other as a re-export. Each split lands with full
  gate verification (`ruff`/`mypy`/`pytest` + adversarial suites).
- **Status:** **Open** — documented; security fixes are verified first, splits follow
  as separate small mergeable changes (§173).

## TD-007 — Inventory reservations lack durable execution ownership

- **Reason:** ADR-0033 fences execution before resource mutation and provider dispatch, but
  inventory repositories retain aggregate reserved counts rather than a durable record of
  each execution's acquired lines. A crash can interrupt a multi-line reservation.
- **Impact:** recovery cannot safely attribute every reserved unit to that interrupted
  execution. Such checkouts retain stock and spending allocations for operator review;
  automatically releasing aggregate quantities could release another checkout's inventory.
- **Owner:** Payments and inventory maintainers.
- **Planned resolution:** record a new ADR for tenant/execution/variant-bound reservation
  identities and atomic, idempotent reserve/release operations. Define transaction boundaries
  with daily-spend allocation before changing the checkout workflow. Require crash/restart,
  partial-line, retry, cross-tenant, and concurrent recovery tests on SQLite and PostgreSQL,
  plus migration and rollback evidence.
- **Status:** **Open** — bounded untouched-checkout recovery is implemented; automatic recovery
  of arbitrary partially acquired inventory remains outside that boundary.

## TD-008 — Rolling and monthly spending windows are not implemented

- **Reason:** `SpendingLimits` and the shared daily-spend ledger enforce per-transaction and UTC
  calendar-day limits. Earlier README claims described rolling 24-hour and monthly limits.
- **Impact:** a UTC midnight boundary starts a new daily bucket; it does not enforce a rolling
  24-hour cap. Operators cannot configure a monthly cap through the current model.
- **Owner:** Policy and payments maintainers.
- **Planned resolution:** agree on window semantics and record an ADR before extending policy,
  persistent allocation identities, or public configuration. Test window boundaries, timezone
  presentation, refunds, concurrent replicas, restart recovery, and migration compatibility.
- **Status:** **Open** — the README now states the implemented calendar-day behavior.

## TD-009 — Frontend authentication evidence uses HTTP stubs

- **Reason:** the Node.js client contract tests substitute `fetch` responses. They verify request
  headers and response handling but do not connect a rendered frontend to a running backend.
- **Impact:** passing web tests alone cannot establish deployed bearer-token validation,
  cross-tenant UI isolation, or end-to-end approval and emergency-control behavior.
- **Owner:** Frontend and integration-test maintainers.
- **Planned resolution:** add a small integration suite using synthetic credentials, the real
  local HTTP server, and an isolated test database; exercise token expiry, tenant changes,
  approval visibility, unavailable services, and emergency controls. Keep existing fast contract
  tests and distinguish this local evidence from deployment validation.
- **Status:** **Open** — README claims now distinguish stubbed tests from running integration.
