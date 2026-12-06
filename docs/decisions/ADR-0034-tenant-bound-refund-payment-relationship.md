# ADR-0034: Align refund metadata with the tenant-bound payment relationship

## Status

Accepted and implemented, 2026-12-06.

## Context

`payment_attempts` identifies each row by `(tenant_id, attempt_id)`. Migration
`0001_initial_schema` already binds `refunds.(tenant_id, payment_attempt_id)` to that
composite key with `ON DELETE CASCADE`. No later migration changes either key.
The ORM metadata instead references only `attempt_id`, and its explicit relationship
join marks the payment attempt as the foreign side while omitting tenant identity.

## Problem

PostgreSQL rejects `Base.metadata.create_all()` because `attempt_id` alone is not
unique. The relationship also cannot safely resolve equal attempt IDs belonging to
different tenants. SQLite without foreign-key enforcement can conceal this drift.

## Options

- Make attempt IDs globally unique, changing their established tenant-scoped identity.
- Add a migration despite the migration chain already defining the correct constraint.
- Correct only the ORM constraint and relationship to match the existing migration.

## Decision

Use a composite `ForeignKeyConstraint` from the refund's tenant and payment attempt
ID to the payment attempt's composite primary key, preserving cascade deletion.
Let SQLAlchemy infer the scalar many-to-one relationship from that constraint,
including both local foreign-key columns. Preserve the payment attempt primary key
and all other columns, indexes, financial behavior and public interfaces.

No migration is required: this repairs model drift to match the existing migration
chain, rather than changing its schema. Do not edit historical migrations or issue
DDL against deployed databases. Validate metadata-created and migration-created
schemas using foreign-key-enabled SQLite and isolated synthetic PostgreSQL schemas.

## Why

Both database enforcement and ORM lookup must use the same tenant boundary. Matching
the existing migration avoids unnecessary database changes and retains support for
the same attempt ID in multiple tenants.

## Consequences

Metadata creation becomes compatible with PostgreSQL. ORM relationship reads and
assignment use both key columns. Focused regressions cover schema inspection,
cross-tenant/orphan rejection, colliding IDs, relationship loading and assignment,
and tenant-scoped cascade deletion for both database engines and schema paths.

## Alternatives Rejected

An unscoped unique constraint would mask the invalid reference by weakening the
intended key design. An explicit unscoped join or disabled SQLite foreign keys would
leave the isolation defect untested. A redundant migration would modify an already
correct migrated schema without resolving the source of metadata drift.

## Security Impact

Refund references and relationship loading remain bound to tenant identity. Tests
must reject references to another tenant's payment even when that attempt ID exists.
No authorization boundary or production payment configuration changes.

## Revisit When

Evidence shows a deployed schema differs from the authoritative migration chain;
assess that schema explicitly before designing any corrective migration.

## Verification Evidence

The focused regression file is
`apps/api/tests/integration/test_refund_tenant_schema.py`. On 2026-12-06, before the
model change, its schema inspection cases produced one SQLite metadata failure and
one PostgreSQL metadata `InvalidForeignKey` setup error; both migration-created
schemas passed inspection. Lazy relationship lookup with colliding attempt IDs
failed on both migration-created engines with a multiple-rows warning.

After the correction, all 32 cases passed against SQLite with foreign keys enabled
and local PostgreSQL 17.11. PostgreSQL tests require an explicit
`AGENTPAY_TEST_POSTGRES_URL`, restrict it to the loopback
`agentpay_migration_test` database, and create/drop only their own UUID-named schemas.
They exercise full `Base.metadata.create_all()` and Alembic upgrade to head in those
isolated schemas, rather than changing the database's existing application schema.

Focused Ruff formatting/lint checks and strict mypy passed. A final combined run of
the refund regressions and existing database persistence file passed all 44 tests.
The existing database
persistence/migration unit test files produced 15 passes and one unrelated failure:
their expected head was still `0015_reconciliation_retries`, while the concurrent
ownership migration made the head `0016_execution_ownership`. That assertion and
the ownership work are outside this correction's scope.
