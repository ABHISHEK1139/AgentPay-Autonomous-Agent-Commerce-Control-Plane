# ADR-0030: Validate payment-provider response evidence

## Status

Accepted, 2026-12-05.

## Context

The payment adapters must distinguish a successful HTTP request from evidence of the requested
financial effect. A provider may return a syntactically valid but incomplete or inconsistent object,
and downstream orchestration trusts the `PaymentAttempt` and `Refund` values returned by an adapter.
Stripe create/capture and Razorpay create/capture/refund therefore need explicit identity, amount,
currency, tenant, and terminal-state checks at the adapter boundary.

## Problem

The adapters accepted some 2xx responses without checking whether they referred to the requested
payment or refund, or whether the provider confirmed the exact amount and currency. Razorpay polling
also treated absent tenant notes as though the caller had established ownership.

## Options

1. Trust 2xx responses and the requested values: simple, but permits false capture/refund records
   and weakens tenant binding.
2. Validate required provider evidence and fail closed on missing or mismatched fields: may leave
   an operation unresolved for manual/provider reconciliation, but never upgrades uncertain evidence
   into a successful financial state.
3. Infer missing provider fields from local request context: convenient, but cannot distinguish an
   unrelated or altered provider object.

## Decision

Use option 2. Validate provider identity, amount, currency, ownership metadata, and the provider's
terminal status before returning a successful capture or refund. Missing tenant metadata is not
replaced by the tenant supplied by the caller. On create responses, validate that the provider object
matches the request before returning CAPTURED or AUTHORIZED. Unverified responses raise a typed
payment error; no extra financial request is made as compensation. Timeout and idempotency recovery
remain governed by ADR-0023 and the existing provider-specific retry rules.

For Stripe creates, the attempt identity is reserved before sending the request and must be echoed
exactly by the provider. Same-process retries reuse that identity. This is not a durable claim across
process restarts; restart-safe recovery still requires persisted provider-operation identity.

For Razorpay refunds, validate the returned provider payment ID and require refund notes to echo the
tenant, attempt, intent, and idempotency identities sent with the request before returning a domain
refund.

## Why

The adapter is the trust boundary between provider wire data and domain payment state. A typed error
preserves uncertainty for reconciliation without inventing provider success or tenant ownership.

## Consequences

- Provider contract fakes must include the same identity and monetary evidence expected from provider
  responses.
- A capture/refund may have succeeded remotely while its response is rejected locally; recovery must
  query the provider and must not blindly repeat financial operations.
- A same-process Stripe create retry after a lost response uses the reserved attempt identity, but a
  process restart still requires durable operation identity to safely reconnect the provider object.
- Razorpay refund response fakes and sandbox behavior must preserve the submitted notes; a provider
  response without those bindings remains unverified rather than being attributed to the caller.
- Live-provider behavior remains unverified until opt-in live tests run with authorized test-mode
  credentials.

## Security Impact

Strengthens payment truth and tenant isolation. Does not broaden permissions, alter approval binding,
or change the no-blind-retry policy.

## Revisit When

Provider API versions or documented response schemas change, or when a provider's asynchronous refund
workflow requires representing a pending refund as a distinct domain operation.
