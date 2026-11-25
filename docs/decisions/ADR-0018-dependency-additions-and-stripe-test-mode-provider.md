# ADR-0018: Dependency Additions and the Stripe Test-Mode Provider

## Status

Accepted (2026-11-25, confirmed via Sentinel; amended for BUG-06 Option A). Originally proposed under the `production-readiness-gap-closure` spec (task 2.11; Requirements 1.6 and 24.1; design row ADR-0018 and component C14). Implemented and verified in `pyproject.toml`, `uv.lock`, and `apps/api/src/agentpay/adapters/payments/stripe_test_mode_provider.py` (`StripeTestModeProvider` over stdlib `http.client` + `open_pinned_connection`, with no Stripe SDK).

**Amendment (2026-11-25, BUG-06 Option A):** The optional unpinned Git `ap2.sdk` dependency considered in `ADR-0016` was **not** added to `pyproject.toml` or `uv.lock`. Instead, AP2 v0.2 mandate signature verification (`ES256`/`ES384` against per-tenant `AGENTPAY_AP2_TRUST_ANCHORS`, rejecting `verify_signature=False` and body `public_key`) uses the already-locked **`PyJWT[crypto]`** runtime dependency alongside SD-JWT SHA-256 disclosure digest verification in `Ap2MandateVerifier`.

This ADR does two things:

1. It records the §147 governance fields (purpose, owner, version, licence, security posture,
   update strategy) for the dependencies that ADR-0010, ADR-0012, ADR-0013, and ADR-0014 selected.
   It does not reopen those selections.
2. It decides how the Stripe test-mode provider is built: stdlib HTTPS through the SSRF filter,
   with no Stripe SDK.

## Context

### Runtime and dev dependencies today

`pyproject.toml` lists three runtime dependencies with lower bounds only (`alembic>=1.20.0`,
`psycopg[binary]>=3.2.0`, `sqlalchemy>=2.1.4`, lines ~8–12) and a `dev` dependency group
(`pytest`, `hypothesis`, `ruff`, `mypy`, lines ~18–24). Exact versions live in `uv.lock`, and CI
installs with `uv sync --frozen` (`.github/workflows/ci.yml` ~35). There are no optional extras.

Four accepted-pending ADRs add packages:

| Package | Added by | Kind | What the ADR already fixed |
| --- | --- | --- | --- |
| `PyJWT[crypto]` | ADR-0010 | runtime | Minimum **2.14.0**, because every PyJWT advisory it lists is fixed first in 2.14.0. `PyJWKClient` is not used. |
| `uvicorn` | ADR-0012 | runtime | Run with `--no-proxy-headers`; flags re-checked on each upgrade because Uvicorn is 0.x and "Beta". |
| `jsonschema` | ADR-0013 | dev only | Draft 2020-12 validator for the OpenAPI 3.2 schema test; no network at test time. |
| `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http` | ADR-0014 | optional `otel` extra | `>=1.45.2,<2`; only `otlp_export.py` imports `opentelemetry`; the default install does not include the extra. |

Each of those ADRs defers the pin, owner, licence, and update strategy to this one.

### Supply-chain tooling today

- **Dependabot** (`.github/dependabot.yml`) has one `pip` entry for `/` and one `npm` entry for
  `/apps/web`, both weekly. Whether the `pip` entry updates `uv.lock` was not checked for this ADR.
- **Vulnerability audit.** `scripts/dependency_audit.py` (~50–53) runs
  `uv export --frozen --no-dev --no-emit-project --format requirements-txt` and audits the result
  with a pinned `pip-audit==2.10.1` (~18). The export passes neither `--extra` nor `--all-extras`,
  and passes `--no-dev`. So once this ADR's additions land, the audit covers `PyJWT[crypto]` and
  `uvicorn`, but not `jsonschema` (dev) and not the `otel` extra.
- **SBOM.** `scripts/generate_sbom.py` (~54–61) builds the CycloneDX document from `uv.lock`.
- **No `CODEOWNERS` file** exists in the repository, although blueprint §9 lists one at the root.
  No dependency has a recorded owner today.

### Stripe in AgentPay today

There is no real Stripe adapter. What exists is a simulator (finding F-06):

- `InMemoryStripeSimulator` (`apps/api/src/agentpay/adapters/stripe_payment_provider.py` ~38) keeps
  PaymentIntents, idempotency keys, and refunds in dictionaries and makes no network call. Its
  docstring says so.
- Its constructor defaults `api_key` to `sk_test_placeholder_key_for_testing` (~47) and the webhook
  secret to `whsec_test_stripe_secret_32bytes_min` (~54).
- `create_payment` invents a `pi_stripe_<hex>` ID (~93) and returns `CAPTURED` when `auto_capture`
  is true (~94). No provider has confirmed anything.
- `parse_webhook_event` defaults a missing currency to `"INR"` (~297).
- `StripePaymentProvider = InMemoryStripeSimulator` (~306) keeps the old name importable, so the
  name suggests a real adapter.
- `AppConfig.from_env` maps `AGENTPAY_PAYMENT_PROVIDER=stripe` to `in_memory_stripe`
  (`config/config.py` ~320–321). `create_app` builds the simulator for both `IN_MEMORY_STRIPE` and
  `STRIPE`, falling back to the placeholder key when `STRIPE_API_KEY` is unset (`api/factory.py`
  ~493–500).

### The adapter the design points to

Design C14 says the Stripe provider uses "the stdlib HTTPS approach of `RazorpaySandboxProvider`".
Reading `apps/api/src/agentpay/adapters/razorpay_sandbox_provider.py`:

- It validates credentials in the constructor: `rzp_test_` prefix, minimum lengths, and a list of
  placeholder substrings (~37–49, ~116–153).
