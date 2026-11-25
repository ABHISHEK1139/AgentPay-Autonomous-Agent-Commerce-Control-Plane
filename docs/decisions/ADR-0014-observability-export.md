# ADR-0014: Observability Export with W3C Trace Context and an Optional OpenTelemetry Extra

## Status

Accepted (2026-11-25, confirmed via Sentinel). Originally proposed under the `production-readiness-gap-closure` spec (task 2.7; Requirements 1.6, 10.5, 10.6, 16.1 and 16.5; design component C11; finding F-26). Implemented and verified via `W3C traceparent` parsing (`parse_traceparent`), bounded `Tracer` ring buffer (2,048 spans), `redaction.py`, JSON structured logs, and OTLP HTTP export (`otlp_export.py` with optional `otel` extra).

## Context

Blueprint §47 asks for OpenTelemetry-style traces, metrics, and logs, with every transaction
traceable by `trace_id`, `request_id`, `action_id`, `payment_id`, and `order_id`. Requirement 16
asks for export to a standard collector over OTLP, redaction before export, `traceparent` on
outbound calls, and a bounded queue that drops telemetry instead of blocking requests when the
collector is down. Requirements 10.5 and 10.6 ask that a valid inbound `traceparent` supplies the
trace ID and a malformed one is ignored.

Current state, from code reading:

- **Request trace ID.** `AgentPayApiApp.handle_request` (`apps/api/src/agentpay/api/app.py`,
  ~1027–1029) sets `trace_id` to the raw `x-trace-id` header, else the raw `traceparent` header,
  else `f"trace_{uuid.uuid4().hex[:12]}"`. Neither header is validated. A `traceparent` is used as a
  whole value (for example `00-<32 hex>-<16 hex>-01`), not parsed for its trace-id field. A
  generated ID carries 48 random bits. The value goes unchanged into the `x-trace-id` response
  header (~1032), the `_current_trace_id` context variable (~1041), every error envelope through
  `_error_response` (~434–443), response bodies (for example ~2650, ~2942), and audit events via
  `PurchaseOrchestrator` (`application/use_cases/purchase_flow.py`, for example ~326, ~640, ~723).
- **Storage limit.** The `trace_id` columns on `audit_events` and `provider_webhook_events` are
  `String(64)` (`infrastructure/database/models/audit.py` ~36,
  `models/provider_webhook_event.py` ~43). A client-supplied `x-trace-id` longer than 64 characters
  is not truncated or rejected before it reaches those columns. On PostgreSQL that insert should
  fail; this has not been reproduced.
- **Audit hash.** `trace_id` is part of the audit hash preimage (`domain/audit.py` ~169), so the
  stored value of every past event must stay exactly as written.
- **Tracer (F-26).** `infrastructure/observability/tracer.py` defines `Tracer` and `Span`.
  Generated trace IDs are `f"trc_{secrets.token_hex(16)}"` (~89) and span IDs
  `f"spn_{secrets.token_hex(8)}"` (~95), so neither is a W3C hex ID. `start_span` appends every
  span to `self._completed_spans` at start, not at finish (~107), and the list has no bound
  (~76). `Span.__exit__` (~61–64) finishes the span but never resets `_CURRENT_SPAN`, so after a
  child exits, the next sibling span records the child as its parent, and `_CURRENT_TRACE_ID`
  stays set after the root exits.
- **The tracer is not wired in.** A repository search finds no production call to `get_tracer` or
  `start_span`. Only `apps/api/tests/unit/test_abuse_observability.py` (~157–196) uses the tracer.
  The request trace ID in `app.py` and the tracer's trace ID are two unrelated values.
- **Metrics.** `GET /api/v1/metrics` (`app.py` ~2092–2130, access rules in ADR-0003) returns
  `Meter.collect()` and `Meter.to_prometheus()` from `infrastructure/observability/meter.py`. No
  production code creates a counter or histogram; only tests seed them. `Histogram.record` appends
  every observed value to an unbounded list (`meter.py` ~59–63), which is the same growth problem
  as F-26 and is not yet in the gap register.
- **No export.** Nothing sends telemetry anywhere. `pyproject.toml` has no
  `[project.optional-dependencies]` table and no OpenTelemetry package.
