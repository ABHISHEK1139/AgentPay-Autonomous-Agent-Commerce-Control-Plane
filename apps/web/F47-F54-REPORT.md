# F-47 / F-54 implementation and regression evidence

Date: December 1, 2026. Scope: web only. The root agent recorded the design and ADR-0023 before substantive production writes. Preexisting partial API-client and nullable-type changes were retained and completed; no backend, shared documentation, dependency manifest, or lockfile was changed by this workstream.

## Result

- The connection form requires an explicitly entered API URL, tenant, and bearer token. Credentials remain in memory; the input is cleared after submission, and sign-out, workspace changes, and unmount clear the service credential and live data. Unsigned live mode makes no request and displays `Not signed in`.
- Approvals, emergency status, metrics, and catalog load independently and show explicit loading/unavailable states. Live reads reject network failures, HTTP errors, invalid JSON, missing collections, and malformed state. Successful server-confirmed empty collections remain valid. No offline fixtures, cached approvals, invented unpaused/healthy state, or empty-catalog fallback is returned.
- Scenario execution and buyer/merchant/organization/security fixture dashboards are demo-only. Live panels explicitly state which endpoints are unavailable. All eight demo scenarios still complete locally without credentials or network calls.
- Sparse approval records retain only supplied facts. Missing risk, trust, evidence, limits, dates, conflicts, and recommendations render as `Unknown`. Execution is disabled when its binding is incomplete. Approval grants must have an explicit matching server status before execution. Failed/uncertain decisions require a refreshed queue; a connection change cannot carry a grant into execution under a replacement token.
- Live emergency mutations omit browser-asserted operator IDs. The backend already derives actor identity from the credential and rejects mismatched supplied IDs; the previous UI's demo IDs made otherwise valid live actions fail. Demo attribution remains local. Emergency operator/scope claims are now based on the response.
- One shared formatter handles approval totals and policy amounts, buyer/merchant/organization amounts and summaries, scenario cards, and the pipeline. It uses the full active ISO snapshot plus the backend registry's documented XTS exception, preserves exact safe integer fractions, and marks unknown currencies as raw minor units.

## Commands and observed outputs

| Stage | Command / target | Observed result |
| --- | --- | --- |
| Initial supplied code and tests | `node --test tests/web.test.mjs apps/web/tests/f47_f54.test.mjs` | 13 tests: 6 passed, 7 failed |
| Expanded regressions before production edits | `node --test tests/web.test.mjs` | 23 tests: 8 passed, 15 failed |
| Initial clean baseline reproduction | `node --test apps/web/tests/f47_f54.test.mjs` | 14 tests: 0 passed, 14 failed |
| Added mutation-lifecycle regressions before their fixes | `node --test --test-name-pattern='between awaited phases\|requires a fresh queue' apps/web/tests/f47_f54.test.mjs` | 2 tests: both failed |
| Added server-derived-operator regression before its fix | `node --test --test-name-pattern='derive operator identity' apps/web/tests/f47_f54.test.mjs` | 1 test: failed |
| Final root forwarder | `node --test tests/web.test.mjs` | 26 tests: 26 passed, 0 failed, 0 skipped |
| Final standalone regressions | `node --test apps/web/tests/f47_f54.test.mjs` | 17 tests: 17 passed, 0 failed, 0 skipped |
| Final web package build | `npm run build` in `apps/web` | `tsc && vite build` passed; Vite 6.4.4, 53 modules transformed |
| Final clean baseline reproduction | `node --test apps/web/tests/f47_f54.test.mjs` | 17 tests: 0 passed, 17 failed; all assertion failures |
| Patch check | `git diff --check -- apps/web tests/web.test.mjs` | Exit 0; Git printed existing LF-to-CRLF notices |

The clean baseline was `C:\Users\ak612\AppData\Local\Temp\agentpay-launch-baseline-20261201`. Only the regression suite, render harness, and ISO test snapshot were copied there. `AGENTPAY_WEB_TEST_DEPENDENCIES` pointed to the primary worktree's existing web package so React and TypeScript could be reused without installing dependencies or editing baseline production files. `git diff --name-only` in that worktree stayed empty. The baseline retained other agents' untracked Python regression tests.

