# ADR-0032: Durable reconciliation retry budgets and scheduling

## Status

Accepted for implementation, 2026-12-06. Addresses F-96.

## Context and Problem

Worker retry counters and next-retry timestamps live in instance dictionaries. Restarting the CLI
worker bypasses both the retry cap and backoff. Recording failures only after a provider call also
loses the retry budget when a process terminates during polling.

## Options

1. Serialize worker dictionaries on shutdown: cannot handle crashes or concurrent processes.
2. Add retry fields to payment attempts: couples operational scheduling to financial state and risks
   stale payment saves overwriting scheduler state.
3. Use a separate tenant-scoped retry repository with atomic reservation and fenced completion.

## Decision

Use option 3. Add `reconciliation_retries`, keyed by `(tenant_id, attempt_id)`, with attempt count,
UTC next-retry time, lease deadline, and a completed flag. Expose a typed application port.

- Commit an atomic reservation **before** calling reconciliation. Every claimed poll consumes one
  slot, including crashes; this conservative cap matches the existing maximum poll-attempt budget.
- Claims compare the current generation, enforce the budget, backoff, and lease deadline, and return
  a generation token. An expired lease permits another claim only after backoff and within the cap.
- Completion compares that generation and lease. Late workers cannot release or overwrite newer
  claims. Unresolved results/errors schedule capped exponential backoff from completion time.
  Resolved results mark scheduler state completed; do not delete/reset retry history.
- Storage/claim errors must prevent provider calls. Do not silently fall back to local memory.
- Check the returned lease against a fresh UTC clock before provider I/O. Storage lock/commit
  waits can consume the lease; skip expired claims without completing or refunding their slot.
  Persisted backoff and the original attempt cap still apply to the next reservation.
- The built-in `PaymentReconciler` accepts an optional keyword-only `poll_deadline` on its
  `reconcile_timeout` and `reconcile_unknown_payment` entry points. Workers pass their claim's
  deadline to this service, which checks it after reloading payment state and provider-ID setup,
  immediately before entering the provider port. Expiry raises `TimeoutError` without polling or
  settlement. The existing generation/lease check still fences scheduler completion.
  Custom reconcilers retain their existing call signature and the worker's initial deadline check;
  they must guard any internal waits before provider I/O themselves. The check does not promise
  atomic cancellation under a process pause or once provider execution has begun.
- Reject non-integer retry caps before creating or updating retry state, including booleans,
  fractional values, NaN, and infinity. A non-finite cap must never disable the polling budget.
- Read-only scheduling includes `AUTHORIZED` alongside `CREATED`, `PENDING`, and `UNKNOWN`.
  Authorization can later be captured or fail; it must not mark observation completed. This does
  not issue capture requests or alter existing order-confirmation rules. Only a verified result
  outside those unresolved states completes the scheduler history (F-98).
- The CLI explicitly injects a SQL repository using the application's session factory when a
  database is configured. Local/test defaults use a lock-guarded in-memory repository; they do not
  claim persistence across process restarts. Both worker packages use the same port semantics.
- Migration 0015 is additive; existing payment/order rows are untouched. No automatic retry-state
  purge/reset is provided: retain state with the payment's operational history. A future retention
  job must preserve unresolved/exhausted attempts and require an explicit operator recovery policy.

## Consequences

The first rollout cannot reconstruct already lost counters. Existing unresolved attempts receive a
new budget once; subsequent claims survive restarts. A crash may consume a slot without polling,
preferring bounded work over silent unlimited retries. Exhausted attempts require operator review;
signed webhooks and explicit reconciliation are not disabled by this scheduler budget.

A lease limits concurrent claims but cannot cancel a hung remote call after lease expiration. The
reconciler's settlement safeguards remain authoritative; this does not promise exactly-once polling.
This changes scheduling only, not payment transitions, financial retries, or authorization. F-65
and F-67 remain separate.

## Security Impact

Every access uses explicit tenant and attempt keys. Do not persist provider errors or credentials in
retry rows. SQL uses atomic compare-and-set rather than process-local locks for cross-worker claims.

## Verification Plan

Test SQL-backed worker/repository recreation (including engine recreation), backoff/cap survival,
crash-before-completion, concurrent claims, stale completion, tenant separation, storage fail-closed
behavior, both runtimes, CLI wiring, actual-reconciler payment-read/provider-setup lease expiry,
and additive migration upgrade/downgrade with existing data.
SQLite tests and PostgreSQL offline SQL are not live PostgreSQL verification.

## Revisit When

Adding operator reset/quarantine workflows, retention, or long-running reconciliation requiring
lease renewal. Do not introduce age-only checkout recovery as part of this change.