- **Docs overstate.** `docs/engineering/current-state.md` (~31), `known-limitations.md` (~72)
  and `integration-matrix.md` (~37) describe the subsystem as "OpenTelemetry-aligned"
  and `trace_id` propagation as implemented. The tracer's own docstring says
  "OpenTelemetry-compatible". The IDs, the missing parent restore, and the absent exporter
  contradict that wording.

## Problem

How should AgentPay produce trace IDs that interoperate with standard tracing tools, accept trace
context from callers without trusting arbitrary header values, export traces and metrics to a
collector without making the hermetic test suite or local development depend on that collector,
and make sure a slow or absent collector never slows a request or leaks a secret?

## Options

### Trace context parsing and ID generation

1. **Use the OpenTelemetry SDK's own propagator and ID generator everywhere.** *Rejected.* It makes
   OpenTelemetry a hard runtime dependency of every request, including local development and the
   hermetic suite, which Requirement 16 does not need.
2. **Stdlib-only `trace_context.py` that parses and formats `traceparent` per W3C Trace Context.**
   *Selected.* The format is fixed-length and small (55 characters for version `00`). Parsing it
   needs a regular expression and two zero checks.

### Export

1. **Official `opentelemetry-sdk` with `opentelemetry-exporter-otlp-proto-http`, as an optional
   `otel` extra.** *Selected.* The OTLP encoding, retry with back-off, batch processor, and
   queue limits are maintained by the OpenTelemetry project.
2. **Hand-written OTLP/HTTP JSON exporter on the stdlib.** *Rejected.* It avoids dependencies but
   re-implements a protocol encoder, retry rules, and a batching queue that would all need their
   own tests and would drift from the specification.
3. **OTLP over gRPC (`opentelemetry-exporter-otlp-proto-grpc`).** *Rejected for now.* It pulls in
   `grpcio`, a large native dependency. The OTLP exporter specification makes `http/protobuf` the
   default transport.

## Decision

### 1. W3C Trace Context in `infrastructure/observability/trace_context.py` (stdlib only)

- `parse_traceparent(value: str) -> TraceContext | None` accepts only values matching
  `^[0-9a-f]{2}-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$`, where the version is not `ff`, the
  trace-id is not 32 zeros, and the parent-id is not 16 zeros. Anything else returns `None`.
  `TraceContext` holds `trace_id`, `parent_id`, and `trace_flags`.
- `format_traceparent(trace_id, span_id, sampled) -> str` produces a version `00` header.
- `new_trace_id()` returns `secrets.token_hex(16)` (32 lowercase hex characters), and
  `new_span_id()` returns `secrets.token_hex(8)`. Both regenerate on the all-zero value.
- **Deviation, on purpose.** For a version above `00`, the Recommendation's processing model says
  a receiver should still parse the trace-id and parent-id with the `00` layout, which allows
  trailing fields. The strict regex rejects any value longer than 55 characters, so such a request
  starts a new trace. This loses correlation with a future-version caller but never accepts a
  malformed value. See Open Questions.
- The random-trace-id flag of Trace Context Level 2 is not set. Level 2 is a Candidate
  Recommendation Draft, not a Recommendation.

### 2. Inbound trace ID selection and the `x-trace-id` format change

`handle_request` picks the request trace ID in this order:

1. the trace-id field of `traceparent`, if `parse_traceparent` accepts it (Requirement 10.5);
2. else `x-trace-id`, only if it is exactly 32 lowercase hex characters and not all zeros;
3. else `new_trace_id()` (Requirement 10.6).

An invalid header is ignored, not rejected: the request proceeds with a new ID, and the
`x-trace-id` response header carries that new ID. When both headers are valid and differ,
`traceparent` wins.

This changes the public contract. Today the `x-trace-id` response header echoes any client string
and otherwise starts with `trace_`. After this ADR it is always 32 lowercase hex characters. The
OpenAPI document (ADR-0013) states the format on the response header and on `trace_id` in
`ErrorEnvelope`. The value always fits the `String(64)` columns.

