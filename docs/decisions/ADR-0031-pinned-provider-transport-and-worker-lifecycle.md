# ADR-0031: Pin Stripe provider transport and honor persisted worker deadlines

## Status

Accepted, 2026-12-06.

## Context

The Stripe test-mode adapter validated the provider URL against SSRF policy, then used
`urllib.request.urlopen`, which resolved the hostname again and could follow redirects. Worker
maintenance used a process-level approval TTL even when each approval already carried an explicit
expiration deadline, and a timed-out worker stop could be followed by a second loop while the first
thread remained active.

## Decision

- Use the validated, pinned Stripe target for the socket connection, preserve separate connect/read
  timeouts, reject redirects, and translate final socket/HTTP failures to `InvalidPaymentError`.
  Transient socket failures remain retryable inside `RetryPolicy` for explicitly idempotent reads;
  payment mutations still do not retry.
- Expire approvals at their persisted `expires_at`; use the configured TTL only to calculate a
  deadline for legacy approvals without that field. Pass the application's configured TTL into the
  CLI worker.
- Do not start another worker thread while the previous thread remains alive after a timed-out stop.

## Consequences

- Provider calls no longer perform a second DNS lookup after SSRF validation or follow a provider
  redirect to an unvalidated host.
- The worker will reject an attempted restart while its previous loop has not terminated; callers
  should wait for termination before restarting.
- Reconciliation retry counters and backoff remain process-local. Making them restart-durable needs
  a persisted state model and is tracked separately; no persistence claim is made here.

## Security Impact

Prevents a DNS rebinding/redirect path around the Stripe outbound URL validation and reduces the risk
of duplicate concurrent maintenance loops. No payment semantics or authorization limits change.

## Revisit When

Stripe changes its API transport requirements, or retry state is given a durable representation.