- `_request` calls `validate_outbound_url` before each request when no test transport is injected
  (~167–168), then sends with `urllib.request.urlopen(req, timeout=read_timeout_seconds)` (~193).
  `urlopen` resolves DNS again and follows redirects by default, so neither the pinned IP nor
  "redirects not followed" from the SSRF filter applies to the real request.
  `connect_timeout_seconds` is stored (~72) but never passed to the socket.
- A test `transport` callable can replace the network (~95–97, ~191–192). When it is set, SSRF
  validation is skipped (~168).
- A timeout on create returns a `PaymentAttempt` with status `UNKNOWN`, no provider ID, and
  `failure_reason="Gateway timeout; reconciliation required"` (~264–275). Timeouts are detected by
  searching the exception text for `"timeout"` (~265).
- A Razorpay order in status `created` or `attempted` is reported as `CAPTURED` when `auto_capture`
  is true (~285–287). A newly created order has no payment yet, so this infers payment success
  without provider evidence, which §41 forbids. This is not yet in the Gap_Register.
- A timeout in `get_payment` returns `Money(0, "INR")` (~322), and a missing currency defaults to
  `"INR"` (~338, ~501). Both conflict with §0.4 (no hard-coded `INR` in money handling).

The safe parts of that adapter are worth copying: no SDK, SSRF validation, a transport seam for
hermetic tests, credential validation in the constructor, secret redaction in errors (~218–222),
and `UNKNOWN` on timeout. The unsafe parts above must not be copied.

`apps/api/src/agentpay/security/ssrf.py` already has what the Razorpay adapter does not use:
`open_pinned_connection` (~346–370) and `PinnedHTTPSConnection` (~322–343) connect to the
validated IP and check TLS against the original host name, through `http.client`, which does not
follow redirects.

`RetryPolicy` (`infrastructure/resilience/retry.py` ~36–160) runs a call exactly once when
`is_idempotent=False` (~125–127) and retries only idempotent calls on `TimeoutError`,
`ConnectionError`, or `OSError`.

The `PaymentProvider` port (`application/ports/payment_port.py`) is synchronous and narrow:
`create_payment(tenant_id, intent_id, amount, idempotency_key)`, `get_payment(tenant_id,
attempt_id)`, `capture_payment(tenant_id, attempt_id)`, and `refund(tenant_id, attempt_id,
amount, reason)`. `refund` and `capture_payment` take no idempotency key. The reconciler calls
`get_payment(tenant_id, attempt_id)` with AgentPay's attempt ID, or a provider's optional
`reconcile_timeout(tenant_id, attempt_id)` if it has one, and rejects a result whose `attempt_id`
or `tenant_id` differs (`application/services/reconciliation_service.py` ~75–86).

## Problem

1. What owner, version constraint, licence, security posture, and update strategy does each new
   dependency have (§147), and how does an update get reviewed (§148)?
2. How does AgentPay call Stripe test mode so that:
   - live keys can never be used (§151, Requirement 24.5);
   - every create, confirm, capture, and refund carries an idempotency key that Stripe honours,
     that survives process restarts, and that carries no personal data (§42, Requirement 24.2);
   - a timeout never leads to a second charge (§43);
   - outbound traffic goes through the SSRF filter (§60);
   - no card data passes through AgentPay (§40);
   - payment success is read from Stripe, never assumed (§41)?

## Options

### Dependency pinning

1. **Exact `==` pins in `pyproject.toml`.** Every patch release needs a manifest edit, and it
   duplicates what `uv.lock` already does.
2. **Lower bound only, as today.** A major release with breaking changes is picked up by the next
   `uv lock --upgrade`.
3. **Lower bound plus a compatibility ceiling in `pyproject.toml`, exact versions in `uv.lock`
   (selected).**

### Stripe client

1. **Official `stripe` Python SDK.** Maintained by Stripe. Its retry option (`max_network_retries`)
   retries connection errors, timeouts, and some API responses such as 409, and generates
   idempotency keys for those retries. Its HTTP layer picks from urlfetch, requests, pycurl, or
   urllib, none of which go through AgentPay's SSRF filter without a custom client. It is one more
   runtime dependency with its own release cadence.
2. **Stdlib HTTPS through the SSRF filter (selected).** The same approach as
   `RazorpaySandboxProvider`, but on `open_pinned_connection` instead of `urlopen`.
3. **Stripe Checkout Sessions instead of PaymentIntents.** Stripe's PaymentIntents lifecycle page
   now recommends Checkout Sessions for most integrations. Checkout Sessions are built around a
   customer completing payment in Stripe's UI. The `PaymentProvider` port and Requirement 24 need
   server-side create, confirm, capture, and refund, which is the PaymentIntents API.

## Decision

### 1. Dependency register

"Latest" is the newest release on PyPI when this ADR was written. "Lock target" is what task 18.1
is expected to resolve; the version actually locked is whatever `uv lock` produces, recorded in the
task 18.1 commit.

| Field | `PyJWT[crypto]` | `uvicorn` | `jsonschema` | `otel` extra |
| --- | --- | --- | --- | --- |
| Kind | runtime | runtime | dev group | optional extra |
| Purpose | JWT/JWS validation for access tokens and DPoP proofs (ADR-0010) | ASGI server for production serving (ADR-0012) | Validate the generated OpenAPI 3.2 document in a contract test (ADR-0013) | OTLP/HTTP export of traces and metrics (ADR-0014) |
| Constraint in `pyproject.toml` | `PyJWT[crypto]>=2.14.0,<3` | `uvicorn>=0.54.0,<0.55` (no `[standard]` extra) | `jsonschema>=4.26.0,<5` | `opentelemetry-sdk>=1.45.2,<2`, `opentelemetry-exporter-otlp-proto-http>=1.45.2,<2` (from ADR-0014) |
| Latest / lock target | 2.15.1, uploaded 2026-09-28 | 0.54.0, uploaded 2026-09-25 | 4.26.0, uploaded 2026-01-07 | 1.45.2 for both, uploaded 2026-10-29 |
| Licence | MIT | BSD-3-Clause | MIT | Apache-2.0 (both) |
| PyPI publish attestation (deps.dev) | yes, verified | yes, verified | yes, verified | none listed for either package |
| PyPI `vulnerabilities` field | empty | empty | empty | empty |
| Owner | open question (no `CODEOWNERS`) | open question | open question | open question |