Responses do not include a `traceparent` or `tracestate` header. W3C Trace Context §6.3 warns
that such response headers can reach cross-origin callers. `x-trace-id` remains AgentPay's
support handle.

### 3. One trace ID per request, shared by the tracer

`handle_request` opens a root server span whose trace ID is the request trace ID, and whose
parent is the inbound parent-id when `traceparent` was valid. `_current_trace_id` in `app.py` and
the tracer's context hold the same value, so the audit `trace_id`, the response header, log
records, and exported spans all match.

### 4. Tracer changes (F-26)

- Trace and span IDs come from `trace_context`, with no `trc_` or `spn_` prefix.
- `start_span` returns a span and sets it as current with a context-variable token. `__exit__`
  (and `finish`) reset that token, so the parent span and trace ID are restored.
- Finished spans go into a ring buffer (`collections.deque(maxlen=2048)`). Unfinished spans are
  not stored. `list_spans()` returns the buffer ordered by `start_time`, so a parent that
  finishes after its child is still listed first.
- On finish, the tracer hands a redacted, immutable copy of the span to an optional `SpanSink`.
  With no sink, nothing leaves the process.

### 5. OTLP export as the optional `otel` extra (`infrastructure/observability/otlp_export.py`)

- `pyproject.toml` gains `[project.optional-dependencies] otel = ["opentelemetry-sdk>=1.45.2,<2",
  "opentelemetry-exporter-otlp-proto-http>=1.45.2,<2"]`. Exact pins, owner, licence, and update
  strategy are recorded in ADR-0018. The default install, `uv sync --frozen` in CI, and the
  hermetic suite do not install the extra.
- `otlp_export.configure(endpoint, max_queue)` is the only module that imports `opentelemetry`.
  It does nothing unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set and the import succeeds. The standard
  `OTEL_SDK_DISABLED=true` also disables it.
- **Traces.** The sink converts each finished span to an OpenTelemetry `ReadableSpan` and passes it
  to a `BatchSpanProcessor` wrapping `OTLPSpanExporter` (OTLP/HTTP, protobuf). AgentPay keeps its
  own tracer as the in-process API and the only ID source; the SDK is the export path only.
- **Metrics.** When enabled, each `Counter.increment` and `Histogram.record` is also forwarded to a
  matching OpenTelemetry instrument, read by a `PeriodicExportingMetricReader` with
  `OTLPMetricExporter`. `GET /api/v1/metrics` keeps working unchanged.
- **Endpoint rules.** `OTEL_EXPORTER_OTLP_ENDPOINT` is a base URL. Following the OTLP exporter
  specification, traces go to `<base>/v1/traces` and metrics to `<base>/v1/metrics`, and the
  per-signal variables override that. The endpoint is operator configuration, never agent input.
  In `production`, the `Config_Validator` requires `https` unless the host is loopback (a sidecar
  collector).
- **Misconfiguration.** If the endpoint is set but the extra is not installed, startup raises
  `ConfigValidationError` in `production` and logs a warning elsewhere, so an operator never
  believes export is running when it is not.
- **Bounded queue (Requirement 16.5).** `max_queue` comes from `OTEL_BSP_MAX_QUEUE_SIZE`, read
  through AgentPay configuration and bounded by the `Config_Validator` (1 to 65,536; default 2,048,
  the specification default). The batch processor drops spans once the queue is full and never
  blocks the caller. The other batch settings keep the specification defaults: 5,000 ms schedule
  delay, 30,000 ms export timeout, 512 spans per batch. Metric export uses the default 60,000 ms
  interval. Dropped-span counts are logged at warning level, rate-limited.
- **Sampling.** The default sampler is `always_on`, configurable with the standard
  `OTEL_TRACES_SAMPLER`. The sampled flag on an inbound `traceparent` comes from an untrusted
  caller, and W3C Trace Context §7.2 warns that honouring it naively lets callers drive tracing
  load. The bounded queue and the existing rate limits cap the volume.
- **Shutdown.** On lifespan shutdown (ADR-0012) the processors are flushed, within the drain
  timeout.

### 6. Redaction before export

