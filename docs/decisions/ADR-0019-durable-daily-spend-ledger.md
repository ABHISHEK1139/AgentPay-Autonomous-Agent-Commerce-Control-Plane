# ADR-0019: Durable Atomic Daily Spend Ledger

## Status

Accepted (2026-11-30). Reproduced by F-40 before implementation.

## Context

`PurchaseOrchestrator._daily_spend` is a process-local dictionary. Database-backed API
replicas therefore each grant an agent a separate daily allowance, and restarting a process
erases spend already authorized. This defeats the deterministic daily spending control.

## Problem

How can every replica evaluate and reserve daily spend against one durable, tenant-scoped
balance without allowing concurrent requests to overspend?

## Options

1. Keep a process-local counter and document single-replica deployment. Rejected: the
   financial limit silently weakens under ordinary horizontal scaling.
2. Add Redis. Rejected for this change: the project already uses PostgreSQL as its shared
   state store, and a new runtime dependency is unnecessary.
3. Use a PostgreSQL/SQLite ledger with atomic conditional upserts. Selected.

## Decision

Add a `DailySpendLedger` application port and a `daily_spend_ledger` table keyed by
`(tenant_id, agent_id, spend_date)`. Policy evaluation reads the authoritative balance and
attempts a conditional update only if that balance is unchanged. A conflict causes policy to
be re-evaluated rather than granting another allowance. Direct allocation and release also
use atomic upserts, and release cannot make the balance negative.

`create_app` wires the SQL adapter when `database_url` is configured and the in-memory adapter
for hermetic local use. Dates are UTC calendar dates; money remains integer minor units.

## Why

The database is already the authoritative transaction and shared-state boundary (ADR-0011).
Atomic upserts avoid application locks, work across processes, and preserve the existing
policy/advisory authority ordering.

## Consequences

- Daily limits survive restarts and are shared by database-backed replicas.
- A database outage fails closed with a sanitized dependency-unavailable error.
- In-memory mode remains single-process and is not a multi-replica deployment option.
- Historical daily rows are retained; a retention job should remove old dates according to
  the deployment's audit and privacy policy.
- Alembic revision `0010_daily_spend_ledger` adds the table.

## Alternatives Rejected

Read-then-write transactions without a conditional update can race. Allowing one allowance per
replica preserves the defect. Moving financial state to the model provider violates §2 and §18.

## Security Impact

Closes a financial-limit bypass and makes allocation atomic across tenants and replicas. Every
query and mutation includes `tenant_id`, `agent_id`, and the UTC date. No model output can
modify the balance or limits.

## Revisit When

Measured contention requires a different storage engine, or retention requirements demand
partitioning and archival of daily ledger rows.