Notes on the ceilings:

- **PyJWT `<3`.** The floor is ADR-0010's advisory floor. A major release may change `decode`
  defaults, so it needs a deliberate review.
- **Uvicorn `<0.55`.** On a 0.x package a minor release can rename or change flags. ADR-0012
  depends on `--no-proxy-headers`, `--lifespan`, `--timeout-graceful-shutdown`, and the shutdown
  order, and says they are re-checked on each upgrade. A minor-version ceiling forces that review.
  The `[standard]` extra is not used: it adds packages (for example uvloop and httptools) that the
  single-worker layout behind a proxy does not need. Plain `uvicorn` uses `h11`.
- **jsonschema `<5`.** The test depends on the Draft 2020-12 validator API.
- **OpenTelemetry.** ADR-0014's `<2` stays, but the real range is narrower. The exporter pins
  `opentelemetry-proto` and `opentelemetry-exporter-otlp-proto-common` with `==1.45.2`, requires
  `opentelemetry-sdk~=1.45.2`, and pins two beta packages with `==0.66b2`. The SDK pins
  `opentelemetry-api==1.45.2` and `opentelemetry-semantic-conventions==0.66b2`. All
  `opentelemetry-*` packages therefore move together, in one update.

### 2. Transitive dependencies worth recording

Versions are what deps.dev resolved for the latest release; `uv lock` may choose differently.

| Package | Pulled in by | Resolved | Licence | Note |
| --- | --- | --- | --- | --- |
| `cryptography` | `PyJWT[crypto]` (requires `>=3.4.0`) | 50.0.2, uploaded 2026-09-30 | Apache-2.0 OR BSD-3-Clause | Compiled extension; does the actual signature checks. Attestation verified. Reviewed on update as if it were a direct dependency. |
| `cffi` | `cryptography` | 2.1.1 | MIT-0 | Compiled; no attestation listed. Brings `pycparser` (licence not checked). |
| `click` | `uvicorn` | 8.5.1 | BSD-3-Clause | Attestation verified. |
| `h11` | `uvicorn` | 0.16.0 | MIT | HTTP/1.1 parser on the request path; no attestation listed. |
| `referencing` | `jsonschema` | 0.37.0 | MIT | Attestation verified. `$ref` resolution must stay offline (ADR-0013). |
| `rpds-py` | `jsonschema` | 2026.9.1 | MIT | Compiled Rust extension; attestation verified. |
| `attrs`, `jsonschema-specifications` | `jsonschema` | 26.1.0, 2025.9.1 | not checked | Dev only. |
| `opentelemetry-exporter-http-transport`, `opentelemetry-exporter-otlp-common`, `opentelemetry-semantic-conventions` | `otel` extra | 0.66.0b2 | Apache-2.0 (the first checked) | Beta version numbers inside Production/Stable packages; no attestation listed. |
| `protobuf` | `opentelemetry-proto`, `googleapis-common-protos` | 7.36.2 (`>=6.33.5,<8`) | BSD-3-Clause | Compiled; parses OTLP responses; no attestation listed. |
| `googleapis-common-protos` | exporter | 1.76.0 | Apache-2.0 | Attestation verified, without a source repository. |
| `requests` | exporter | 2.34.2 | Apache-2.0 | Attestation verified. Second HTTP client in the process; it does not use the SSRF filter (accepted in ADR-0014 because the endpoint is operator configuration). |
| `certifi` | `requests` | 2026.10.23 | **MPL-2.0** | The only non-permissive licence found. MPL-2.0 is file-level copyleft; AgentPay neither modifies nor vendors certifi. Only installed with the `otel` extra. Licence acceptance is a human decision (see Human Escalation). |
| `urllib3`, `idna`, `charset-normalizer` | `requests` | 2.8.0, 3.20.0, 3.5.2 | not checked | |
| `typing-extensions` | SDK, API, exporter | 4.16.0 | not checked | Already in `uv.lock` (~731–733). |

Every licence checked is compatible with redistribution next to AgentPay's Apache-2.0 licence,
except that MPL-2.0 needs the human confirmation above. This is a reading of SPDX identifiers from
package metadata, not legal advice.

### 3. Update strategy (§148)

- **Lock first.** CI keeps installing from `uv.lock` with `--frozen`. No dependency changes without
  a lock change in the same commit.
- **One reviewed change per dependency set.** `PyJWT` and `cryptography` together; `uvicorn` with
  `h11` and `click`; `jsonschema` with its `referencing` tree; all `opentelemetry-*` packages
  together.
- **Review checklist per update.** The release notes and OSV/GitHub advisories since the locked
  version; the licence (unchanged or re-checked); the PyPI attestation (present or explained); the
  four gates in AGENTS.md §0.2; and the set-specific check below.
  - `PyJWT`/`cryptography`: the token-validation tests from task 19.x, including the
    algorithm-confusion and raw-JWK cases from ADR-0010.
  - `uvicorn`: re-read the settings page for the ADR-0012 flags, and run the task 21.3 test that
    the image command includes `--no-proxy-headers`.
  - `jsonschema`: the OpenAPI contract test (task 23.3).
  - `opentelemetry-*`: the export tests that run with `uv sync --extra otel` (ADR-0014).
- **Security updates** that fix an advisory affecting a used code path skip the weekly batch and are
  reviewed as soon as they are seen.