Final baseline output: `C:\Users\ak612\AppData\Local\Temp\agentpay-web-baseline-final-red-20261201.log` (UTF-8). Earlier red-run logs are `agentpay-web-current-red-20261201.log` and `agentpay-web-baseline-red-20261201.log` in the same temporary directory (PowerShell's default UTF-16 encoding).

A late build correctly failed once with TS6133 after removing live use of the resume operator parameter. Marking the retained compatibility parameter unused fixed it; the final build above passed.

## Written justification for existing test changes

No existing test was deleted or renamed. All existing ARIA/keyboard, CSP, bearer/tenant/custom-header, server-confirmed identity, grant-before-execute, execution-error propagation, and no-success-on-network-failure assertions remain.

1. **Default tenant:** expecting `tenant_01` encoded F-47. The initial tenant is now empty, and live tests explicitly supply their known tenant. Missing-tenant regressions prove no fetch occurs.
2. **Offline fallbacks:** expecting an offline emergency Boolean, seeded approvals, or healthy metrics encoded F-47. Those assertions now require rejection. Successful empty server queues/catalogs have separate checks, so failure is not confused with a legitimate empty collection.
3. **Fabricated sparse facts:** the old integration test required numeric policy limits, an array of risk factors, a SKU, and an advisory rationale even when none was in the response. These are now null/Unknown. Added SSR tests prove sparse and minimal records render safely and do not become trusted/verified or acquire fake evidence.
4. **Live approval setup:** earlier live decision tests operated on a demo approval preseeded in the client. They now first retrieve an explicit server-returned approval with the same action, amount, resource, and variant needed by their original grant/execute assertions. Rejection, self-asserted-approver omission, and execution-error checks remain intact.
5. **JPY/ISK:** the initial JPY regex could match the `1` prefix of `1,000`; the ISK test expected approximately one krona from 1,234 minor units. ISO Table A.1 gives both exponent zero: 1,000 JPY minor units is 1,000 JPY, and 1,234 ISK minor units is 1,234 ISK. Assertions now compare the entire numeric value independently of ICU's symbol/code. The test parser also accounts for symbols containing periods (for example `Cg.`) and a negative sign appearing before the currency code.
6. **Unknown codes:** the raw-unit expectation now includes an explicit `unknown currency` marker, as required by §2.22; it retains the original code and units rather than assigning exponent two.

The pinned official test snapshot was retrieved December 1, 2026 from SIX's ISO 4217 Table A.1 XML, published September 17, 2026. Its source URL is recorded in the snapshot. Every backend registry entry is tested for parity. The backend's deliberate XTS synthetic exponent 2 (ESC-07) is preserved rather than silently redefining that exception. Other ISO entries with `N.A.` minor units are shown raw with a marker.

## Files

- [API client](src/services/api.ts), [shared currency formatter](src/services/money.ts), and preexisting nullable [approval](src/types/approval.ts) / [emergency](src/types/emergency.ts) types.
- [Connection and panel UI](src/app/App.tsx), [navigation](src/components/layout/Navbar.tsx), [approval context](src/features/approval/ApprovalContextView.tsx), [queue](src/features/approval/ApprovalList.tsx), [approval modal](src/features/approval/ApprovalModal.tsx), [emergency banner](src/features/emergency/EmergencyBanner.tsx), [kill switch](src/features/emergency/KillSwitchButton.tsx), and [emergency modal](src/features/emergency/EmergencyControlsModal.tsx).
- [Buyer](src/features/dashboard/BuyerArea.tsx), [merchant](src/features/dashboard/MerchantArea.tsx), [organization](src/features/dashboard/OrgArea.tsx), [scenario card](src/features/scenarios/ScenarioCard.tsx), and [pipeline](src/features/pipeline/PipelineVisualizer.tsx) currency sites.
- [Existing tests](tests/web.test.mjs), [F-47/F-54 behavioral suite](tests/f47_f54.test.mjs), [in-memory TSX/App harness](tests/renderHarness.mjs), [ISO snapshot](tests/iso4217-active.snapshot.json), and [root forwarder](../../tests/web.test.mjs).

## Limits

- The verification uses real API-client methods, rendered React views, and actual App event/effect handlers with mocked HTTP and an in-memory TSX harness. It is not a browser automation run and did not contact a deployed HTTP service or move money.
- Full OIDC sign-in remains the permitted follow-up; this implementation accepts an existing bearer credential.
- Missing live dashboard/pipeline endpoints are explicitly unavailable. Metrics and catalog are displayed only when their own server calls succeed.
- Existing strict CSP is preserved. The shipped policy permits same-origin and local development API destinations; deployments using another origin must configure the deployment policy and CORS appropriately. No permissive CSP change was introduced.
- The active ISO snapshot is dated and will need deliberate maintenance when the standard changes. The formatter does not expand backend payment acceptance to additional currencies.

## Follow-up verification — December 2, 2026

The live-client changes added after the December 1 report were tested before production edits. On the pre-fix client, `node --test tests/web.test.mjs` reported **34 tests: 26 passed, 8 failed**. The eight failures were the seven F-47 regressions for responses returned after credentials changed and the F-47 regression for malformed metrics `status` values.

After adding post-await connection-version checks to the live API methods and validating metrics status, the same root-forwarder command reported **34 tests: 34 passed, 0 failed, 0 skipped** (duration 891.6286 ms). This includes the existing demo, approval, panel-unavailable, currency/exponent, ARIA, and keyboard regressions.

`npm run build` in `apps/web` completed its TypeScript (`tsc`) check, then failed during Vite/esbuild startup: native path access was denied while reading `../../../../../../..`, and Vite could not resolve the absolute `vite.config.ts` path. `npm run build -- --configLoader runner` in `apps/web` subsequently passed (December 2, 2026): TypeScript check passed and Vite 6.4.6 transformed 53 modules and built in 1.38 seconds. This supported config-loader option avoids the default bundled-loader native parent-folder access failure; the earlier default-command failure record remains accurate.
