# ADR-0022: Enforce approval decision and execution expiry

## Status

Accepted

## Context

`Approval` already has an `EXPIRED` state, but decisions and consumption never checked elapsed
time. A stale pending approval could be granted, and an approved approval could be consumed long
after the human decision. The background sweep only handles pending records and cannot protect the
execution path.

## Problem

Human authority must be time-bounded. The system must reject expired pending decisions and expired
approved executions with `APPROVAL_EXPIRED`, without moving money, while retaining atomic
single-use consumption and tenant isolation.

## Options

1. Check timestamps only in `ApprovalService`: simple, but purchase execution calls the repository's
   atomic consume path directly and could bypass the check.
2. Persist expiry timestamps on the approval, validate them in the domain/service, and include the
   execution deadline in atomic repository consume conditions.
3. Use a background sweeper as the only enforcement: rejected because it leaves a race window and
   cannot protect approved records.

## Decision

Use option 2. Add nullable `expires_at` and `execution_expires_at` columns so existing rows remain
valid at the schema level. New approvals receive configuration-backed deadlines. Pending decisions at or after
`expires_at` transition to `EXPIRED`; approved consumption at or after `execution_expires_at` also
transitions to `EXPIRED`. SQL atomic consume requires a non-null future deadline.

Defaults are a 15-minute pending TTL and a 5-minute execution window, configurable through
`AGENTPAY_APPROVAL_TTL_SECONDS` and `AGENTPAY_APPROVAL_EXECUTION_WINDOW_SECONDS`.

## Why

Persisting the deadline makes the invariant durable and enforceable at the final atomic transition,
not only in one caller. Nullable columns avoid inventing historical deadlines during migration.

## Consequences

- Migration 0013 adds two timestamp columns and an execution-deadline index.
- Legacy pending records derive their deadline from `requested_at` plus the configured TTL when a
  decision is attempted. Legacy approved records derive their execution deadline from `decided_at`
  plus the configured window. Direct atomic consumption of any approved record without a deadline
  fails closed and marks it `EXPIRED`.
- Expiry is terminal. Operators must request a new approval after expiry.
- Clock comparison uses timezone-aware UTC timestamps.

## Alternatives Rejected

- Service-only checks can be bypassed by direct repository consumption.
- Background-only expiry is eventually consistent and leaves an unsafe window.
- Non-null deadlines with an assumed historical value would incorrectly expire or extend old rows.

## Security Impact

Closes stale-approval use while preserving exact nine-field binding, self-approval denial,
role/tier authorization, tenant scope, and atomic single-use consumption.

## Revisit When

Approval policy becomes tenant-specific or asynchronous approval workflows require delegated,
revocable, or multi-stage deadlines.