- **Audit coverage.** Task 18.1 must change `scripts/dependency_audit.py` so the export includes the
  `otel` extra (an optional extra can be installed in production), and add a second audit of the
  `dev` group (it runs in CI with repository access). Without this, the audit silently skips both.
- **Dependabot.** Task 18.1 confirms that the existing `pip` entry updates `uv.lock`. If it does
  not, the entry is changed so it does.
- **Pre-releases.** Task 18.1 confirms that `uv lock` resolves the `0.66b2` packages without a
  project-wide pre-release setting. Allowing pre-releases for every package is not acceptable.

### 4. Owners

There is no `CODEOWNERS` file, so this ADR cannot name owners. Proposed until a human decides: one
owner for the authentication set (`PyJWT`, `cryptography`), one for serving (`uvicorn`), one for the
API contract tooling (`jsonschema`), and one for observability (`opentelemetry-*`). The owner
approves updates for that set and answers advisories within an agreed time. Task 18.1 records the
names in this ADR and in a new `CODEOWNERS` entry for `pyproject.toml` and `uv.lock`.

### 5. Stripe test-mode provider

`StripeTestModeProvider` in `apps/api/src/agentpay/adapters/payments/stripe_test_mode_provider.py`
(design C14; the `adapters/payments/` package is new, existing providers sit directly in
`adapters/`). It implements `PaymentProvider`.

#### 5.1 Keys: test mode only

- The constructor accepts a key only if, after stripping whitespace, it starts with `sk_test_` or
  `rk_test_`. Stripe documents both as sandbox key prefixes (secret and restricted).
- A key starting with `sk_live_` or `rk_live_` raises `LivePaymentDisabledError`, in the
  constructor and in the Config_Validator (design CV-4, Requirement 24.5).
- Every other value is rejected with a credential error, including `pk_` (publishable), `sk_org_`
  (organisation-level), empty values, and values containing the placeholder substrings that
  `RazorpaySandboxProvider` already rejects (~37–49).
- **Restricted keys are preferred.** Stripe recommends restricted keys over secret keys, and the
  provider needs only PaymentIntents and Refunds write access. Design C14 and CV-3 accept only
  `sk_test_`; this ADR widens that to `rk_test_` (see Open Questions).
- The key is never logged, never placed in an exception message, and redacted from error bodies, as
  in the Razorpay adapter (~218–222).
- **Defence in depth.** Every PaymentIntent or Refund object in a response must have
  `livemode: false`. Any other value raises `LivePaymentDisabledError`, writes a security event,
  and leaves the attempt `UNKNOWN`.
- Live Stripe needs a new ADR and `live_payments_enabled` (§151). This provider never becomes the
  live provider by configuration alone.

#### 5.2 Transport

- **Fixed host.** The base URL is `https://api.stripe.com` and is not configurable. Each request is
  checked with `validate_outbound_url` using `SSRFConfig(allowed_schemes={"https"},
  allowed_hosts={"api.stripe.com"})`.
- **Pinned connection, no redirects.** The request is sent with `open_pinned_connection`
  (`ssrf.py` ~346), not `urllib.request.urlopen`. This connects to the IP that passed validation,
  checks TLS against `api.stripe.com`, and does not follow redirects. A 3xx response is an error.
- **Timeouts.** Connect timeout 5 s and read timeout 10 s by default, the same values as
  `RazorpaySandboxConfig` (~72–73), with both actually applied: the connect timeout on the socket
  for `connect()`, then the read timeout for the response. A total deadline per request stops a
  server that sends bytes slowly. Response bodies are capped at 1 MiB.
- **Headers.** HTTP Basic authentication with the key as the user name (Stripe's documented
  method); `Stripe-Version` set to a pinned version (5.6);
  `Content-Type: application/x-www-form-urlencoded`, because Stripe's v1 API takes form-encoded
  bodies; `Idempotency-Key` on every `POST` (5.3); and `traceparent` from the shared helper
  (design C11, Requirement 16.4). No `Idempotency-Key` on `GET`, where Stripe says it has no effect.
- **Retries.** Every `POST` runs through `RetryPolicy.call(..., is_idempotent=False)`, which means
  exactly once. `GET` requests may use `is_idempotent=True` with the policy's bounded backoff. No
  retry happens inside the provider after a `POST` fails.
- **Test seam.** A `transport` callable can replace the network for hermetic contract tests, as in
  the Razorpay adapter. Unlike that adapter, URL validation still runs when a transport is injected
  (with DNS resolution turned off), so the tests cover the host check.

#### 5.3 Idempotency keys

Stripe says a key is up to 255 characters, must not contain personal data, and is compared with
the original request's parameters. Stripe keeps keys for at least 24 hours and may prune them
afterwards. Stripe suggests V4 UUIDs or another high-entropy random string, and also documents
deriving the key from an application object, such as a cart ID. It says an application that
retries across process restarts must generate and keep one key per operation and send it on every
attempt.

A random V4 UUID would have to be stored separately and read back after a restart. AgentPay
already stores the caller's idempotency key on the `PaymentAttempt`, so the provider derives the
Stripe key from it instead:

```text
Idempotency-Key = "agentpay-v1-" + op + "-" + hex(SHA-256(JSON(["stripe", op, tenant_id, *parts])))

op      parts                                    key length
create  [idempotency_key]                        83
capture [payment_intent_id]                      84
refund  [payment_intent_id, amount, currency]    83
```

`JSON` is the compact array encoding (no whitespace between elements), the same delimiter-free
approach as ADR-0008's replay storage key. `amount` is the integer minor-unit value.

- **Refinement of design C14.** The design derives
  `"agentpay-" + hex(SHA-256(tenant_id + ":" + idempotency_key))`. Two changes are proposed. The
  JSON array removes the ambiguity of `":"` inside a tenant ID or key. The `op` component gives
  create, capture, and refund different keys, because Stripe rejects a key reused with different
  parameters. Task 33.2's property test covers the final form.
