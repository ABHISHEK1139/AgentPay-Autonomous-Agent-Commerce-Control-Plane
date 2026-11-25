# Webhook Verification & Identity Mapping Specification

> **Document Status**: Production Security Standard (`ADR-0008`, Updated Milestone M2d)  
> **Governing Specifications**: `ADR-0008`, `AGENTS.md` (§40, §41, §61)  
> **Last Updated**: 2026-11-25

---

## 1. Security Architecture & Threat Model

Payment webhooks are unauthenticated external ingress paths that receive critical transaction state transitions (e.g. payment authorized, captured, failed, or refunded). An attacker who can forge or replay webhooks could manipulate financial records, trigger unauthorized inventory releases, or drain corporate budgets.

AgentPay secures webhook ingress via five interlocking layers (`ADR-0008`):
1. **Isolated Per-Route Secret Verification**: Raw HTTP request bytes are verified against provider-specific secrets (`RAZORPAY_WEBHOOK_SECRET`, `STRIPE_WEBHOOK_SECRET`, `AGENTPAY_GENERIC_WEBHOOK_SECRET`) with dual-window secret rotation (`*_PREVIOUS`, `*_PREVIOUS_VALID_UNTIL`).
2. **Signed-Payload Replay Identity**: Deduplication keys are derived strictly from signed payload fields — never from unsigned HTTP headers (`x-razorpay-event-id`, `x-stripe-event-id`, `x-webhook-id`).
3. **Provider-Specific Timestamp Freshness**: Signed timestamps are bounded to reject stale replays and far-future timestamps.
4. **Durable Database Deduplication & L1 Cache**: Atomic event claiming in `provider_webhook_events` (Alembic Migration `0008_webhook_replay_identity` with `delivery_id` and `replay_identity_version`) paired with bounded FIFO `BoundedRecentKeys` (`AGENTPAY_WEBHOOK_DEDUP_CACHE_MAX`).
5. **Stored Identity Mapping & Fail-Closed Quarantine**: Tenant and transaction attribution resolved exclusively through pre-persisted `provider_mappings`. Unmapped or tenant-mismatched events return HTTP `202 QUARANTINED` with zero state mutation.

---

## 2. Provider Signature Contracts

### 2.1 Razorpay Webhooks (`POST /api/v1/webhooks/razorpay` with `X-Razorpay-Signature`)
- **Signature Algorithm**: HMAC-SHA256
- **Signature Header**: `X-Razorpay-Signature` (hexadecimal digest)
- **Signed Payload**: The exact raw HTTP request body bytes (`bytes`).
- **Timestamp Freshness (`created_at`)**: Enforces signed payload `created_at` within **86,400 seconds in the past** and **300 seconds in the future** (`F-02`, `ADR-0008`).
- **Replay Identity**: Derived strictly from signed payload fields `event:entity_id:created_at` (ignoring unsigned `x-razorpay-event-id` / `x-webhook-id` headers).
- **Constant-Time Verification**:
  ```python
  expected_signature = hmac.new(
      webhook_secret.encode("utf-8"),
      raw_body_bytes,
      hashlib.sha256,
  ).hexdigest()
  is_valid = hmac.compare_digest(expected_signature, signature_header)
  ```
- **Prohibited Behavior**: Never canonicalize or re-serialize JSON before signature verification, and never default missing webhook currency to `INR` (`F-31`).

### 2.2 Stripe Webhooks (`POST /api/v1/webhooks/stripe` with `Stripe-Signature`)
- **Signature Algorithm**: HMAC-SHA256
- **Signature Header**: `Stripe-Signature` (`t=<timestamp>,v1=<sig1>[,v1=<sig2>...]`)
- **Signed Payload**: `f"{timestamp}.".encode("utf-8") + raw_body_bytes`
- **Timestamp Freshness**: Signed `t=` timestamp must fall within **300 seconds in the past** and **30 seconds in the future** (`ADR-0008`).
- **Replay Identity**: Derived strictly from signed payload `id` (`F-20`), ignoring unsigned `x-stripe-event-id` / `x-webhook-id` headers.
- **Secret Rotation**: Iterates over all parsed `v1` signatures in the header, validating against the active secret and (if within `STRIPE_WEBHOOK_SECRET_PREVIOUS_VALID_UNTIL`) `STRIPE_WEBHOOK_SECRET_PREVIOUS`.

### 2.3 Generic Webhooks (`POST /api/v1/webhooks/payments`, Non-Production Only)
- **Production Status**: Disabled in `production` (`404 ENDPOINT_NOT_FOUND`, `ADR-0008`).
- **Signature Format**: `X-Webhook-Signature` over `f"{timestamp}.".encode("utf-8") + raw_body_bytes` using `X-Webhook-Timestamp` (`300s` freshness bound, `F-01`), verified against `AGENTPAY_GENERIC_WEBHOOK_SECRET` (never sharing `RAZORPAY_WEBHOOK_SECRET`).

