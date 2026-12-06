# Payment Timeout & Reconciliation Runbook (§41, §42, §43, §44, §133)

> **Document Status**: Local implementation guidance; production procedures require deployment validation\
> **Runbook ID**: `RB-OPS-003`  
> **Severity / SLA**: Sev 1 (MTTA ≤ 5m, MTTC ≤ 15m, MTTR ≤ 2h)  
> **Service / Module**: `agentpay.application.services.reconciliation_service`, `agentpay.domain.payments`  
> **Author / Owner**: SRE Lead & Payment Integration Team  
> **Version**: `1.1.0-local-validation`
> **Governing Specifications**: `AGENTS.md` (§41, §42, §43, §44, §133), ADR-0001, Vector 02  
> **Last Verified**: Worker retry and checkout ownership tests, 2026-12-06; local PostgreSQL schema/recovery evidence is recorded in current-state.md; external provider recovery remains unverified

---

## 1. Summary & Scope

When autonomous agents initiate commerce transactions, external payment service providers (PSPs) such as Razorpay, Stripe, or banking gateways may drop TCP connections, experience gateway timeouts (HTTP 504), or crash during processing.

This runbook specifies:
- The fundamental financial non-negotiables: **never blindly retry a charge on timeout**.
- Triage and discovery procedures for payment attempts in `PaymentStatus.UNKNOWN`.
- Step-by-step automated and manual reconciliation using `PaymentReconciler`.
- The saga compensation decision matrix governing refunds and inventory release.
- Cryptographic audit trail requirements and post-incident verification.

---

## 2. Non-Negotiable Invariants (§43, §0.4)

1. **NEVER BLINDLY RETRY A PAYMENT CHARGE (§43)**:  
   Blindly retrying a payment charge upon timeout causes catastrophic duplicate debiting, customer disputes, and regulatory penalties. The platform MUST query the PSP's authoritative state before taking any action.
2. **PAYMENT STATE IS NOT ORDER STATE (§41)**:  
   Never infer payment success from an order record or client redirect. Payment capture is strictly verified via authoritative provider telemetry.
3. **READ-ONLY RECONCILIATION**:  
   The `PaymentReconciler` inspects status; it never creates new charges. It transitions `PaymentStatus.UNKNOWN` into an authoritative terminal state (`CAPTURED` or `FAILED`).

---

## 3. Trigger Conditions & Detection Alarms

- **Gateway Timeout (HTTP 504 / Socket Hangup)**: Outgoing payment capture call to external PSP drops before receiving an acknowledgment response.
- **Stuck `UNKNOWN` Attempt Alarm**: Prometheus alert fires when any `PaymentAttempt` remains in `PaymentStatus.UNKNOWN` for > 60 seconds.
- **Order-Payment State Mismatch**: Order repository contains `PENDING` order while payment provider records captured transaction.
- **Idempotency Replay Conflict**: Repeated authorization requests with identical idempotency key returning indeterminate status.

---

## 4. Diagnostic Steps

### 4.1 Search Telemetry for Stuck Attempts via PowerShell
```powershell
Get-Content -Path "C:\var\log\agentpay\payments.log" -Tail 5000 | 
    Select-String -Pattern "status=UNKNOWN" | 
    Select-String -Pattern "attempt_id="
```

### 4.2 Query Stuck Payment Attempts via Python CLI

Use the configured application's existing repository. Constructing a new in-memory repository
would inspect an empty store, not the worker's persisted payment attempts.

```python
from agentpay.application.ports.payment_port import PaymentRepository
from agentpay.domain.payments import PaymentStatus

def inspect_unknown_payments(payment_repo: PaymentRepository, tenant_id: str) -> None:
    stuck_attempts = payment_repo.list_by_status(PaymentStatus.UNKNOWN, tenant_id=tenant_id)
    print(f"Stuck UNKNOWN attempts found: {len(stuck_attempts)}")
    for att in stuck_attempts:
        print(f"  Attempt ID: {att.attempt_id}, Amount: {att.amount.minor_units} {att.amount.currency}")
```

### 4.3 Inspect PSP Gateway State directly (API)
Verify what the PSP records for the idempotency key:
```bash
curl -s -X GET "https://api.razorpay.com/v1/payments/{payment_id}" \
  -u "<api_key>:<api_secret>"
```

---

## 5. Mitigation & Recovery Playbook

### Worker retry state (ADR-0032; local implementation verified 2026-12-06)