`infrastructure/observability/redaction.py` (design C11) is applied to span attributes, span event
attributes, the `error.message` attribute, and log records before they reach a sink, a log
handler, or the exporter. It masks keys matching `authorization`, `x-api-key`, `*secret*`,
`*password*`, `*token*`, `dpop`, `card*`, `cvv`, `pan`, and values that look like card numbers
(13 to 19 digits passing the Luhn check). The existing `SensitiveFieldRedactor` in
`domain/audit.py` (~268) matches exact normalised key names only, so it is not reused as is; the
two key lists should be kept consistent.

### 7. Outbound propagation

The shared outbound HTTP helper in the SSRF-filtered request path adds
`traceparent: format_traceparent(trace_id, outbound_span_id, sampled)` to calls to payment
providers, model providers, the JEV adapter, and protocol facilitators (Requirement 16.4). An
inbound `tracestate` is not forwarded to these external systems. It comes from an untrusted
caller, and W3C Trace Context §7.1 advises keeping `tracestate` out of requests to external
systems when it may carry confidential data.

## Why

- W3C Trace Context is a W3C Recommendation and the default propagator in OpenTelemetry
  (`OTEL_PROPAGATORS` lists `tracecontext`). 32-hex IDs are what collectors and tracing back ends
  expect.
- Accepting only well-formed IDs closes the current path where any client string, of any length,
  is echoed in a response header and written to audit rows and `String(64)` columns.
- An optional extra keeps the hermetic suite and local development free of new dependencies, while
  production gets the maintained OTLP exporter instead of a home-made one.
- The batch processor's documented behaviour (drop when full, bounded export timeout) is exactly
  what Requirement 16.5 asks for.
- Keeping AgentPay's tracer as the only ID source and confining `opentelemetry` imports to one
  module means removing or replacing the exporter touches one file.

## Consequences

- **Public contract change.** `x-trace-id` responses become 32 lowercase hex characters. A client
  that sends a non-hex `x-trace-id` gets a different value back. The SDK clients
  (`apps/api/src/agentpay/client.py` ~203, `packages/sdk/src/agentpay_sdk/client.py` ~199) and
  `packages/schemas` (~75, `["string", "null"]`) treat `trace_id` as an opaque string and need
  no change.
- **Audit history keeps mixed formats.** Past audit events keep their `trace_`, `trc_`, or
  client-chosen values. They are not rewritten, because `trace_id` is in the hash preimage and a
  rewrite would break the chain. `scripts/verify_audit_chain.py` (~121) recomputes from the stored
  value, so old chains still verify. Audit consumers must accept both formats.
- **New files.** `infrastructure/observability/trace_context.py`, `redaction.py`,
  `otlp_export.py`, and `json_log_formatter.py` (design C11).
- **New configuration.** `OTEL_EXPORTER_OTLP_ENDPOINT` (and the per-signal and header variables
  read by the SDK), `OTEL_BSP_MAX_QUEUE_SIZE`, `OTEL_TRACES_SAMPLER`, `OTEL_SDK_DISABLED`. Each needs
  an `.env.example` entry. `OTEL_EXPORTER_OTLP_HEADERS` may carry a collector credential, so it is a
  secret under §58 and must never be logged.
- **Dependency tree of the extra.** PyPI metadata for `opentelemetry-exporter-otlp-proto-http`
  1.45.2 lists `requests`, `googleapis-common-protos`, `opentelemetry-proto` (which brings
  `protobuf`), and two packages versioned `0.66b2` (`opentelemetry-exporter-http-transport`,
  `opentelemetry-exporter-otlp-common`). Beta version numbers inside a Production/Stable exporter
  are recorded in ADR-0018. The exporter's HTTP client does not go through AgentPay's SSRF filter;
  that is acceptable only because the endpoint is operator configuration.
- **Converting to `ReadableSpan`** depends on an SDK class constructor, which changes more often
  than the OpenTelemetry API. The version range above and a contract test against the pinned
  version limit that risk.
- **CI.** The default jobs stay hermetic. The export tests (queue bound, redaction before export,
  no-op without the extra) need a job that runs `uv sync --extra otel`.
- **Docs to correct when this lands.** `current-state.md`, `known-limitations.md`,
  `integration-matrix.md`, and the tracer docstring must stop calling the current subsystem
  OpenTelemetry-compatible until the export is tested.