---

## 3. Tenant Attribution & Identity Mapping (`F-03`, `ADR-0008`)

### 3.1 Strict Anti-Fallback Invariant
Under no circumstances may a webhook handler read tenant identity from unsigned `x-tenant-id` headers or fall back to payload hints:
```python
# FORBIDDEN (F-03 vulnerability):
tenant_id = headers.get("x-tenant-id") or notes.get("tenant_id")

# REQUIRED & ENFORCED:
matches = provider_mapping_repo.find_by_provider_transaction(
    provider=event.provider,
    provider_transaction_id=provider_transaction_id,
)
if len(matches) != 1:
    # Fail closed: Quarantine event with HTTP 202 and log security event
    return WebhookOutcome(http_status=202, body={"status": "QUARANTINED", ...})
tenant_id = matches[0].tenant_id
```

### 3.2 Mapping Resolution & HTTP Status Rules
1. During purchase authorization, `PurchaseOrchestrator` persists a `ProviderTransactionMapping` record (`provider`, `provider_account_id`, `provider_order_id`, `provider_payment_id`, `attempt_id`, `tenant_id`).
2. `SqlAlchemyProviderTransactionMappingRepository` is wired by `create_app()` whenever `DATABASE_URL` is set (`F-19`), requires a non-empty `provider` (`F-30`), and returns all candidate matches.
3. Outcomes:
   - **`200 PROCESSED`**: Valid signature, unique mapping resolved, state reconciled.
   - **`200 DUPLICATE`**: Authentic duplicate delivery already recorded in `provider_webhook_events` / `BoundedRecentKeys`; zero state mutation (`ADR-0008`).
   - **`202 QUARANTINED`**: Unmapped transaction, ambiguous mapping, or tenant-hint mismatch; persisted safely with zero order/inventory mutation (`F-03`, `ADR-0008`).
   - **`401 INVALID_WEBHOOK_SIGNATURE` / `STALE_WEBHOOK_TIMESTAMP`**: Invalid signature or out-of-window timestamp.

---

## 4. Durable Event Deduplication (`0008_webhook_replay_identity`)

### 4.1 Database Model (`provider_webhook_events`)
`provider_webhook_events` (updated in Migration `0008_webhook_replay_identity`) persists:
- `id`, `provider`, `provider_account_id`, `provider_event_id`
- `delivery_id`: transport delivery identifier (diagnostics only; never the dedup key)
- `replay_identity_version`: schema version of the signed replay key derivation
- `received_at`, `processing_status`, `attempt_count`, `last_error_code`, `entity_reference`, `created_at`
- Unique constraint on `(provider, provider_account_id, provider_event_id)`

### 4.2 Deduplication Lifecycle
1. **L1 Cache Check**: `BoundedRecentKeys` (`AGENTPAY_WEBHOOK_DEDUP_CACHE_MAX`, default `100_000`) short-circuits rapid identical retries with FIFO eviction (`F-08`).
2. **Atomic DB Claim**: `WebhookIngestionService` atomically claims `(provider, provider_account_id, provider_event_id)` in `provider_webhook_events` without any process-global `_webhook_lock` (`F-29`).
3. **Duplicate Conflict**: On unique key collision, the handler returns HTTP `200` `{"status": "DUPLICATE"}` with zero business mutation.

---

## 5. Webhook Secret Rotation Runbook

`AgentPayApiApp` wires `FileMountSecretProvider.get_rotating(...)` (`apps/api/src/agentpay/config/secrets.py`, `apps/api/src/agentpay/api/app.py:1561–1604`) for zero-downtime dual-window secret rotation:

1. **Step 1 (Pre-Rotation)**: Generate the new webhook secret in the provider dashboard (keep the old secret active briefly).
2. **Step 2 (Dual-Window Configuration)**: Set the new secret as the primary variable (e.g. `RAZORPAY_WEBHOOK_SECRET`, `STRIPE_WEBHOOK_SECRET`, or `AGENTPAY_GENERIC_WEBHOOK_SECRET`), place the retiring secret in `<KEY>_PREVIOUS` (e.g. `RAZORPAY_WEBHOOK_SECRET_PREVIOUS` / `STRIPE_WEBHOOK_SECRET_PREVIOUS`), and set `<KEY>_PREVIOUS_VALID_UNTIL` to an ISO-8601 UTC expiry timestamp.
3. **Step 3 (Verification Window)**: `RotatingSecret.matches()` checks the active secret and (while `now <= previous_valid_until`) the `_PREVIOUS` secret using constant-time HMAC comparison (`test_property_29_secret_rotation.py`).
4. **Step 4 (Cleanup)**: Once the rotation window expires (`now > previous_valid_until`), remove `<KEY>_PREVIOUS` and `<KEY>_PREVIOUS_VALID_UNTIL` and delete the retired secret from the provider dashboard.
