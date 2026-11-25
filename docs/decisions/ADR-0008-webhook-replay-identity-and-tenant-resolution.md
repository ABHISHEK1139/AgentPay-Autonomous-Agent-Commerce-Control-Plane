# ADR-0008: Webhook Replay Identity, Tenant Resolution, and Secret Isolation

## Status

Accepted (2026-11-25, confirmed via Sentinel). Originally proposed under the `production-readiness-gap-closure` spec (task 2.1). Implemented and verified in `apps/api/src/agentpay/adapters/webhooks/`, `apps/api/src/agentpay/api/app.py`, and Alembic migration `0008_webhook_replay_identity`.

Covers findings F-01, F-02, F-03 (requirements.md) and F-19, F-20, F-29, F-30, F-31 (design.md), plus F-08 (`BoundedRecentKeys`). Implements Requirements 1.6, 3, 4, and 5.

## Context

AgentPay accepts payment webhooks on three routes in `apps/api/src/agentpay/api/app.py`:

| Route | Handler | Signature today | Dedup key today | Tenant today |
| --- | --- | --- | --- | --- |
| `POST /api/v1/webhooks/payments` | generic | HMAC over `raw_body` **or** `x-webhook-timestamp + "." + raw_body` (~1215–1275) | body `event_id`, else `x-webhook-id` header, else body `id` (~1284) | `x-tenant-id` header, else body `tenant_id` (~1279) |
| `POST /api/v1/webhooks/razorpay` | Razorpay | HMAC over `raw_body` | `x-razorpay-event-id` header first, then `x-webhook-id`, then body; a random UUID if all are absent (~1508–1566) | header, then payload notes (~1589) |
| `POST /api/v1/webhooks/stripe` | Stripe | `t + "." + raw_body` | `x-stripe-event-id` / `x-webhook-id` header before body `id` (~1838) | header, then metadata (~1900) |

Four defects follow from that table:

1. **Header-controlled replay (F-01, F-02, F-20).** The dedup key comes from headers the provider
   does not sign. An attacker holding one authentic delivery can resend the same signed body with
   a new `x-razorpay-event-id` (or `x-stripe-event-id` inside Stripe's 300 s window) and get a
   fresh dedup key.
2. **Cross-endpoint replay (F-01).** `create_app` wires the generic handler with
   `cfg.razorpay_webhook_secret` (`api/factory.py` ~632), and `from_env` copies
   `AGENTPAY_WEBHOOK_SECRET` into both provider secrets (`config/config.py` ~355–357). Because the
   generic handler also accepts a raw-body-only HMAC, an authentic Razorpay body can be replayed
   into `/api/v1/webhooks/payments` with any fresh `x-webhook-timestamp` and `x-webhook-id`. The
   freshness check is then applied to a timestamp nobody signed.
3. **Header-controlled tenant (F-03, F-19, F-30).** When no Provider_Mapping is found,
   `PaymentReconciler.reconcile_webhook_event` falls back to `find_by_attempt_id(tenant=<asserted
   tenant>, ...)` and otherwise proceeds with the asserted tenant
   (`application/services/reconciliation_service.py` ~138–195). `create_app` never builds
   `SqlAlchemyProviderTransactionMappingRepository`, so after a restart every mapping is gone and
   the header path is the only path (F-19). `find_by_provider_transaction` drops the provider filter
   when `provider` is empty (F-30). Threat model TM-02 already states the intended rule: tenant comes
   only from pre-persisted `(provider, provider_payment_id)` mappings.
4. **Responses that cause retry storms.** Duplicates return 409 `WEBHOOK_REPLAY_DETECTED` and
   unmapped events return 422 `UNRESOLVED_WEBHOOK_TRANSACTION`. Razorpay delivers at least once,
   retries non-2xx responses with backoff for 24 hours after event creation, and expects a 2xx
   within 5 seconds ([Razorpay webhook best practices](https://razorpay.com/docs/webhooks/best-practices/)).
   A non-2xx reply to an authentic duplicate or to a quarantined event therefore produces a day of
   further deliveries. The process-wide `_webhook_lock` (~295, ~1317) also serializes all webhook
   work, risking the 5-second deadline, and gives no exclusion across replicas (F-29).

## Problem

How should AgentPay decide that two webhook deliveries are the same event, which tenant an event
belongs to, and which secret verifies which route, so that:

- only provider-signed bytes influence dedup and tenant attribution,
- a signed body from one provider cannot be accepted by another route,
- each event has at most one financial effect across replicas and restarts, and
- authentic deliveries that must not be processed (duplicates, quarantined, ignored) stop the
  provider's retries?

## Options

1. **Keep the current handlers; tighten header parsing only.**
   *Rejected.* Any header-derived key stays attacker-controlled, and the reconciler's
   asserted-tenant branch stays reachable.

2. **Signed-content replay identity, mapping-only tenant, per-provider secrets, 2xx replay
   responses (selected).** Detailed below.

3. **As option 2, but keep 409 for duplicates and 422 for quarantine.**
   *Rejected.* Simpler for the existing tests, but every authentic duplicate or unmapped event
   triggers up to 24 hours of Razorpay retries, and replicas behind a load balancer turn those
   retries into repeated quarantine work and audit noise.

4. **Accept only provider-issued event IDs (`x-razorpay-event-id`) but require them to appear in
   the signed body.**
   *Rejected.* Razorpay does not put that ID in the signed body, so this rejects real traffic.

## Decision

### 1. Replay identity comes only from Signed_Content

Each route has its own `WebhookVerifier` (design C3) that verifies the signature over the exact
received bytes and only then derives a `ReplayIdentity(provider, account_id, key)` from the parsed
signed body. Headers never contribute to the identity.

| Route | Signed_Content | Replay key (from signed body) | Freshness | Missing fields |
| --- | --- | --- | --- | --- |
| Razorpay | raw body | `event` + entity ID + `created_at` | Reject `created_at` older than 86,400 s or more than 300 s in the future: 401 `EXPIRED_WEBHOOK_TIMESTAMP` | No entity ID or no `created_at`: 400 `INVALID_PAYLOAD` |
| Stripe | `t + "." + raw body` | body `id` | Existing window: 300 s past, 30 s future | No `id`: 400 `INVALID_PAYLOAD` |
| Generic | `x-webhook-timestamp + "." + raw body` only | body `event_id` | Existing window; the timestamp checked is the one that was signed | No `event_id`: 400 `INVALID_PAYLOAD` |

- **Razorpay entity selection** is by event family, so that one payment's refunds do not collide:
  `refund.*` uses `payload.refund.entity.id`; `payment.*` and `order.*` use
  `payload.payment.entity.id`, which is the "payment or refund entity ID" of Req 3.1. An `order.*`
  event without a payment entity has no canonical type (design C3), so it is answered `IGNORED`
  and keyed by `payload.order.entity.id` only so its duplicates are still recognised. This refines
  the design's "payment, else refund, else order" order (see *Points that refine design.md*).
- `order.paid` and `payment.captured` for one payment carry different `event` values and so have
  different replay identities. Both map to `payment.captured`. The second one reaches the
  reconciler, which today returns without a state change when the attempt is already `CAPTURED`
  (`reconciliation_service.py` ~293, code-reading). That guard, not the replay identity, is what
  keeps the pair to one financial effect, and Property 33 (task 6.12) must cover the pair.
- `account_id` is the signed body `account_id` (Razorpay) or `account` (Stripe), or `""`.
- **Storage key.** `ReplayIdentity.storage_key()` is the SHA-256 hex of the compact JSON array
  `[replay_identity_version, provider, account_id, *key_parts]`. A JSON array has no delimiter
  ambiguity, unlike the `f"{provider}:{account_id}:{key}"` string in the design. The 64-character
  key is stored in the existing `provider_webhook_events.event_id` column (`VARCHAR(128)`), so the
  existing unique constraint `uq_provider_webhook_events_provider_account_event` on
  `(provider, provider_account_id, event_id)` stays the cross-replica exclusion.
- **The generic route stops accepting raw-body-only signatures.** A signature that verifies over
  the raw body alone gets 401 `INVALID_WEBHOOK_SIGNATURE` (Req 3.5). The body `timestamp` fallback
  and the `x-webhook-id` and body `id` fallbacks for the event ID are removed.
- **Delivery metadata.** `x-razorpay-event-id` (and, for the other routes, `x-webhook-id` when
  present) is stored as `delivery_id` for operator correlation only (Req 3.2). It never affects
  dedup, tenant, or state.
- **No currency default (F-31).** A verifier never fills a missing currency. A missing currency
  stays `None` and the reconciler treats it as invalid input.

### 2. Tenant comes only from `provider_transaction_mappings`

`WebhookTenantResolver.resolve(provider, provider_payment_id, account_id)` returns
`Mapped(tenant_id, attempt_id)`, `Unmapped`, or `Ambiguous(count)`:

- The lookup key is `(provider, provider_payment_id)` from signed content, with
  `provider_account_id` as an additional filter when present. An empty provider is rejected (F-30).
- The reconciler's fallbacks are removed for webhook callers: no lookup by attempt ID, no lookup
  by `attempt_id` used as a provider transaction ID, and no use of a caller-asserted tenant. The
  reconciler branch that proceeds with an asserted tenant when no mapping exists is changed to
  quarantine, so no future caller can reintroduce F-03.
- `create_app` constructs `SqlAlchemyProviderTransactionMappingRepository` whenever `database_url`
  is set and passes it to both `PurchaseOrchestrator` and `AgentPayApiApp` (F-19).
- **Tenant hints** (`x-tenant-id` header, body `tenant_id`, Razorpay `notes.tenant_id`, Stripe
  `metadata.tenant_id`) are compared with the mapped tenant and never used for lookup. A missing
  hint is fine. Any differing hint quarantines the event with reason `TENANT_HINT_MISMATCH` and
  records a `SECURITY_ALERT` under the **mapped** tenant, the owner of the payment (Req 4.2).
- `Unmapped` and `Ambiguous` quarantine the event. The existing `SECURITY_ALERT` under tenant
  `SYSTEM` with actor `webhook_quarantine` is kept.
- **Generic route and provider names.** A generic delivery whose signed `provider` field names a
  provider that has a dedicated route (`razorpay`, `stripe`) is quarantined with reason
  `PROVIDER_ROUTE_MISMATCH` instead of resolving that provider's mappings. This extends design C4
  (see *Points that refine design.md*).

### 3. One secret per route

| Route | Secret variable | Notes |
| --- | --- | --- |
| Razorpay | `RAZORPAY_WEBHOOK_SECRET` | |
| Stripe | `STRIPE_WEBHOOK_SECRET` | |
| Generic | `AGENTPAY_GENERIC_WEBHOOK_SECRET` | New `AppConfig.generic_webhook_secret` field |

- `from_env` stops copying `AGENTPAY_WEBHOOK_SECRET` into the Razorpay and Stripe fields.
  `AgentPayApiApp` stops reading `os.environ` for secrets (today ~275–289) and stops falling back
  from a provider secret to the generic secret or to the payment provider's secret.
- **Validation** (design C6). In a Production_Like_Environment, two equal webhook secrets raise
  `ConfigValidationError` naming the variables (CV-5, Req 5.2). `AGENTPAY_WEBHOOK_SECRET` set while
  the active provider's own secret is missing raises `ConfigValidationError` naming the missing
  provider variable (CV-6, Req 5.4). Errors name variables, never values.
- **Legacy name.** `AGENTPAY_WEBHOOK_SECRET` is read only as a deprecated alias of
  `AGENTPAY_GENERIC_WEBHOOK_SECRET`, and only in `local` and `development`. The legacy
  `create_app(webhook_secret=...)` keyword sets the generic secret only.
- In `local`, `create_app` generates three distinct ephemeral secrets instead of one shared value.
- Rotation uses `RotatingSecret(current, previous, previous_valid_until)` from the
  `SecretProvider` port (design C3, Req 20.4), replacing today's comma-separated secret lists.

### 4. The generic route is not served in production

While `environment == production`, `POST /api/v1/webhooks/payments` returns 404
`ENDPOINT_NOT_FOUND`, the same envelope as an unknown route (Req 5.3). It stays available in
`local`, `development`, and `sandbox` for tests and integrations without a dedicated verifier.
Its route-table entry (ADR-0013) records this environment gate so the OpenAPI document matches.

### 5. Response contract

| Outcome | HTTP | Body | Stored event status | Effect on provider retries |
| --- | --- | --- | --- | --- |
| Processed | 200 | Existing reconcile result, `status: PROCESSED` | `PROCESSED` | Stops |
| Duplicate of a finished event | **200** | `{"status": "DUPLICATE", "provider": ..., "previous_status": ..., "request_id": ...}` | unchanged | Stops |
| Duplicate of an event still being processed | **409** | Error envelope `WEBHOOK_IN_PROGRESS` | unchanged (`PROCESSING`) | Continues, so the event is not lost if the first attempt fails |
| Quarantined (unmapped, ambiguous, hint mismatch, route mismatch) | **202** | `{"status": "QUARANTINED", "event_record_id": ..., "request_id": ...}` | `QUARANTINED` with the specific reason | Stops |
| Ignored (event type with no canonical mapping) | **200** | `{"status": "IGNORED", "reason": "IGNORED_EVENT_TYPE", "event_type": ...}` | `PROCESSED`, `last_error_code = IGNORED_EVENT_TYPE` | Stops |
| Bad signature, missing signature | 401 | `INVALID_WEBHOOK_SIGNATURE` | none | Provider decides |
| Stale or future timestamp | 401 | `EXPIRED_WEBHOOK_TIMESTAMP` | none | Provider decides |
| Signed body cannot yield a replay key | 400 | `INVALID_PAYLOAD` | none | Provider decides |
| Generic route in production | 404 | `ENDPOINT_NOT_FOUND` | none | n/a |
| Reconciler domain error | 4xx (unchanged) | existing error code | `FAILED` | Continues; later duplicates get 200 `DUPLICATE` with `previous_status: FAILED` |
| Transient reconciler failure | 500 (unchanged) | `RECONCILIATION_FAILED` | `FAILED`, transient code | Continues; the next delivery re-claims and reprocesses (existing `TRANSIENT_WEBHOOK_ERROR_CODES` rule) |
| Secret not configured | 500 (unchanged) | `WEBHOOK_SECRET_NOT_CONFIGURED` | none | n/a |

Rules that go with the table:

- The quarantine response body does not say *why* the event was quarantined. The reason is kept
  in the stored event and in the audit event, so the response gives no oracle about which tenant
  owns a payment.
- `previous_status` on a duplicate is the stored status of the first delivery (`PROCESSED`,
  `QUARANTINED`, `FAILED`). `IGNORED` events are stored as `PROCESSED` with reason
  `IGNORED_EVENT_TYPE`, so a duplicate of an ignored event reports `previous_status: PROCESSED`.
  `ProviderWebhookEvent.mark_processed` currently clears `last_error_code`, so the implementer adds
  a `mark_ignored` transition or a reason field rather than overloading the error code.
- `WEBHOOK_REPLAY_DETECTED` and the 422 `UNRESOLVED_WEBHOOK_TRANSACTION` response are retired on
  the webhook routes. `UNRESOLVED_WEBHOOK_TRANSACTION` stays as the stored quarantine reason and
  the `SECURITY_ALERT` reason.
- A delivery whose replay identity matches a stored event but whose `payload_hash` differs is
  answered as a duplicate (no second effect) and additionally records a `SECURITY_ALERT` with
  reason `WEBHOOK_PAYLOAD_MISMATCH`. Providers re-send identical bodies, so a mismatch under one
  identity is either a provider anomaly or tampering.

### 6. Processing order and concurrency

`WebhookIngestionService.ingest` (design C4) runs, after verification:

1. Fast path: `BoundedRecentKeys` contains the storage key: return 200 `DUPLICATE`. Only finished
   outcomes (`PROCESSED`, `QUARANTINED`, `IGNORED`, non-transient `FAILED`) are ever added to the
   cache, so a cache hit can never hide an event that still needs processing.
2. Durable claim: `claim_event(provider, account_id, storage_key, payload_hash, delivery_id)`.
   If the existing row is `PROCESSING`, return 409 `WEBHOOK_IN_PROGRESS`. If it is finished,
   remember the key and return 200 `DUPLICATE`. A transient `FAILED` row is re-claimed as today.
3. Unmapped event type: store as processed with `IGNORED_EVENT_TYPE`, return 200 `IGNORED`.
4. Tenant resolution and hint comparison (section 2); quarantine returns 202.
5. Reconcile with the mapped tenant only, then `mark_processed` and remember the key.

The process-wide `_webhook_lock` and the unbounded `_processed_webhook_events` set are removed
(F-29, F-08). The unique constraint on `provider_webhook_events` is the only exclusion, which
holds across replicas. The reconciler's monotonic payment-state guards stay as defence in depth.

The handlers also keep a second dedup layer today: after processing they save an
`IdempotencyRecord` with key `webhook:{event_id}` under the reconciled tenant, and before claiming
they look that key up under the **asserted** tenant (generic handler `api/app.py` ~1325–1340 and
~1416–1426; the Razorpay and Stripe handlers follow the same pattern, code-reading). Both the key
and the lookup tenant are attacker-influenced, so this layer is retired as a dedup check on the
webhook routes. It adds nothing once the durable claim is keyed by the signed-content storage key,
and a lookup keyed by a header tenant is exactly the pattern F-03 removes. Existing
`webhook:*` idempotency rows are left in place and expire under their normal retention.

### 7. Persistent data model (migration `0008_webhook_replay_identity`)

Additive and reversible:

| Table | Change |
| --- | --- |
| `provider_webhook_events` | Add `delivery_id VARCHAR(255) NULL` (unsigned header, metadata only). Add `replay_identity_version SMALLINT NOT NULL DEFAULT 1`. Rows written before the migration keep version 1 (header-derived IDs). Rows written by the new verifiers use version 2 (signed-content storage keys). |
| `provider_transaction_mappings` | No new index (see *Points that refine design.md*). Migration `0001_initial_schema` already declares `uq_provider_tx_payment` UNIQUE on `(provider, provider_payment_id)`, which is stricter than the three-column index in the design. The migration asserts that this constraint exists and aborts with a clear message if it does not, rather than creating or deleting anything. |

**Changeover window.** A version 1 row's `event_id` is a header or body ID, and a version 2 key is
a hash, so they never collide. A Razorpay retry of an event processed just before deployment would
therefore not be seen as a duplicate by the unique key alone. For 48 hours after deployment
(Razorpay's 24-hour retry window plus margin), the ingestion service also looks for a version 1
row whose `event_id` equals the delivery's legacy ID (the `x-razorpay-event-id` header for
Razorpay, the body `id` for Stripe, the body `event_id` for generic). A hit can only produce
200 `DUPLICATE`, never processing, so an attacker who controls the header can at most suppress
their own delivery. The window length is a configuration value, and the lookup is deleted in a
follow-up change once the window has passed in every environment.

## Why

- Only provider-signed bytes decide dedup, freshness, and tenant, which is the property F-01 to
  F-03 violate. Headers become metadata.
- The mapping table is written by AgentPay itself at payment creation, so tenant attribution rests
  on a record no external party can author (TM-02, §49, §50).
- Separate secrets plus a timestamp-bound generic format mean a Razorpay signature is never valid
  on another route, which closes cross-endpoint replay (Req 3.8) without per-route special cases.
- 2xx for finished duplicates, quarantine, and ignored events matches Razorpay's documented retry
  behaviour. Keeping 409 for in-flight duplicates preserves the at-least-once guarantee when the
  first attempt fails after a provider timeout.
- The database unique key is already the claim mechanism, so removing the process lock adds
  cross-replica correctness rather than removing a control.

## Consequences

- **Public API contract changes** on the three webhook routes (status codes and bodies above).
  The OpenAPI document (ADR-0013) declares 200, 202, 400, 401, 404 (generic, production), 409, and
  500 for each route, and the replay and quarantine bodies as schemas.
- **Code**: new `adapters/webhooks/` verifiers, `domain/webhooks.py` (`ReplayIdentity`),
  `application/ports/webhook_port.py`, `application/services/webhook_ingestion.py` and
  `webhook_tenant_resolver.py`, `infrastructure/caching/bounded_recent_keys.py`, and config fields.
  The three handlers in `api/app.py` shrink to verifier plus ingestion calls.
- **Configuration**: new `AGENTPAY_GENERIC_WEBHOOK_SECRET` and the rotation variables in design
  "Configuration additions". `.env.example` and `docs/operations/sandbox-runbook.md` (which today
  documents `AGENTPAY_WEBHOOK_SECRET` as the Razorpay secret, see `test_app_config.py` ~536–566)
  must be updated in the same change.
- **Operations**: quarantined events no longer trigger provider retries, so they need an operator
  or worker re-drive path once the mapping exists. Until that path exists, quarantined events are
  reviewed from `provider_webhook_events` and the `SECURITY_ALERT` audit trail.
- **Tests**: many existing tests change, listed below. Each changed test cites ADR-0008 and the
  finding ID in its docstring, and no assertion is removed (Req 1.7, task 6.7).
- **Docs**: the threat model TM-02 mitigation already describes the target. Its verification
  evidence list gains the new tests. `docs/engineering/known-limitations.md` gains the re-drive gap.

## Alternatives Rejected

- **409/422 for duplicates and quarantine** (option 3): triggers provider retry storms.
- **200 for every non-new claim, including in-flight ones** (the design's literal wording): if the
  first attempt fails after the provider has timed out and retried, the retry's 200 tells the
  provider the event was delivered, and the event is lost. See *Points that refine design.md*.
- **Hash the whole raw body as the replay key**: two Razorpay deliveries of one event are expected
  to be byte-identical, but any provider-side re-serialization would create a second identity and
  a second effect. A key built from named signed fields does not depend on byte layout.
- **Keep `AGENTPAY_WEBHOOK_SECRET` as a shared fallback**: one leaked secret would verify every
  route, which is the root of F-01.

## Security Impact

- Closes header-based replay (F-01, F-02, F-20), cross-endpoint replay (F-01), and header or
  payload tenant injection (F-03, F-19, F-30). Relevant baselines: OWASP API Security Top 10 2023
  API1 (BOLA), API6 (sensitive business flows), API8 (misconfiguration); ASVS 5.0 V11 and V13.
  These are *designed for* mappings, not test or certification claims (§108, §144).
- Mismatched tenant hints become `SECURITY_ALERT` events under the payment owner's tenant, giving
  that tenant visibility of attempted misattribution.
- No new cryptography. HMAC-SHA256 via `hmac` and `hashlib`, comparisons via `hmac.compare_digest`.
- Residual risk: anyone holding the generic secret in `local`, `development`, or `sandbox` can
  forge generic events for non-Razorpay, non-Stripe providers. The generic route is 404 in
  production and its secret is distinct from the provider secrets.

## Affected Existing Tests and Probes

Found by `grep` over `apps/api/tests/`, `tests/`, and `scripts/` for the webhook routes, direct
`reconcile_webhook_event` calls, the client helpers
(`post_webhook`, `post_razorpay_webhook`, `post_stripe_webhook`), `WEBHOOK_REPLAY_DETECTED`,
`UNRESOLVED_WEBHOOK_TRANSACTION`, `AGENTPAY_WEBHOOK_SECRET`, the provider-specific secret
parameters, and the event-ID headers. **None of these were run for this ADR.** Line numbers are
as read and will drift. Tests that only assert 401 for bad or missing signatures are unaffected,
because signatures are still checked before any payload field, unless they are also **PSEC**.

Change categories used below:

- **DUP**: 409 `WEBHOOK_REPLAY_DETECTED` becomes 200 `DUPLICATE`.
- **QUAR**: 422 `UNRESOLVED_WEBHOOK_TRANSACTION` becomes 202 `QUARANTINED`; the `details.status`
  assertion moves to the top-level body `status`.
- **XT**: a cross-tenant assertion that today returns 400 (`INVALID_PAYMENT` or
  `CROSS_TENANT_ACCESS_DENIED`) becomes 202 `QUARANTINED`, plus a `SECURITY_ALERT` when a mapping
  exists for another tenant.
- **MAP**: the test reaches the reconciler through the generic route using only the `x-tenant-id`
  header and `attempt_id`, with no Provider_Mapping. Under this ADR it would get 202 `QUARANTINED`.
  The fixture must seed a mapping and send `provider_payment_id` so the original expectation still
  holds; the expectation itself does not change.
- **RACE**: concurrency tests count `status_code == 200` (exactly one) and `== 409` (the rest).
  Duplicates are now also 200, so counts must use the body: exactly one `PROCESSED`, every other
  response `DUPLICATE` (200) or `WEBHOOK_IN_PROGRESS` (409), and the financial effect applied once.
- **RZP-TS**: a Razorpay payload has no `created_at` (now 400 `INVALID_PAYLOAD`) or a stale one
  (now 401 `EXPIRED_WEBHOOK_TIMESTAMP`). The fixture must add a fresh `created_at`.
- **RZP-ID**: Razorpay deliveries that differ only in body `id`/`event_id` or in the
  `X-Razorpay-Event-Id` header now share one replay identity, so later ones are 200 `DUPLICATE`.
- **RAW**: a generic delivery signed over the raw body alone becomes 401 `INVALID_WEBHOOK_SIGNATURE`.
- **SEC**: a configuration relies on `AGENTPAY_WEBHOOK_SECRET` feeding provider secrets, or sets
  two webhook secrets to the same value in a production-like environment; it now raises
  `ConfigValidationError`.
- **INT**: the test asserts on internal state that this ADR removes.
- **PSEC**: the fixture builds `AgentPayApiApp(webhook_secret=...)` without
  `razorpay_webhook_secret` or `stripe_webhook_secret` and posts to `/razorpay` or `/stripe`. Today
  the provider secrets fall back to `webhook_secret` (`api/app.py` ~275–288). Section 3 removes that
  fallback, so the handler returns 500 `WEBHOOK_SECRET_NOT_CONFIGURED` for any request that gets
  past the header-format checks. That includes the "invalid signature returns 401" tests, because
  the secret check (~1468, ~1790) runs before the HMAC comparison. Missing-header and Stripe
  expired-timestamp tests fail earlier and keep their 401 if the verifier keeps today's order. The
  fixture must pass distinct provider secrets; the client helpers then pick them up.
- **REC**: the test calls `PaymentReconciler.reconcile_webhook_event` directly with an asserted
  tenant and no Provider_Mapping (often with no mapping repository at all). Under design C4 step 6
  the reconciler returns `QUARANTINED` instead of applying the event. The fixture must wire a
  mapping repository and seed a mapping; the expected payment and order outcomes do not change.

The in-process client helpers in `api/app.py` shape most of these tests. `ApiTestClient.post_webhook`
(~4278) defaults `tenant_id="tenant_01"`, sends it as both the `x-tenant-id` header and body
`tenant_id`, and signs `ts + "." + raw body`. So generic-route tests are not **RAW** unless they
sign by hand, and every generic call carries a tenant hint. A seeded mapping for `tenant_01` keeps
the hint consistent. A test that passes another `tenant_id` without a matching mapping becomes
**XT** (hint mismatch). `post_razorpay_webhook` (~4337) signs the raw body and adds no event-ID
header unless the test passes one. `post_stripe_webhook` (~4395) signs `t + "." + raw body`. Both
sign with `app.webhook_secret` only when the app has no provider secret. Under this ADR the
handler then answers 500 `WEBHOOK_SECRET_NOT_CONFIGURED` whatever the helper signed, which is the
**PSEC** case. The helpers themselves need no change.

### `apps/api/tests/unit/test_webhooks.py`

The shared `_seed_test_env` (L36) seeds no Provider_Mapping, so most generic-route tests here are
**MAP**. It also builds `AgentPayApiApp(webhook_secret=...)` only (L42), so every `test_ap002_*`
test from L1182 to L1511 that posts to `/razorpay` or `/stripe` is also **PSEC**. Within that range,
`test_ap002_razorpay_webhook_invalid_signature_returns_401` (L1215) and
`test_ap002_stripe_webhook_invalid_signature_returns_401` (L1376) would get 500 instead of 401
without the fixture change. `test_ap002_razorpay_webhook_missing_signature_returns_401` (L1224),
`test_ap002_stripe_webhook_missing_signature_returns_401` (L1387),
`test_ap002_stripe_webhook_expired_timestamp_returns_401` (L1396), and the two
`*_cross_endpoint_rejection` tests (L1286, L1456) fail before the secret check and are unchanged.
The two `*_secret_rotation` tests (L1302, L1471) set the provider secret attribute directly and are
not PSEC. The `test_ap003_*` tests use `create_app`, which wires provider secrets, so they are not
PSEC either.

| Test (line) | Categories | Note |
| --- | --- | --- |
| `test_webhook_duplicate_replay_returns_409` (L179) | DUP, MAP | |
| `test_webhook_payment_captured_lifecycle` (L199), `..._failed_cancels_order_and_releases_inventory` (L234), `..._refunded_creates_refund_and_restocks` (L284) | MAP | |
| `test_webhook_nonexistent_payment_attempt_returns_400` (L366) | MAP or QUAR | With no mapping the result is 202. To keep testing the reconciler's 400 `INVALID_PAYMENT`, map a provider payment ID to a missing attempt. |
| `test_webhook_cross_tenant_access_fails_closed` (L378) | XT | 400 `INVALID_PAYMENT` becomes 202 |
| `test_direct_reconciler_webhook_transitions` (L391) | REC | Reconciler built with no mapping repository. The missing-`attempt_id` and unknown-type `pytest.raises` cases (L430, L434) also become `QUARANTINED` returns unless a mapping is seeded; unknown types are answered `IGNORED` by the ingestion service before the reconciler. |
| `test_direct_reconciler_state_machine_guards_and_idempotency` (L875) | REC | Calls at L892–923 with `{"attempt_id": ...}` only |
| `test_webhook_concurrent_20_threads_failed_prevents_inventory_theft` (L460), `..._captured_prevents_duplicate_capture` (L551), `..._refunded_prevents_double_restock` (L631) | RACE, MAP | |
| `test_webhook_successive_refunds_distinct_event_ids_preserve_inventory` (L708), `test_webhook_successive_failed_distinct_event_ids_preserve_inventory` (L768), `test_webhook_refund_rejected_on_non_captured_payment` (L822) | MAP | L822 keeps its 400 `INVALID_PAYMENT` only with a mapping |
| `test_b_wh_01_raw_bytes_hmac_verification` (L927) | RAW | Signs `raw_payload_bytes` alone. Keep the raw-byte intent by signing `ts + "." + raw bytes`, and add a companion assertion that the raw-only signature is rejected. |
| `test_b_wh_02_future_timestamp_skew_rejection` (L957) | MAP | Tolerated +10 s case |
| `test_b_wh_03_missing_tenant_rejected` (L983) | QUAR | |
| `test_b_wh_04_cross_tenant_event_replay_defense` (L995) | MAP, DUP | Second delivery (same body `event_id`, other tenant header) is 200 `DUPLICATE` |
| `test_b_rec_01_webhook_reconciliation_resolves_order_via_find_by_payment_attempt` (L1049) | MAP | Header tenant only; `prov_rec_01` has no mapping |
| `test_ap001_cross_tenant_assertion_fails_closed` (L1131) | XT | 400 `CROSS_TENANT_*` becomes 202 plus `SECURITY_ALERT` (`TENANT_HINT_MISMATCH`) under `tenant_01` |
| `test_ap001_unmapped_event_quarantined_returns_422` (L1159) | QUAR | `SYSTEM` alert assertion kept |
| `test_ap002_razorpay_webhook_valid_signature_success` (L1182) | RZP-TS, PSEC | |
| `test_ap002_razorpay_webhook_invalid_signature_returns_401` (L1215) | PSEC | 401 holds only once the fixture sets a Razorpay secret |
| `test_ap002_razorpay_webhook_unmapped_quarantine_returns_422` (L1233) | QUAR, RZP-TS, PSEC | |
| `test_ap002_razorpay_webhook_replay_defense_returns_409` (L1253) | DUP, RZP-TS, PSEC | |
| `test_ap002_razorpay_secret_rotation` (L1302) | RZP-TS, RZP-ID | Comma-separated secrets are replaced by `RotatingSecret`. The three deliveries differ only in body `event_id`, so they need distinct entity IDs or `created_at` values. |
| `test_ap002_stripe_webhook_valid_signature_success` (L1344) | PSEC | |
| `test_ap002_stripe_webhook_invalid_signature_returns_401` (L1376) | PSEC | 401 holds only once the fixture sets a Stripe secret |
| `test_ap002_stripe_webhook_unmapped_quarantine_returns_422` (L1407) | QUAR, PSEC | |
| `test_ap002_stripe_webhook_replay_defense_returns_409` (L1426) | DUP, PSEC | |
| `test_ap002_stripe_secret_rotation` (L1471) | rotation format only | Comma-separated secrets replaced by `RotatingSecret`; status codes unchanged |
| `test_ap003_durable_deduplication_restart_resilience_sqlite` | DUP, MAP, INT | Asserts `len(app2._processed_webhook_events) == 0` and `"mock::evt_durable_restart_01" in app2._processed_webhook_events`; these move to the `BoundedRecentKeys` API and the storage key |
| `test_ap003_durable_deduplication_concurrent_race_sqlite` | RACE, MAP | `results.count(200) == 1`, `results.count(409) == 9` |
| `test_ap003_duplicate_failure_inventory_safety`, `test_ap003_duplicate_refund_inventory_safety` | DUP, MAP | |
| `test_ap003_cross_provider_event_id_isolation` | RZP-TS, DUP | Stripe and Razorpay replays |

### Other unit tests

| File :: test (line) | Categories | Note |
| --- | --- | --- |
| `test_webhook_security_challenger.py` module docstring (L8, L10) | DUP, XT | Text only |
| `test_webhook_security_challenger.py::test_challenger_probe_3_expired_timestamps` (L166), `::test_challenger_probe_4_future_timestamps` (L191), `::test_challenger_probe_7_saga_compensation_and_audit` (L289) | MAP | Positive cases |
| `test_webhook_security_challenger.py::test_challenger_probe_5_replay_defense_and_concurrency` (L216) | DUP, RACE, MAP | The altered-payload case (L238–242) also triggers `WEBHOOK_PAYLOAD_MISMATCH` |
| `test_webhook_security_challenger.py::test_challenger_probe_6_cross_tenant_isolation_fails_closed` (L268) | XT | |
| `test_m9_worker_resilience.py::test_api_webhook_reconciliation_transient_retry_e2e` (L599) | MAP, DUP | Without a mapping the patched reconciler is never reached. r2 stays 200 `PROCESSED` (transient re-claim kept); r3 is 200 `DUPLICATE`. |
| `test_m6_security_hardening.py::test_f21_webhook_error_sanitization_no_exception_leakage` (L314) | MAP | Keeps 500 `RECONCILIATION_FAILED` only if the reconciler is reached |
| `test_zero_webhook_amount_regressions.py::test_zero_webhook_amount_is_rejected_without_payment_mutation` (L9) | MAP | Keeps 400 with a mapping. If zero-amount validation moves into the verifier, 400 holds without one. |
| `test_app_config.py::test_valid_sandbox_config` (L132), `::test_demo_seed_allowed_in_sandbox_with_override` (L289), `::test_documented_sandbox_runbook_configuration` (L536) | SEC | Sandbox with only `AGENTPAY_WEBHOOK_SECRET`; now raises naming `RAZORPAY_WEBHOOK_SECRET` (CV-6) |
| `test_app_config.py::test_factory_backward_compatibility` (L391) | SEC | Asserts `create_app(webhook_secret=...)` sets `config.razorpay_webhook_secret` (L401). Under section 3 the legacy keyword sets the generic secret only, so the assertion moves to `generic_webhook_secret`. |
| `test_m8_concurrency_saga.py::test_saga_webhook_reconciliation_multi_item_cart_failure` (L528), `::test_saga_webhook_reconciliation_multi_item_cart_refund` (L610), `::test_cumulative_partial_refunds_trigger_full_saga_compensation` (L698), `::test_reconcile_webhook_default_trace_id_audit_logging` (L818) | REC | Direct `reconcile_webhook_event` calls (L592, L675, L766, L791, L852, L873) with no mapping repository |
| `test_payment_providers.py::test_stripe_webhook_parsing_and_reconciliation` (L128) | REC | Direct reconciler call at L167 with no mapping repository |
| `test_app_config.py::test_production_accepts_explicit_cors` (L477) | SEC | Production with only `AGENTPAY_WEBHOOK_SECRET`. The rule that fires first (CV-6 here, or CV-2 under Req 8) must be confirmed when run. |
| `test_app_config.py::test_production_fails_on_unmigrated_database` (L494), `::test_production_succeeds_on_migrated_database` (L512) | SEC | Equal Razorpay and Stripe secrets (L505–506, L529–530) raise CV-5 before the schema check; fixtures need distinct values |
| `test_live_server_e2e.py` webhook test (L300–336) | MAP (to confirm) | Already signs `ts + "." + body`. Whether the live purchase writes a mapping for `provider_payment_id = "ch_mock_live_999"` must be confirmed when run. |

Checked and not expected to change: `test_app_config.py::test_webhook_handler_fails_closed_without_secret`
(L215, 500 `WEBHOOK_SECRET_NOT_CONFIGURED`), `test_api.py` (L451, non-object body gets 400).
`test_asgi_transport_regressions.py` (L44) posts to the generic route, but it monkeypatches
`handle_request` (L27) and only checks body framing and the 413 limit, so it never reaches the
webhook handler.

### `tests/adversarial/stress_test_webhooks.py` (AGENTS.md §0.2, "8/8")

The file's `_seed_test_env` (L51) seeds no mapping. The probe count stays 8; assertions change.

| Probe (line) | Categories | Note |
| --- | --- | --- |
| `probe_webhook_signature_forgery` (L101) | none | All 401 cases |
| `probe_webhook_timestamp_window` (L180) | MAP | Valid case expects 200 `PROCESSED` (L237) |
| `probe_webhook_replay_protection` (L249) | DUP, MAP | r2 (L267) and the modified replay r3 (L275); r3 also raises `WEBHOOK_PAYLOAD_MISMATCH` |
| `probe_webhook_cross_tenant_isolation` (L287) | XT | Expects 400 `INVALID_PAYMENT` (L300) |
| `probe_concurrent_replay_race` (L312) | RACE, MAP | 1×200 and 29×409 |
| `probe_saga_compensation_invariants` (L362) | MAP | |
| `probe_restart_resilience_durable_dedup` (L450) | DUP, MAP | L507–510 |
| `probe_multi_instance_concurrency_race` (L527) | RACE, MAP | 1×200 and 19×409 |

### Other adversarial probes (present in `tests/adversarial/`, not in the §0.2 list)

| File :: probe (line) | Categories | Note |
| --- | --- | --- |
| `stress_test_webhook_crypto.py::probe_raw_byte_integrity` (L464) | RZP-TS | Razorpay 200 `PROCESSED` cases (L499, L513) |
| `stress_test_webhook_crypto.py::probe_razorpay_timestamp_neutrality` (L867) | RZP-TS, DUP, RZP-ID | r2 (L901) is DUP. r3–r5 change only body `id`, so they share r1's identity and become 200 `DUPLICATE`; they need distinct `created_at` values to keep testing header-timestamp neutrality. |
| `stress_test_webhook_crypto.py::probe_stripe_timestamp_freshness_and_rotation` (L667) | rotation format | Comma-separated candidate secrets replaced by `RotatingSecret` |
| `stress_test_m1_tenant_isolation.py::probe_elimination_of_tenant_01_fallback` (L130) | QUAR, RZP-TS, PSEC | Three 422 assertions (L213, L260, L289). The file's app fixture (L69) sets only `webhook_secret`. |
| `stress_test_m1_tenant_isolation.py::probe_unmapped_provider_payment_id_quarantine` (L318) | QUAR, RZP-TS, PSEC | Also `details.status == "QUARANTINED"` (L354, L380) |
| `stress_test_m1_tenant_isolation.py::probe_cross_tenant_spoofing` (L475) | XT, RZP-TS, PSEC | Razorpay and Stripe expect 400 with `CROSS_TENANT` (L514, L572); generic hijack expects 400 or 422 (L597) |
| `stress_test_m1_tenant_isolation.py::probe_stored_mapping_correctness` (L619) | RZP-TS, PSEC | Razorpay 200 case (L756), Stripe 200 case (L838) |
| `stress_test_m2_durable_webhooks.py::probe_1_restart_resilience` (L59) | DUP | Generic (L123) and Stripe (L175) |
| `stress_test_m2_durable_webhooks.py::probe_2_multi_instance_concurrency_race` (L198) | RACE | Counts `WEBHOOK_REPLAY_DETECTED` (L278) |
| `stress_test_m2_durable_webhooks.py::probe_3_provider_event_namespace_isolation` (L308) | DUP, RZP-TS | Three replays (L430–441) |
| `stress_test_m2_durable_webhooks.py::probe_4_saga_compensation_invariants` (L462) | RACE | Concurrent failure and refund workers (L531, L610) |
| `stress_test_m2_durable_webhooks.py::probe_5_tampered_payload_and_account_partitioning` (L643) | DUP | Tampered replay (L698), account A/B replays (L783, L788), failed-event replay (L816, `previous_status: FAILED`) |
| `stress_test_m8_sandbox_e2e_reconciliation.py::run_probe_3_webhook_ingestion_and_order_confirmation` (L200) | RZP-TS, SEC | `created_at: 1700000000` (L295, November 2023) is stale; `X-Razorpay-Event-Id` (L301) becomes `delivery_id`; `AgentPayApiApp(webhook_secret=wh_secret)` (L274) no longer sets the Razorpay secret |
| `stress_test_m8_sandbox_e2e_reconciliation.py::run_probe_4_restart_resilience_and_replay_rejection` (L328) | RZP-TS, DUP, SEC | Replay at L431–437; secret wiring at L394, L427 |
| `stress_test_m7_auth_deployment_profile.py` production config (L46–47) and `run_probe_4_production_observability_auth_default` (L187) | SEC | Equal secrets in production; only `AGENTPAY_WEBHOOK_SECRET` in sandbox and production |

### Scripts

| File :: check (line) | Categories | Note |
| --- | --- | --- |
| `scripts/test_api_live.py` check 23 "HMAC-SHA256 Webhook Ingestion" (L465–502) | MAP (to confirm) | Generic route, header tenant, signs `ts + "." + body`. Whether the seeded purchase leaves a mapping for the webhook's payment ID must be confirmed when run. |
| `scripts/test_api_live.py` check 24 "Anti-Replay Webhook Defense" (L503–521) | DUP | Expects 409 `WEBHOOK_REPLAY_DETECTED` (L516) |

No existing test or probe calls the generic route with `environment == production`, and none posts
an unmapped event type through an HTTP handler, so the 404 and `IGNORED` outcomes have no current
test that changes; they get new tests (tasks 6.13 and the ingestion tests).

## Points that refine design.md (for acceptance)

These were found while writing this ADR. Each is a proposal; the user may accept or reject each
one at checkpoint 3. The design and tasks are not edited by this ADR.

1. **In-flight duplicates get 409 `WEBHOOK_IN_PROGRESS`, not 200 `DUPLICATE`.** Design C4 step 2
   returns `DUPLICATE` for any non-new claim and caches the key. If the first attempt is still
   running when Razorpay times out (5 s) and retries, a 200 to the retry marks the event delivered;
   if the first attempt then fails transiently, the event is lost. The same reasoning limits the
   cache to finished outcomes.
2. **Razorpay entity ID by event family.** The design takes the payment entity first. A
   `refund.processed` payload also carries the payment entity, so two partial refunds of one
   payment created in the same second would share an identity and the second refund would be
   dropped. This ADR uses the refund entity for `refund.*` events and the payment entity for
   `payment.*` and `order.*` events, matching Req 3.1. The order entity is used only for `order.*`
   events that carry no payment entity, which are `IGNORED`.
3. **No new unique index on `provider_transaction_mappings`.** Task 6.3 adds a unique index on
   `(provider, provider_payment_id, provider_account_id)`. Migration `0001_initial_schema` already
   declares `uq_provider_tx_payment` UNIQUE on `(provider, provider_payment_id)`, which is stricter.
   Adding the wider index is redundant, and replacing the existing one would weaken it. The
   `Ambiguous` branch stays as defence for the in-memory adapter.
4. **Changeover lookup for version 1 rows.** The design says old rows still block exact duplicates
   during the changeover. They do not under the new key format (section 7), so this ADR adds a
   time-boxed, suppress-only legacy lookup.
5. **JSON-array storage key** instead of a colon-joined string, to remove delimiter ambiguity.
6. **Generic route cannot resolve Razorpay or Stripe mappings** (`PROVIDER_ROUTE_MISMATCH`
   quarantine). Design C4 does not restrict which provider name a generic body may carry.
7. **`WEBHOOK_PAYLOAD_MISMATCH` security alert** when one identity arrives with a different
   payload hash. The design does not say what happens in that case.
8. **Retire the tenant-keyed `IdempotencyStore` webhook check** (section 6). The design does not
   mention this second dedup layer. Leaving it in place would keep a lookup keyed by the asserted
   tenant and a header-derived event ID on the request path.
9. **Direct reconciler callers change too.** Design C4 step 6 makes the reconciler quarantine when
   no mapping exists, whoever calls it. Today `reconcile_webhook_event` is called only from the
   three handlers in `api/app.py` (~1367, ~1657, ~1970), but several unit tests call it directly
   with an asserted tenant and no mapping. They are listed under **REC** below and need a seeded
   mapping, not a changed expectation.

## Open Questions

- **Permanent failures and out-of-order delivery.** A reconciler domain error stores `FAILED`, and
  later duplicates get 200 `DUPLICATE`, which stops retries. A `refund.processed` that arrives
  before `payment.captured` would fail its precondition and then never be retried. Requirement 22.6
  work must decide which reconciler error codes are transient (re-claimable) and which need an
  operator re-drive.
- **Re-drive of quarantined events.** Quarantine now stops provider retries. An event that arrives
  before its mapping is committed stays quarantined until something re-drives it. Whether the
  purchase path always persists the mapping before calling the provider must be confirmed in code,
  and a re-drive job is not in this spec's task list.
- **Stuck `PROCESSING` rows.** A replica that crashes mid-processing leaves a `PROCESSING` row, and
  every retry then gets 409 `WEBHOOK_IN_PROGRESS` until the 24-hour window ends. A stale-claim
  takeover (for example, `PROCESSING` older than a configured lease) should be decided before the
  ingestion service ships.
- **Razorpay body stability across retries.** The replay key assumes Razorpay re-sends the same
  `event`, entity ID, and `created_at` on every retry. This matches the documented at-least-once
  model, but it must be confirmed against the Provider_Fixture_Set or test-mode deliveries
  (Requirement 23) before this ADR is marked verified.

## Revisit When

- A provider adds a signed event ID to the body or a signed header (for example, an HTTP Message
  Signatures scheme per RFC 9421). The replay key should then use that ID.
- A dedicated verifier exists for every provider that uses the generic route, at which point the
  generic route can be removed from every environment.
- The changeover window has passed in every environment: delete the version 1 lookup.
- Quarantine volume in production shows the re-drive gap is causing lost events.