## Affected Existing Tests

Found by searching `apps/api/tests/`, `apps/web/`, `tests/`, `packages/`, and `scripts/` for
`x-trace-id`, `traceparent`, `trc_`, `spn_`, and `trace_` prefixes. None is modified by this ADR.
Each assertion that depends on the old format must be replaced by one that asserts the new rule at
least as strictly (§0.5: tests are not weakened).

Affected (assertions will fail under the new rule):

- `apps/api/tests/unit/test_trace_correlation.py`
  - ~47–68 `test_incoming_trace_id_propagated_to_headers_and_body`: sends
    `trc_custom_inbound_987654` and asserts it is echoed in the header, body, and audit events.
  - ~71–92 `test_omitted_trace_id_auto_generates_valid_trace_id`: asserts the generated ID starts
    with `trace_`. Its docstring and the module docstring (~4–5) say `trc_*`.
  - ~96–110: sends `trc_err_boundary_test_42` and asserts the echo in the header and error envelope.
  - ~115–132: sends `trc_tool_search_11` and asserts the echo on a tool invocation.
  - ~144–189: sends `trc_proto_acp_77` and asserts the echo on the ACP checkout route.
- `apps/api/tests/unit/test_api.py` ~395–411: sends `trace_custom_12345` and asserts the echo in the
  401 envelope, then asserts a generated ID starts with `trace_`.
- `apps/api/tests/unit/test_abuse_observability.py` ~157–196: asserts `len(list_spans()) == 2` and
  `spans[0]` is the root. With finished-span storage the root finishes last, so Decision 4 orders
  `list_spans()` by start time to keep this assertion valid. The test does not check ID prefixes.

Checked and not affected:

- `apps/api/tests/unit/test_request_context_regressions.py` ~31–45 sends `x-trace-id: inner-trace`
  but asserts only that the outer context variable is restored.
- `test_trace_correlation.py` ~197–278, `test_database_persistence.py` ~473–549,
  `test_decision_metadata.py` ~175–184, and `test_cryptographic_tamper_challenger.py` pass
  `trc_…` or other strings straight to the audit ledger or orchestrator. The new rule applies only
  at the HTTP boundary, and the ledger keeps accepting any string.
- `scripts/test_api_live.py` ~184 checks only that `trace_id` is not `None`.
- `apps/web/` has no reference to trace IDs.

## Alternatives Rejected

- **Hand-written OTLP/HTTP JSON exporter**: see Options; it re-implements a maintained protocol
  stack.
- **OpenTelemetry as a required dependency**: makes every install and the hermetic suite carry it.
- **Lenient parsing of future `traceparent` versions**: deferred, see Open Questions.
- **Keep echoing any client `x-trace-id`**: unbounded, unvalidated input in a response header and
  in audit rows.

## Security Impact

Intended effects, none tested yet:

- Removes unvalidated client input from the `x-trace-id` response header, error envelopes, and the
  audit `trace_id` field.
- Closes the unbounded span list (F-26). The unbounded histogram value list in `meter.py` remains
  and should be registered as a separate finding.
- Redaction runs before any telemetry leaves the process, covering Requirement 16.3 for spans and
  logs.
- A collector outage drops telemetry and leaves requests unaffected. The audit ledger, not
  telemetry, remains the record of financial decisions (§45), so dropped spans lose no
  authoritative data.
- New risks: the collector becomes a recipient of request metadata, so metric and span attributes
  must not carry tenant-identifying or personal data beyond what the operator's collector is
  approved to hold. The extra's dependency tree adds supply-chain surface (§57), tracked under
  ADR-0018.
- This is alignment with W3C Trace Context and the OpenTelemetry specification, not certified
  conformance (§108, §144).

Tests required before this can be called done (Requirements 10.5, 10.6, 16.1–16.5): valid
`traceparent` supplies the trace ID; each single-defect mutation (bad length, uppercase, version
`ff`, all-zero trace-id, all-zero parent-id) yields a new ID; a non-hex `x-trace-id` is replaced;
parent restore after a child span; ring buffer holds at most 2,048 spans; redaction of every listed
key and a Luhn-valid number in span attributes before export; an unreachable endpoint with a full
queue leaves request latency unchanged and drops spans; outbound calls carry the request trace ID
in `traceparent`; no-op when the extra is absent.

