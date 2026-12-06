# ADR-0028: Atomic webhook claim reconciliation

## Status

Accepted, 2026-12-05, for F-79 webhook crash recovery.

## Context

Webhook ingestion durably created a `PROCESSING` event before payment reconciliation, then
committed payment/order/refund/inventory effects in a separate settlement transaction and
marked the event processed afterward. A hard process termination could leave a permanent
`PROCESSING` record, or leave committed financial state without a terminal event record.
Reclaiming a record based only on its age is unsafe because an active handler may be slow.

## Problem

Recover redelivered events after a process failure while ensuring concurrent or stale handlers
cannot apply duplicate effects or overwrite the event state.

## Options

1. Reclaim `PROCESSING` events after a timeout. Rejected: time alone cannot distinguish a dead
   process from a slow live process, and a stale handler could write after reclamation.
2. Leave `PROCESSING` records permanently blocked. Rejected: a crash before completion prevents
   provider redelivery from recovering the payment state.
3. Serialize reconciliation on the payment settlement transaction and commit event finalization
   with the financial effects.

## Decision

Use option 3. An identical redelivery may proceed past a durable `PROCESSING` claim, but it must
acquire the payment settlement scope before touching payment state. The scope locks the payment
and the webhook event (row locks on PostgreSQL; SQLite's `BEGIN IMMEDIATE` writer transaction),
then checks the event's primary key, payload hash, and attempt generation. Only a still-current
`PROCESSING` generation may reconcile. The event is marked `PROCESSED` or `QUARANTINED` in that
same transaction as payment/order/refund/inventory/daily-spend/audit changes.

If another delivery committed first, the later delivery sees a terminal event and returns a
duplicate. If the process exits before commit, database rollback releases the locks and leaves
the previously committed claim in `PROCESSING`; a redelivery can safely perform reconciliation.
Event status updates outside settlement use a compare-and-set on `attempt_count` and current
status so an older handler cannot overwrite a newer generation or terminal event. Payload-hash
mismatch during processing is rejected and never reconciled.

## Why

The payment row is the existing serialization boundary for settlement. Holding the webhook row
lock and finalizing its state inside that transaction closes the crash window without using a
lease timeout as proof of process death. Existing event identity, hash, and attempt count provide
the generation check; no additional schema field is needed.

## Consequences

- Event claim creation remains a short committed step so unmatched events can still be recorded
  and quarantined.
- Duplicate deliveries can wait on the settlement lock; database lock timeouts remain retryable
  failures and do not authorize stale-claim takeover.
- Rollouts must drain old application instances before relying on atomic reconciliation because
  older handlers finalize events outside the settlement transaction.
- SQL-backed settlement now binds the webhook repository to the same session as payment,
  inventory, audit, and daily-spend repositories.
- In-memory settlement is serialized by its existing local settlement lock but does not provide
  cross-process durability.

## Security Impact

Prevents age-only claim takeover, duplicate settlement by concurrent redelivery, and stale event
status writes. The event hash remains bound to the original verified payload. Tenant and provider
mapping checks still precede financial reconciliation.

## Revisit When

Webhook processing is moved to a separate worker system or settlement spans multiple databases;
then the claim and settlement transaction boundary must be redesigned rather than replaced by
an unfenced lease.