The CLI worker injects `SqlAlchemyReconciliationRetryRepository` when configured with a database.
Apply migration `0015_reconciliation_retries` before running that worker. Custom worker construction
must inject the shared SQL adapter explicitly; the default adapter is in-memory and resets when
the process restarts.

Both runtimes observe stale `CREATED`, `PENDING`, `UNKNOWN`, and `AUTHORIZED` attempts. Authorization
continues to be observed until capture or failure; polling does not issue capture requests. Retry
defaults are five claims, two-second initial backoff capped at sixty seconds, and a sixty-second
lease. Configure the `BackgroundWorker` constructor to change them.

Inspect `worker.reconciliation_retry_repo.get(tenant_id, attempt_id)` or the corresponding
tenant-scoped `reconciliation_retries` row: `attempt_count`, `next_retry_at`, `locked_until`, and
`completed`. A claim commits before provider polling; a crash consumes that slot. An unexpired
lease blocks other claimants; expired leases remain subject to backoff and the original retry cap.
Unresolved results and errors schedule backoff from completion. Completed history remains stored.
Storage failure stops polling rather than falling back to an unbounded local retry counter.
If a storage wait consumes the lease before the claim returns, the worker logs the expired lease
and skips provider polling. That reservation still consumes a slot and retains its backoff.
The built-in reconciler checks the same deadline again after its payment reload and provider-ID
setup, immediately before entering the provider port. A custom reconciler must guard its own
internal waits; it retains its existing call signature and the worker's initial deadline check.

An exhausted budget requires operator review of provider and local state. Do not delete retry rows
to restart polling or release a checkout claim based only on age. Signed webhooks and explicit
`PaymentReconciler` calls remain available after the automatic budget is exhausted. Never create a
second payment merely because observation timed out. Leases cannot cancel a provider call already
in flight; provider timeouts and settlement guards still apply.

### Step 1: Automated Status Reconciliation Execution

Use the configured application's existing `PaymentReconciler` so reconciliation retains its
order, inventory, audit, provider-mapping, and settlement dependencies:

```python
from agentpay.application.services.reconciliation_service import PaymentReconciler

def reconcile_stuck_payment(
    reconciler: PaymentReconciler,
    tenant_id: str,
    attempt_id: str,
) -> None:
    # Read-only provider query; local settlement uses the configured dependencies.
    updated_attempt = reconciler.reconcile_unknown_payment(
        tenant_id=tenant_id,
        attempt_id=attempt_id,
    )
    print(f"Reconciliation result for {attempt_id}: {updated_attempt.status.value}")
```

### Checkout execution ownership (ADR-0033)

Apply migration `0016_execution_ownership` before using durable purchase ownership. The CLI
worker uses the application's configured idempotency store for a bounded stale-checkout sweep
(at most 100 records per tick). `AGENTPAY_CHECKOUT_CLAIM_TTL_SECONDS`, default 300 seconds,
selects candidates; it does not authorize another payment.

Inspect `idempotency_store.get_execution(tenant_id, key)` using the configured application
store. The record binds the request fingerprint, cart, owner token, stage and any known
payment attempt. `CLAIMED` means resource mutation has not begun. Recovery cancels that owner
with CAS before releasing its exact cart claim. A resumed stale handler cannot pass the
effects transition. Cart acquisition validates the same execution identity atomically with
the cart transition; a cancelled or retired owner cannot acquire a late cart claim. SQL
ownership must commit independently through an engine-bound session factory. A cancelled
recovery can retry its fenced cart release after a storage failure. Legacy cart claims
without this evidence remain locked.

`EFFECTS_STARTED` and `DISPATCH_STARTED` are not automatically taken over. The former may
own spend or stock; the latter may have reached the provider even when no local payment row
exists. Retain their resource claims and inspect provider evidence. Current inventory APIs
do not prove ownership of every partially completed reservation, so the sweep does not guess
which quantities to release. Known unresolved payments still use the bounded observation
scheduler above; the cart sweep adds no provider requests.

An identical active request returns HTTP 409 `IDEMPOTENCY_IN_PROGRESS` with `Retry-After: 2`.
Retry using the same request and key. A different key is not a recovery strategy. Completed
results replay; a result-persistence failure after dispatch remains blocked for review.

### Step 2: Saga Compensation Execution (§44)

Depending on the authoritative provider status returned, execute the corresponding saga compensation:

