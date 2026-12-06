# ADR-0029: Idempotent inventory compensation

## Status

Accepted, 2026-12-05.

## Context

Refund and payment-failure reconciliation persist payment state and release inventory for
refunded or cancelled orders. SQL settlement composes those writes in one transaction, but the
in-memory adapter has no cross-repository transaction. A release that succeeds and then reports
an exception can be retried before the order marker is saved, applying the same release twice.
Legacy refund events may also lack a linked order and carry only variant/quantity context; their
refund history alone does not prove that inventory compensation completed.

## Decision

Give inventory release compensation a stable operation identity derived from the tenant,
payment attempt, order or refund, and variant as appropriate. In-memory inventory records
completed operation IDs atomically with the reservation change; repeating the same operation is
a no-op, while reusing an ID with different arguments fails closed. SQL performs the release
inside the existing settlement transaction, which commits the payment/refund history, inventory,
and order marker together or rolls them all back.

## Consequences

Refund and failure-settlement retries can recover from pre-update and post-update exceptions in
the in-memory adapter without skipping or double-releasing inventory. SQL settlement remains a
single database transaction and does not need a separate persistent operation ledger. Legacy
refund recovery reuses signed variant/quantity context and the stable refund identity. Callers
must use the same operation ID for retries of the same compensation.

## Security impact

The operation remains tenant-scoped, prevents duplicate inventory effects, and rejects
conflicting reuse. SQL and in-memory adapters both reject invalid or excessive releases. It does
not change payment authorization, refund amounts, or webhook identity rules.

## Revisit when

Inventory compensation is moved outside the SQL settlement transaction or the platform
introduces independently retryable inventory adjustments; such a design must persist an
operation ledger with inventory state.