- **No personal data.** The raw AgentPay idempotency key is client-supplied and never sent to
  Stripe, in the key or in metadata. Only its hash is.
- **Refund limitation.** The port's `refund` has no idempotency key. Today every caller refunds the
  full captured amount as saga compensation (`application/use_cases/purchase_flow.py` ~1379,
  ~3305, ~3351), and the derived key deduplicates a repeated compensation correctly. Two genuine
  partial refunds of the same amount on the same PaymentIntent within 24 hours would share a key,
  and Stripe would replay the first instead of making the second. That fails towards less money
  moving, but it is wrong. Partial refunds need an idempotency key on the port (see Open
  Questions).

#### 5.4 Requests and status mapping

The body of each `POST` is a pure function of the method's arguments and the provider's
configuration, with no timestamps or random values, so a replay with the same key (5.5) carries the
same parameters.

- **`create_payment`**: `POST /v1/payment_intents` with `amount` (integer minor units), `currency`
  (lower case, as Stripe requires), `capture_method` set explicitly (`automatic_async` when
  auto-capture is on, otherwise `manual`), `payment_method_types[]=card`, and metadata
  `agentpay_tenant_id`, `agentpay_intent_id`, and `agentpay_ref` (the hash part of the create key).
  Stripe recommends a local identifier in metadata so webhook objects can be matched to local
  records. Under ADR-0008 the metadata tenant is only a hint and is never used to resolve a tenant.
  - If `STRIPE_TEST_PAYMENT_METHOD` is configured, the request also sends `payment_method` and
    `confirm=true`. The value must match `^pm_card_[A-Za-z0-9_]+$`, which covers Stripe's
    published test PaymentMethods such as `pm_card_visa`. Stripe's testing guide recommends these
    IDs over card numbers in server code.
  - Without it, the PaymentIntent stays in `requires_payment_method`, the attempt is `PENDING`, and
    the order is not confirmed (§41).
- **`capture_payment`**: `POST /v1/payment_intents/{id}/capture` only when Stripe reports
  `requires_capture`. A PaymentIntent already `succeeded` returns `CAPTURED` without a call.
- **`refund`**: `POST /v1/refunds` with `payment_intent`, `amount`, and metadata
  `agentpay_tenant_id`. AgentPay's free-text `reason` stays in AgentPay's audit and is not sent.
  The attempt moves to `REFUNDED` or `PARTIALLY_REFUNDED` only when Stripe reports the refund as
  succeeded, in the response or through the `charge.refunded` webhook.
- **`get_payment`**: `GET /v1/payment_intents/{id}`. The provider maps AgentPay's `attempt_id` to
  the PaymentIntent ID through `ProviderTransactionMappingRepository.find_by_attempt_id`, injected
  at construction. It returns the stored `attempt_id`, tenant, and amount, so the reconciler's
  equality check (~83) holds. It never puts a hard-coded currency or a zero amount on an attempt.

| PaymentIntent `status` | `PaymentStatus` |
| --- | --- |
| `requires_payment_method` | `PENDING`, or `DECLINED` if `last_payment_error` is set after a confirm |
| `requires_confirmation`, `requires_action`, `processing` | `PENDING` |
| `requires_capture` | `AUTHORIZED` |
| `succeeded` | `CAPTURED` |
| `canceled` | `FAILED` |
| any other value | `UNKNOWN` |

`CAPTURED` comes only from a `succeeded` status in a Stripe response or a verified webhook. It is
never set from a create call that did not return `succeeded`, unlike `InMemoryStripeSimulator`
(~94) and `RazorpaySandboxProvider` (~285–287). `requires_action` (for example 3-D Secure) cannot
be completed by an agent and stays `PENDING` until Stripe reports an outcome.

Response checks: the returned `amount` and `currency` must equal the request. A mismatch leaves the
attempt `UNKNOWN` and writes a security event instead of trusting either side.

| Outcome of a `POST` | Result |
| --- | --- |
| 2xx | Map the object as above |
| 402 (card error) | `DECLINED`; record the PaymentIntent ID if the error body includes it |
| 400, 401, 403, 404 | `InvalidPaymentError`; no attempt is recorded as charged |
| 409 (same key still executing) | `UNKNOWN`; reconciliation resolves it later with the same key |
| 429, 5xx, connection error, timeout, 3xx | `UNKNOWN`; reconciliation |

Timeouts are recognised by exception type (`TimeoutError`, `socket.timeout`), not by searching
exception text as the Razorpay adapter does (~265). Stripe treats a 5xx outcome as indeterminate,
so 5xx is `UNKNOWN`, not `FAILED`.

#### 5.5 Timeout and reconciliation (§43)

A create that ends `UNKNOWN` has no PaymentIntent ID yet, so there is nothing to `GET`. Stripe's
documented way to learn the outcome of a `POST` whose response was lost is to send the same request
again with the same idempotency key and the same parameters within 24 hours. Stripe then returns
the saved result (marked `Idempotent-Replayed: true`) instead of executing again. If the first
request never reached Stripe, this request is the first execution. Either way, at most one
PaymentIntent exists.

The provider implements the reconciler's existing `reconcile_timeout` hook
(`reconciliation_service.py` ~75–79):

1. If a provider mapping exists for the attempt, `GET` the PaymentIntent and map it.
2. Otherwise, if the original request is less than 24 hours old, send the identical create request
   with the identical key, once per reconciliation run.
   - A 2xx result is mapped and the provider mapping is written, so ADR-0008 can resolve the tenant
     for that PaymentIntent's webhooks.
   - A 409 leaves the attempt `UNKNOWN` for the next run.
   - A 400 saying the parameters do not match is a bug: the attempt stays `UNKNOWN` and an alert is
     raised.
   - A cached 5xx is treated like step 3.