## Open Questions for Checkpoint 3

1. Should `parse_traceparent` follow the Recommendation's processing model for versions above `00`
   (parse the `00` layout and ignore trailing fields), instead of rejecting anything longer than 55
   characters? The strict form is safer; the lenient form keeps correlation with future callers.
2. Should the sampler honour the inbound sampled flag for authenticated internal callers
   (`parentbased_always_on`), keeping `always_on` only for unauthenticated ones?
3. Should a configured endpoint without the `otel` extra be a startup error in `sandbox` too, not
   only in `production`?
4. Should metric labels be restricted by an allowlist now (for example route template, method,
   status class), so that `tenant_id` and object IDs cannot become high-cardinality labels in the
   collector?
5. Should the 2,048-span ring buffer size be configurable, or fixed? Design C11 fixes it.

## Revisit When

- W3C Trace Context Level 2 becomes a Recommendation; then reconsider setting the random-trace-id
  flag and the version-handling rule above.
- The `ReadableSpan` conversion breaks on an SDK upgrade; then switch the sink to start spans
  through the OpenTelemetry tracer with an explicit parent context.
- AgentPay needs log export over OTLP, not only structured JSON logs to stdout.
- A gRPC-only collector must be supported.
- An advisory affects a package in the `otel` extra.

## Sources

Checked when this ADR was written. Specification text is paraphrased; content was rephrased for
compliance with licensing restrictions.

- [W3C Trace Context](https://www.w3.org/TR/trace-context/): the current Recommendation, published
  23 November 2021 with editorial updates since the 6 February 2020 Recommendation. Used for the
  header format, the processing model (§4.3), and the privacy and security considerations (§6.3,
  §7.1, §7.2).
- [W3C Trace Context Level 2](https://www.w3.org/TR/trace-context-2/): a Candidate Recommendation
  Draft that adds the random-trace-id flag. Not relied on.
- [PyPI: opentelemetry-sdk 1.45.2](https://pypi.org/pypi/opentelemetry-sdk/1.45.2/json): latest
  release at the time of writing (uploaded 29 October 2026), Apache-2.0, Python 3.10 or later,
  empty `vulnerabilities` list in PyPI's feed (a feed snapshot, not a security assessment).
- [PyPI: opentelemetry-exporter-otlp-proto-http 1.45.2](https://pypi.org/pypi/opentelemetry-exporter-otlp-proto-http/1.45.2/json)
  and the [release index](https://pypi.org/simple/opentelemetry-exporter-otlp-proto-http/):
  latest release, Apache-2.0, dependency list as quoted in Consequences.
- [OpenTelemetry Protocol Exporter specification](https://opentelemetry.io/docs/specs/otel/protocol/exporter/):
  `OTEL_EXPORTER_OTLP_ENDPOINT` and per-signal variables, the `/v1/traces` and `/v1/metrics` path
  rule, default `http/protobuf` transport, default endpoint `http://localhost:4318`, retry with
  exponential back-off bounded by the export timeout.
- [OpenTelemetry SDK environment variables](https://opentelemetry.io/docs/specs/otel/configuration/sdk-environment-variables/):
  `OTEL_BSP_MAX_QUEUE_SIZE` default 2,048, `OTEL_BSP_SCHEDULE_DELAY` 5,000 ms,
  `OTEL_BSP_EXPORT_TIMEOUT` 30,000 ms, `OTEL_BSP_MAX_EXPORT_BATCH_SIZE` 512,
  `OTEL_METRIC_EXPORT_INTERVAL` 60,000 ms, `OTEL_TRACES_SAMPLER` values, `OTEL_PROPAGATORS` values.
- [OpenTelemetry Tracing SDK specification, batching processor](https://opentelemetry.io/docs/specs/otel/trace/sdk/):
  spans are dropped once `maxQueueSize` is reached, and export must not block indefinitely. Whether
  the Python implementation logs and drops without blocking must be confirmed by the
  Requirement 16.5 test against the pinned version.