```
                          ┌──────────────────────────┐
                          │ PaymentStatus == UNKNOWN │
                          └────────────┬─────────────┘
                                       │
                         Query Provider State (Read-Only)
                                       │
            ┌──────────────────────────┴──────────────────────────┐
            ▼                                                     ▼
     Provider: CAPTURED                                    Provider: FAILED
            │                                                     │
    Check Order Record                                     Release Reserved
            │                                              Inventory Stock
     ┌──────┴──────┐                                              │
     ▼             ▼                                              ▼
Order Exists   Order Missing                             Emit PAYMENT_FAILED
     │             │                                         Audit Event
 Inspect Order  Operator Review
                (Verify Prior Compensation)
```

| Provider Status | Local Order Status | Action Required | Compensation Protocol |
|---|---|---|---|
| **CAPTURED** | Order Exists | Transition local payment to `CAPTURED`. Fulfill order. | None needed; sync records and notify customer. |
| **CAPTURED** | Order Missing / Failed | Verify provider capture, order history, and prior compensation; request operator review. | Establish the refund operation identity and existing provider result before authorizing compensation. Missing local orders alone do not prove that a new refund is safe. |
| **FAILED** | Any | Reconcile using the configured service and verify linked orders and reservations. | The service uses its existing settlement and idempotent inventory-release paths; do not release the same reservation manually. |
| **UNKNOWN** | Persistent | Escalate to human operator / PSP dashboard. | Retain locks; alert financial operations on-call. |

### Step 3: Operator Review Before Refund Compensation

Do not use an ad hoc provider-refund-and-inventory-release script as a restart-safe recovery flow.
The provider port uses `attempt_id`, and a successful refund response alone does not complete local
order, refund-history, inventory, budget, and audit settlement. Separate writes can fail partway.

Before authorizing a refund, verify the captured amount and tenant/attempt binding with the provider,
inspect existing refund history, and confirm whether compensation was already submitted. On an
ambiguous refund timeout, query the existing provider operation rather than submitting another
mutation. After verified provider evidence is available, use the configured ingestion/reconciliation
path and verify its persisted settlement effects. Checkout ownership does not supply
a general durable concurrent refund command. Escalate when the operation identity or its
result cannot be established.

---

## 6. Verification & Health Restoration

After executing reconciliation:
1. **Verify Stock Counters**: Ensure `Inventory.reserved` and `Inventory.available` match true warehouse inventory counters.
2. **Account for Retained Ownership**: Verify each retained execution and cart claim is correlated
   with a pending payment or an explicit reconciliation case. Ambiguous effects must retain their
   claims; do not delete ownership rows or release reservations merely to clear an alert.
3. **Verify Ledger Consistency**: Recompute audit chain to ensure reconciliation records are properly committed:
```powershell
uv run python scripts/verify_audit_chain.py /var/log/agentpay/audit_events.jsonl
```

---

## 7. Audit Trail Accounting & Post-Mortem

Reconciliation emits definitive audit events:
- **`AuditEventType.PAYMENT_CAPTURED`** or **`AuditEventType.PAYMENT_FAILED`**:
```json
{
  "attempt_id": "att_9011ab44",
  "tenant_id": "tenant_01",
  "status": "CAPTURED",
  "reconciled": true,
  "reconciled_by": "PaymentReconciler",
  "amount_minor_units": 149900,
  "currency": "INR",
  "timestamp": "2026-10-10T12:05:00Z"
}
```

### 5-Whys Post-Mortem Template
1. **Why was payment reconciliation needed?** A timeout occurred during payment capture.
2. **Why did the timeout occur?** PSP network socket dropped or had high latency.
3. **Why did we not retry the charge?** System invariant §43 forbids blind retries to prevent duplicate charges.
4. **Why was reconciliation successful?** Read-only provider query established ground truth without creating duplicate debits.
5. **How will recurrence be prevented?** Tune TCP keepalive and socket timeout values; alert PSP account team regarding gateway SLA breach.

---

## 8. Related References & Runbooks
- [02-emergency-kill-switch-runbook.md](02-emergency-kill-switch-runbook.md) — Halting payments during widespread PSP outages.
- [04-audit-chain-tamper-recovery-runbook.md](04-audit-chain-tamper-recovery-runbook.md) — Audit chain verification.
- [docs/operations/incident-runbook.md](../operations/incident-runbook.md) — Incident response framework.