3. After 24 hours, or if step 2 does not settle it, no `POST` of any kind is sent. The provider
   lists PaymentIntents created in the attempt's time window and matches `metadata.agentpay_ref`.
   Search is not used for this. Stripe says search data can lag by about a minute and should not be
   used for read-after-write, and search is not available to businesses in India.
4. If nothing matches, the attempt stays `UNKNOWN` for manual reconciliation under the runbook, and
   the order is never confirmed.

This is consistent with design C14 ("a timeout leads to a status query and never a second
create"). The replay in step 2 is a `POST`, though, so its acceptance is listed for checkpoint 3.

Rebuilding the request in step 2 needs the stored attempt's amount, intent ID, idempotency key,
and creation time. The hook receives only `(tenant_id, attempt_id)`, so the provider also takes a
read-only `PaymentRepository` at construction. The alternative, changing the reconciler to pass the
stored attempt, is an open question.

A capture or refund timeout has a PaymentIntent ID, so reconciliation is a `GET` of the
PaymentIntent, or a list of its refunds, followed by the same-key replay rule above if the outcome
is still unknown.

#### 5.6 Currency and amount checks

- The currency must be in the Currency_Registry, and the exponent is taken from it. No currency
  code is defaulted.
- Stripe expects amounts in the currency's minor unit, which equals the ISO 4217 exponent for most
  currencies. Stripe lists special cases. **ISK and UGX** are zero-decimal but must be sent as
  two-decimal values (5 UGX is sent as `500`). Sending AgentPay's ISO minor units unchanged would
  charge one hundredth of the amount. This provider rejects ISK and UGX with `UNSUPPORTED_CURRENCY`
  instead of converting, until a human approves a conversion table. HUF and TWD are charged as
  two-decimal values, which matches the registry (HUF has exponent 2, `domain/currencies.py` ~64);
  their payout rules do not affect charges.
- Stripe's create `amount` supports up to eight digits. Larger amounts are rejected before any
  request with `InvalidPaymentError`. Stripe's per-currency minimum charge is left to Stripe, which
  returns 400.
- Stripe's currency list is re-checked when the pinned API version changes.

#### 5.7 API version

The provider sends a pinned `Stripe-Version`. Stripe's versioning page listed **2026-11-18.endive**
as current when this ADR was written. Task 33.1 re-checks it and pins the version then current. The
test webhook endpoint used by the live suite must be created with the same version, because Stripe
sends webhook events in the endpoint's version or the account default. Stripe publishes
non-breaking monthly versions and a breaking major release twice a year. Moving the pin is a
reviewed change that also refreshes the Stripe fixtures (design C15 records the version per
fixture).

#### 5.8 Payment data minimisation (§40)

AgentPay sends no card number, CVC, expiry date, name, email, address, or Customer object. The only
payment method value it ever sends is a configured `pm_card_*` test ID. Metadata contains AgentPay
internal identifiers and a hash. Responses are stored only as the mapped `PaymentAttempt`,
`Refund`, and provider mapping, not as raw bodies.

#### 5.9 Webhooks and configuration

- Webhook verification is not part of this provider. It belongs to `StripeWebhookVerifier`
  (design C3, ADR-0008), which uses the signed body `id`.
- `AGENTPAY_PAYMENT_PROVIDER=stripe` maps to a new `stripe_test_mode` value, and `in_memory_stripe`
  stays an explicit opt-in that production refuses (design ~291, CV-2; task 33.3).
- New settings, each with a Config_Validator rule and an `.env.example` entry:
  `STRIPE_API_VERSION` (defaults to the pinned constant) and `STRIPE_TEST_PAYMENT_METHOD`
  (optional; must match the pattern in 5.4). `STRIPE_API_KEY` and `STRIPE_WEBHOOK_SECRET` already
  exist (`config/config.py` ~127–128).
- `InMemoryStripeSimulator` stays for hermetic tests. Removing the `StripePaymentProvider` alias
  (~306) is left to task 33.3, after searching for importers.

#### 5.10 Contract and live tests

- Task 33.4 runs the same `PaymentProvider` contract tests against `MockPaymentProvider`, the
  Razorpay providers, and this provider through its transport seam, using Stripe response bodies
  taken from Stripe's documentation or recorded in test mode (Requirement 24.3).
- The live sequence (Requirement 24.4: create, confirm with a published test PaymentMethod, webhook
  receipt, refund) is marked `live` and skipped unless `AGENTPAY_RUN_LIVE=1`, a test key, and
  `STRIPE_WEBHOOK_SECRET` are set (`pyproject.toml` marker ~92).

## Why

- **Ranges plus a lock** match the current `pyproject.toml` style, keep CI reproducible, and use
  ceilings only where a release could break a documented assumption (ADR-0010's decode rules,
  ADR-0012's flags, ADR-0014's SDK class use).
- **Recording transitive packages** matters because two of the security-critical parts are not the
  packages ADR-0010 and ADR-0012 named: `cryptography` performs the signature checks, and `h11`
  parses every request.
- **Stdlib HTTPS for Stripe** keeps all provider traffic on one reviewed path through the SSRF
  filter. The two Stripe behaviours AgentPay needs, form-encoded requests and an idempotency
  header, are small. The SDK's main convenience, automatic retries, is the behaviour §43 requires
  AgentPay to control itself.
- **Pinned connections** close the gap the Razorpay adapter leaves between validation and sending.
- **A derived idempotency key** follows a strategy Stripe documents, survives restarts without a new
  stored field, and gives the same-key replay in 5.5 something deterministic to resend.

## Consequences

- **`pyproject.toml` (task 18.1):** two runtime dependencies, one dev dependency, and the `otel`
  extra, with the constraints in section 1. `uv.lock` grows by the packages in section 2.
- **Scripts (task 18.1):** `dependency_audit.py` covers the `otel` extra and the `dev` group.
- **New file:** `CODEOWNERS`, once owners are named.
- **New code (tasks 33.1 to 33.4):** `adapters/payments/stripe_test_mode_provider.py`, a
  `stripe_test_mode` provider type, two settings, contract tests, and the live sequence.
- **Payment semantics:** none change for existing providers. The Stripe provider is stricter than
  the Razorpay adapter on capture inference, redirects, DNS pinning, and currency defaults.
- **Image size:** `cryptography`, `cffi`, and (with the extra) `protobuf` are compiled wheels. The
  ADR-0012 image must install wheels from the lock for its target platform.
- **Public API:** no route changes. `UNSUPPORTED_CURRENCY` is a new error code (no such code exists
  in `apps/api/src/` today). Task 33.1 checks whether it or `LivePaymentDisabledError` can reach an
  HTTP response and, if so, adds it to the OpenAPI document (ADR-0013).
- **Gap_Register:** the Razorpay observations in Context (capture inferred from order creation,
  `urlopen` after validation, unused connect timeout, `INR` defaults) should be recorded by the
  Bug_Hunt as new findings. This ADR does not fix them.
- **Domain purity:** unchanged. Everything here is in `adapters/`, `config/`, `scripts/`, and the
  manifest.

## Alternatives Rejected

- **Exact pins in `pyproject.toml`:** duplicates `uv.lock` and turns every patch into a manifest
  edit.
- **No ceilings:** a breaking major release of PyJWT or a flag change in Uvicorn would arrive
  through a routine `uv lock --upgrade`.
- **`uvicorn[standard]`:** more compiled packages for features the deployment does not use.
- **Stripe SDK:** see Option 1. Its retries can be turned off, but its HTTP client would still sit
  outside the SSRF filter, and it adds a dependency for a small amount of request code.
- **Checkout Sessions:** see Option 3.
- **Random V4 UUID keys:** need a new stored field to survive restarts and add nothing over a key
  derived from an already stored, already unique value.
- **Converting ISK and UGX amounts silently:** a hidden ×100 rule in one adapter is exactly the kind
  of money bug ADR-0002 exists to prevent. Rejecting is reversible; a wrong charge is not.

## Security Impact

Intended effects, none of them tested yet:

- Live Stripe keys fail at startup and in the provider constructor, and a live object in any
  response fails closed (§151).
- Stripe credentials only ever travel to `api.stripe.com` at a validated, pinned address, with no
  redirects (§60).
- A lost response on a financial `POST` never triggers a new request with a new key, so at most one
  PaymentIntent, capture, or refund exists per operation (§42, §43).
- No card data and no personal data reach Stripe from AgentPay (§40).
- Payment success is read only from Stripe (§41).
- New supply-chain surface: compiled packages (`cryptography`, `cffi`, `rpds-py`, `protobuf`), and
  OpenTelemetry packages without PyPI attestations. The audit and SBOM changes in section 3 make
  that surface visible; they do not remove it (§57).
- Residual risk: a test-mode key with broad permissions can still create and refund test objects in
  that sandbox. Restricted `rk_test_` keys limit that.
- Stripe offers agent-tagged restricted keys whose sensitive actions, including refunds, need
  approval in Stripe. That is a Stripe-side control and never replaces AgentPay's policy engine and
  approvals (§18, §20). It would also hold up automated compensation refunds, so it is not adopted
  here.

## Human Escalation

Under §139 and Requirement 29, the following are not decided autonomously:

- **Owners** for each dependency set, and the `CODEOWNERS` entries.
- **MPL-2.0 acceptance** for `certifi` in the optional `otel` extra (licence interpretation).
- **A currency conversion table** for Stripe's ISK and UGX special cases, if those currencies are
  ever needed.
- **Any move to live Stripe**, which needs a new ADR, `live_payments_enabled`, and the production
  credential process.

## Open Questions for Checkpoint 3

1. **Same-key replay as the §43 query.** Accept 5.5 step 2, in which reconciliation resends the
   identical create request with the identical key within 24 hours, as the provider query for a
   create whose response was lost?
2. **`rk_test_` keys.** Accept restricted test keys in addition to `sk_test_`, and amend design C14,
   CV-3, and the wording of Requirement 24.4 to match?
3. **Idempotency key form.** Accept the per-operation JSON-array derivation in 5.3 as a refinement
   of design C14, and update task 33.2's property accordingly?
4. **Reconciler input.** Should the provider read the stored attempt through an injected
   `PaymentRepository` (5.5), or should the reconciler pass the stored attempt to
   `reconcile_timeout`?
5. **Refund idempotency on the port.** Add an `idempotency_key` parameter to
   `PaymentProvider.refund` (all providers updated), so that partial refunds are safe? This changes
   payment semantics and would need its own ADR.
6. **`StripePaymentProvider` alias.** Remove it in task 33.3, so the name no longer suggests a real
   adapter?

## Revisit When

- A dependency in section 1 releases a new major version, or Uvicorn a new minor version.
- An advisory affects a locked version.
- The OpenTelemetry packages leave the `0.x` beta numbering for the semantic-conventions and
  transport packages, or start publishing PyPI attestations.
- Stripe changes its idempotency retention, key length, or replay behaviour, or publishes a new
  major API release.
- The `PaymentProvider` port becomes asynchronous or gains refund idempotency keys.
- Live Stripe payments are proposed.

## Sources

Checked when this ADR was written. Stripe documentation is paraphrased; content was rephrased for
compliance with licensing restrictions. One Stripe page (PaymentIntents lifecycle) contained text
addressed to coding agents; it was read as page content only, and its instructions were not
followed.

Packages (version, upload time, `vulnerabilities` from PyPI; licence, attestation, and dependency
graph from deps.dev):

- PyJWT: [PyPI JSON](https://pypi.org/pypi/PyJWT/json),
  [deps.dev 2.15.1](https://api.deps.dev/v3/systems/pypi/packages/pyjwt/versions/2.15.1)
- cryptography: [PyPI JSON](https://pypi.org/pypi/cryptography/json),
  [deps.dev 50.0.2](https://api.deps.dev/v3/systems/pypi/packages/cryptography/versions/50.0.2),
  [dependencies](https://api.deps.dev/v3/systems/pypi/packages/cryptography/versions/50.0.2:dependencies)
- uvicorn: [PyPI JSON](https://pypi.org/pypi/uvicorn/json),
  [deps.dev 0.54.0](https://api.deps.dev/v3/systems/pypi/packages/uvicorn/versions/0.54.0),
  [dependencies](https://api.deps.dev/v3/systems/pypi/packages/uvicorn/versions/0.54.0:dependencies)
- jsonschema: [PyPI JSON](https://pypi.org/pypi/jsonschema/json),
  [deps.dev 4.26.0](https://api.deps.dev/v3/systems/pypi/packages/jsonschema/versions/4.26.0),
  [dependencies](https://api.deps.dev/v3/systems/pypi/packages/jsonschema/versions/4.26.0:dependencies)
- opentelemetry-sdk: [PyPI JSON](https://pypi.org/pypi/opentelemetry-sdk/json),
  [deps.dev 1.45.2](https://api.deps.dev/v3/systems/pypi/packages/opentelemetry-sdk/versions/1.45.2),
  [dependencies](https://api.deps.dev/v3/systems/pypi/packages/opentelemetry-sdk/versions/1.45.2:dependencies)
- opentelemetry-exporter-otlp-proto-http:
  [PyPI JSON](https://pypi.org/pypi/opentelemetry-exporter-otlp-proto-http/json),
  [deps.dev 1.45.2](https://api.deps.dev/v3/systems/pypi/packages/opentelemetry-exporter-otlp-proto-http/versions/1.45.2),
  [dependencies](https://api.deps.dev/v3/systems/pypi/packages/opentelemetry-exporter-otlp-proto-http/versions/1.45.2:dependencies)
- Transitive packages on deps.dev:
  [cffi](https://api.deps.dev/v3/systems/pypi/packages/cffi/versions/2.1.1),
  [click](https://api.deps.dev/v3/systems/pypi/packages/click/versions/8.5.1),
  [h11](https://api.deps.dev/v3/systems/pypi/packages/h11/versions/0.16.0),
  [referencing](https://api.deps.dev/v3/systems/pypi/packages/referencing/versions/0.37.0),
  [rpds-py](https://api.deps.dev/v3/systems/pypi/packages/rpds-py/versions/2026.9.1),
  [opentelemetry-exporter-http-transport](https://api.deps.dev/v3/systems/pypi/packages/opentelemetry-exporter-http-transport/versions/0.66.0b2),
  [protobuf](https://api.deps.dev/v3/systems/pypi/packages/protobuf/versions/7.36.2),
  [googleapis-common-protos](https://api.deps.dev/v3/systems/pypi/packages/googleapis-common-protos/versions/1.76.0),
  [requests](https://api.deps.dev/v3/systems/pypi/packages/requests/versions/2.34.2),
  [certifi](https://api.deps.dev/v3/systems/pypi/packages/certifi/versions/2026.10.23)

Stripe:

- [Idempotent requests](https://docs.stripe.com/api/idempotent_requests): key length up to 255,
  V4 UUID suggestion, no sensitive data in keys, parameter comparison, keys prunable after
  24 hours, `GET` and `DELETE` need no key.
- [Advanced error handling](https://docs.stripe.com/error-low-level): retry the same key and
  parameters within 24 hours after a network error, then reconcile; 5xx outcomes are
  indeterminate; 409 for a key still executing; `Idempotent-Replayed` and `Stripe-Should-Retry`
  headers; deriving keys from an application object; keeping keys across restarts; local IDs in
  metadata.
- [API keys](https://docs.stripe.com/keys): `sk_test_`, `rk_test_`, `pk_test_` and live prefixes;
  restricted keys preferred over secret keys; organisation keys `sk_org_`; agent-tagged restricted
  keys with approval rules.
- [Authentication](https://docs.stripe.com/api/authentication): HTTP Basic with the key as user
  name, bearer alternative, HTTPS only.
- [API reference overview](https://docs.stripe.com/api): base URL and form-encoded request bodies.
- [Create a PaymentIntent](https://docs.stripe.com/api/payment_intents/create): `amount` in the
  smallest currency unit with up to eight digits, `capture_method` values and the
  `automatic_async` default, `confirm`, lower-case `currency`.
- [PaymentIntent lifecycle](https://docs.stripe.com/payments/paymentintents/lifecycle): status
  values and the Checkout Sessions recommendation.
- [Supported currencies](https://docs.stripe.com/currencies): minor units, zero-decimal currencies,
  ISK/UGX/HUF/TWD special cases, minimum charge amounts.
- [Versioning](https://docs.stripe.com/api/versioning): `Stripe-Version` header, current version
  2026-11-18.endive, monthly and twice-yearly releases, webhook endpoint versions.
- [Search](https://docs.stripe.com/search): not for read-after-write, about one minute of lag, not
  available to businesses in India.
- [Testing](https://docs.stripe.com/testing): `pm_card_*` test PaymentMethods preferred over card
  numbers in code; test keys required.
- [stripe-python README](https://github.com/stripe/stripe-python/blob/master/README.md):
  `max_network_retries`, retried conditions, automatic idempotency keys, selectable HTTP clients.

Repository:

- AGENTS.md §40, §41, §42, §43, §60, §147, §148, §151.
- ADR-0002, ADR-0008, ADR-0010, ADR-0012, ADR-0013, ADR-0014.
