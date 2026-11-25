# ADR-0012: Production Serving with Uvicorn Behind a TLS-Terminating Reverse Proxy

## Status

Accepted (2026-11-25, confirmed via Sentinel). Originally proposed under the `production-readiness-gap-closure` spec (task 2.5; Requirements 1.6, 14.1, and 14.7; design row ADR-0012 and component C1). Implemented and verified via `AsgiServingApp` (`apps/api/src/agentpay/api/serving.py`), `ReadinessService` (`GET /api/v1/ready`, `GET /ready`), `agentpay migrate`, and `Dockerfile` (note: live `docker build` remains unexecuted while Docker Desktop daemon is stopped).

Covers finding F-14 (no production serving path) and the transport half of F-27 (design.md).
This ADR does not choose a hosting target, a TLS certificate issuer, or the production proxy
product; those remain escalated under `ESC-01` (Requirement 29.1).

## Context

AgentPay has two transports today, and neither is a production serving path.

**`server.py` threaded server.** `apps/api/src/agentpay/server.py` builds a
`http.server.ThreadingHTTPServer` (~365) with one thread per connection. The handler sets a
10-second socket timeout (`timeout = 10.0`, ~47, asserted by
`test_m6_security_hardening.py::test_f20_server_read_timeout_and_slowloris_mitigation`), caps
bodies at 1 MiB (`MAX_REQUEST_BODY_BYTES`, ~24), and calls the synchronous
`AgentPayApiApp.handle_request` without the peer address (~274). `run_server` (~369–400) calls
`serve_forever()` and stops only on `KeyboardInterrupt`. There is no SIGTERM handling, no drain,
no in-flight limit, and no TLS. `agentpay serve` (`cli.py` ~33–58) uses this server.

**ASGI `__call__`.** `AgentPayApiApp.__call__` (`apps/api/src/agentpay/api/app.py` ~3762–3895)
implements ASGI 3.0 for `http` scopes only. It:

- returns immediately for any other scope type (~3764–3765), so it never answers the ASGI
  `lifespan` protocol and has no startup or shutdown hook;
- reads the body in a loop with a 1 MiB cumulative size cap (~3773–3810) but no time limit;
- calls the synchronous `self.handle_request(...)` directly on the event-loop thread (~3874), so
  one slow database, provider, or model call blocks every other request in that process (F-27);
- never reads `scope["client"]`, so the peer address is lost (F-27; ADR-0009).

**No ASGI server dependency and no image.** `pyproject.toml` lists `alembic`, `psycopg`, and
`sqlalchemy` as runtime dependencies and no ASGI server. There is no `Dockerfile` anywhere in the
repository, and no `infrastructure/docker/` directory (`infrastructure/` contains only
`database/`). `docker-compose.yml` defines only local PostgreSQL and Redis services.

**Migrations are already separate.** `agentpay migrate` exists (`cli.py` ~137–168) and runs
`alembic upgrade head` against the first `alembic.ini` found relative to the working directory.
`alembic.ini` points `script_location` at `infrastructure/database/migrations` at the repository
root, outside the Python package. `migrations/env.py` (~22–24) takes the URL from
`AGENTPAY_DATABASE_URL` or `DATABASE_URL`, and otherwise falls back to the `alembic.ini` default
`sqlite:///./agentpay.db`. In production-like environments `create_app` does not create tables;
it calls `_verify_database_schema_ready` (`api/factory.py` ~301, ~444–447), which checks that
required tables exist but not that the Alembic revision is at head. Requirement 14.2 adds the
revision check to readiness.

## Problem

Which process serves AgentPay in production, and how is it configured, so that:

- a slow request does not block other requests (F-27);
- SIGTERM drains in-flight requests within a bound (Requirement 14.4);
- overload is refused with 503 rather than queued without limit (Requirement 14.5);
- slow header and body delivery cannot hold connections open (Requirement 14.6);
- the client IP trust rule stays in one place (ADR-0009);
- the image runs as a non-root user and schema migration is a separate step (Requirement 14.7)?

## Options

1. **Keep `server.py` as the production server.**
   No new dependency. But it has no graceful drain, a fixed thread-per-connection model with no
   in-flight bound, and stops only on `KeyboardInterrupt`. Adding drain, limits, and signal
   handling would mean writing and maintaining an HTTP server.

2. **Uvicorn running an ASGI wrapper, behind a TLS-terminating reverse proxy (selected).**

3. **Hypercorn** behind the same proxy. Supports HTTP/1.1, HTTP/2, and trio as well as asyncio.
   Smaller user base than Uvicorn.

4. **Granian** behind the same proxy. A Rust HTTP server with HTTP/2 and TLS support. Newer, and
   ships a compiled Rust binary.

5. **Gunicorn with Uvicorn workers.** Uvicorn's deployment guide now points to the separate
   `uvicorn-worker` package for this, and notes that some Uvicorn options, such as
   `--limit-concurrency`, are not supported under Gunicorn. It adds a process manager that a
   one-worker-per-container layout does not need.

## Decision

### 1. Process layout

```text
client ──TLS──▶ reverse proxy (nginx or Envoy) ──HTTP/1.1 over TCP──▶ Uvicorn ──▶ agentpay.api.serving:asgi_app
                 TLS, header/body timeouts,                          one worker   peer from scope["client"],
                 body size cap, appends XFF                          per container in-flight limit, thread offload,
                                                                                  body deadline, lifespan drain
```

- **Reverse proxy.** Terminates TLS and is the only component reachable from outside the
  deployment network. nginx and Envoy are both acceptable. The product is chosen together with
  the hosting target (escalated).
- **Uvicorn.** Runs `agentpay.api.serving:asgi_app` (design C1, task 13.5). One Uvicorn worker
  process per container. Capacity scales by adding replicas, not `--workers`, so the in-flight
  limit and drain logic below are per container and easy to reason about.
- **ASGI wrapper** (`apps/api/src/agentpay/api/serving.py`, tasks 13.5 and 21.2). Holds every
  AgentPay-specific serving rule, so the rules do not depend on one server's flags and the same
  rules apply when the wrapper is driven by a test harness.

### 2. Uvicorn configuration

The container runs Uvicorn with, at minimum:

```text
uvicorn agentpay.api.serving:asgi_app
  --host 0.0.0.0 --port 8000
  --no-proxy-headers
  --lifespan on
  --workers 1
  --timeout-graceful-shutdown <AGENTPAY_DRAIN_TIMEOUT_SECONDS, default 25>
  --timeout-keep-alive 5
  --no-server-header
```

- **`--no-proxy-headers` is mandatory.** In current Uvicorn, proxy-header handling is **on by
  default**. It rewrites the client address from `X-Forwarded-For` and the scheme from
  `X-Forwarded-Proto` for connections from addresses in `--forwarded-allow-ips`, which defaults to
  `$FORWARDED_ALLOW_IPS` or else `127.0.0.1` and `::1`. A proxy on the same host or in the same pod
  would therefore be trusted without any AgentPay configuration, and the trust rule would be split
  between Uvicorn and `AGENTPAY_TRUSTED_PROXIES`. With `--no-proxy-headers`,
  `scope["client"]` is the real TCP peer and ADR-0009 is the only trust rule. Task 21.3 adds a
  test that fails if the image command omits this flag.
- **TCP, not a Unix domain socket.** Uvicorn's nginx example uses a Unix socket, but its own docs
  note that `scope["client"]` is `None` behind a Unix socket. Under ADR-0009 every request would
  then resolve to the shared `"unknown"` client bucket. TCP keeps the proxy's address visible so
  `AGENTPAY_TRUSTED_PROXIES` can match it. Port 8000 must be reachable only from the proxy.
- **`--lifespan on`** makes a failed wrapper startup stop the process instead of serving traffic.
  In Uvicorn's source, a lifespan startup failure exits the process with a startup-failure code.
- **`--timeout-graceful-shutdown`** bounds Uvicorn's own drain (section 5). Without it, Uvicorn
  waits for open connections with no time limit.
- **`--no-server-header`** stops the version banner. `--timeout-keep-alive` stays at Uvicorn's
  default of 5 seconds and is written out so the value is visible in review.
- **`--limit-concurrency` is not used** for AgentPay's limit. It counts connections and tasks,
  not in-flight requests, and its 503 response is a plain-text `Service Unavailable` body rather
  than AgentPay's error envelope. The wrapper limit in section 4 replaces it.
- Uvicorn is not given TLS options. TLS ends at the proxy.

### 3. Reverse proxy requirements

Whichever proxy is chosen must:

- terminate TLS with certificates from the escalated issuer decision;
- enforce a header-read timeout (nginx `client_header_timeout`, default 60 s; Envoy HTTP
  connection manager `request_headers_timeout`) and a body
  timeout (nginx `client_body_timeout`; Envoy `request_timeout` or `stream_idle_timeout`).
  Values are set in `docs/operations/production-serving.md` (task 21.3); this ADR requires that
  they are set, not their exact numbers;
- cap request bodies at the application limit of 1 MiB (nginx `client_max_body_size`), so
  oversized bodies are refused before they reach Uvicorn;
- append the address it received the connection from to `X-Forwarded-For` (nginx
  `$proxy_add_x_forwarded_for`; Envoy `use_remote_address`), so ADR-0009's right-to-left walk
  finds the client;
- run in a network range listed in `AGENTPAY_TRUSTED_PROXIES` and in no broader range.

Header-read timeouts can only be enforced here. Uvicorn's settings list no header-read timeout
(only `--timeout-keep-alive` between requests), and the ASGI wrapper receives the request scope
only after Uvicorn has parsed the complete header block. nginx's `client_body_timeout` applies
between two reads, not to the whole body, so a client sending one byte just inside each interval
is not stopped by it. The wrapper's cumulative body deadline (section 4) covers that case.

### 4. ASGI wrapper rules

`agentpay.api.serving:asgi_app` wraps `AgentPayApiApp` and:

- **Peer address.** Passes the host element of `scope["client"]` to `handle_request` as
  `peer_address`, or `None` when it is absent (ADR-0009).
- **In-flight limit.** Admits at most `AGENTPAY_MAX_INFLIGHT_REQUESTS` (default 64) requests at a
  time. Over the limit it returns 503 with error code `SERVER_BUSY` in the standard error envelope
  immediately, without queueing. A slot is released when the worker thread running the request
  finishes, not when the asyncio task finishes or is cancelled, because cancelling the task does
  not stop the thread.
- **Body deadline.** Enforces a cumulative deadline for reading the whole body, in addition to the
  existing 1 MiB size cap. The setting name and default are chosen in task 21.2.
- **Thread offload (F-27).** Runs the synchronous `handle_request` through `asyncio.to_thread`.
  Python propagates the current `contextvars.Context` into the thread, so `handle_request`'s own
  trace-ID and response-header context variables (`app.py` ~1040–1041) keep working.
  `asyncio.to_thread` uses the event loop's default executor, whose default size since Python 3.8
  is `min(32, os.cpu_count() + 4)`. That is below the in-flight limit of 64, so admitted requests
  would wait in the executor queue. On lifespan startup the wrapper installs a default
  `ThreadPoolExecutor` with `max_workers` equal to `AGENTPAY_MAX_INFLIGHT_REQUESTS`.
- **Lifespan.** Answers `lifespan.startup` and `lifespan.shutdown`. On shutdown it stops admitting
  requests (late arrivals get the same 503 `SERVER_BUSY`) and waits up to
  `AGENTPAY_DRAIN_TIMEOUT_SECONDS` (default 25) for worker threads that are still running.
- The existing `AgentPayApiApp.__call__` delegates to the wrapper (task 13.5), so the current
  ASGI tests keep exercising one code path.

### 5. Shutdown sequence

Read from Uvicorn's `Server.shutdown` source, the order on SIGTERM is:

1. Uvicorn closes its listening sockets and asks every open connection to shut down (idle
   keep-alive connections close; active ones close after their response).
2. Uvicorn waits for connections and request tasks to finish, for at most
   `--timeout-graceful-shutdown` seconds. On timeout it cancels the remaining tasks.
3. Uvicorn sends `lifespan.shutdown` to the application.

So the wrapper sees `lifespan.shutdown` only after Uvicorn's own drain. The design (C1) describes
the wrapper's lifespan handler as the drain; under Uvicorn that is not the order. The two parts
work as follows:

- Requirement 14.4's drain bound for HTTP requests is `--timeout-graceful-shutdown`, set from
  `AGENTPAY_DRAIN_TIMEOUT_SECONDS`.
- The wrapper's lifespan wait covers `handle_request` threads whose tasks Uvicorn cancelled in
  step 2. Those threads may be in the middle of a payment or order write, and the wait gives them
  up to `AGENTPAY_DRAIN_TIMEOUT_SECONDS` more to finish.
- Worst-case shutdown is therefore about twice the drain timeout (about 50 s at the default). The
  hosting platform's termination grace period must be longer than that, or the process is killed
  mid-request.

If the process is killed mid-request anyway, existing controls apply: payment state is
reconciled through the provider rather than assumed (§43), and client retries hit the
idempotency store (§42). This ADR does not change either.

### 6. Container image (task 21.3)

- Python 3.12 slim base image, pinned by digest.
- Dependencies installed from `uv.lock` with the frozen lock and without dev dependencies.
- A dedicated unprivileged user with a numeric UID, set with `USER`. Application files are owned
  by root and not writable by that user. The image is compatible with a read-only root
  filesystem.
- No secrets in the image, its layers, or build arguments. Configuration arrives through the
  environment at run time.
- The image contains `alembic.ini` and `infrastructure/database/migrations/`, so the same image
  runs both the server and the migrate step.
- The default command is the Uvicorn command in section 2.

### 7. Separate migrate step

- `agentpay migrate` runs as a one-off job before new serving replicas start, once per release.
  The serving process never runs migrations. Production-like configurations already refuse to
  create tables at startup (`factory.py` ~444–447).
- Exactly one migrate job runs per release. This ADR does not rely on Alembic serializing
  concurrent runs.
- The readiness endpoint (task 21.1) returns 503 until the database revision equals the head
  revision, so a replica started before the migrate job finishes receives no traffic.
- The database URL is passed through `AGENTPAY_DATABASE_URL`, not `--db-url`, because command
  arguments are visible in process listings.

### 8. `server.py`

`server.py` and `agentpay serve` stay as the local development server, including SPA static
serving with `--with-web`. They are not a supported production configuration. Design C1's fixes
to `server.py` (peer address, `/.well-known/` prefix, `PATCH`, Control Center CSP) still apply.

## Why

- Uvicorn is the server already named in the design's dependency row (ADR-0018). It supports
  ASGI lifespan, graceful shutdown with a timeout, and an explicit switch to turn proxy-header
  handling off. Its PyPI release files are published with provenance attestations, which fits
  §57.
- Behind a TLS-terminating proxy, the backend hop does not need HTTP/2 or TLS, so the main
  features that distinguish Hypercorn and Granian are not needed here.
- Putting the in-flight limit, body deadline, peer address, thread offload, and drain wait in the
  wrapper keeps AgentPay's serving rules in AgentPay code, where they are unit-testable through an
  ASGI harness (task 21.5) and portable if the server is ever swapped.
- Disabling Uvicorn's proxy headers keeps ADR-0009 the single trust rule. Uvicorn's default
  trust of loopback is a reasonable library default, but in a sidecar or same-host layout it would
  silently trust forwarding headers.

## Consequences

- **New code.** `api/serving.py` (tasks 13.5, 21.2); `AgentPayApiApp.__call__` delegates to it.
  New settings `AGENTPAY_MAX_INFLIGHT_REQUESTS`, `AGENTPAY_DRAIN_TIMEOUT_SECONDS`, and a body-read
  deadline in `config/config.py`, each with a Config_Validator rule and an `.env.example` entry.
- **New dependency.** `uvicorn` as a runtime dependency. Version pin, owner, licence, and update
  strategy are recorded in ADR-0018 (task 2.11), not here.
- **New files.** `Dockerfile` and `docs/operations/production-serving.md` (task 21.3).
- **Public API.** One new error code, `SERVER_BUSY` (HTTP 503), which the OpenAPI document
  (ADR-0013) must declare. No existing route changes.
- **Error envelope on early rejections.** 503 and body-deadline responses come from the wrapper
  and use the standard error envelope and security headers, like the existing 413/415/422 paths
  in `__call__`.
- **Capacity.** Up to 64 concurrent `handle_request` threads per container can exceed the
  SQLAlchemy engine's connection pool, which `create_database_engine` (`session.py` ~14–29)
  leaves at SQLAlchemy's defaults. Excess threads then wait for a pooled connection. Pool sizing
  is not decided here (see Open Questions).
- **Static Control Center.** The ASGI app serves only API routes. In production the built
  `apps/web/dist` bundle is served by the proxy or a separate static host, which must send the
  Control Center CSP from design C1.
- **Existing tests.** ASGI tests that call `AgentPayApiApp.__call__` directly
  (`test_asgi_transport_regressions.py`, `test_api_rate_limiting.py::test_asgi_429_response_headers`,
  and the ASGI case in `test_adversarial_threat_harness.py` ~882–906) send `http` scopes only and
  must keep passing once `__call__` delegates to the wrapper. `server.py` tests
  (`test_live_server_e2e.py`, `test_http_transport_regressions.py`, `test_m6_security_hardening.py`)
  are unaffected. Found by searching the test tree; none were run for this ADR.
- **Domain purity.** Unchanged. All of this lives in `api/`, `config/`, and deployment files.

## Alternatives Rejected

- **Keep `server.py`**: see Option 1. Rejected for missing drain and limits, not for a defect.
- **Hypercorn**: technically suitable. Not chosen because its main extras (HTTP/2, trio) are not
  used behind a TLS-terminating proxy, and the wrapper design would be the same.
- **Granian**: technically suitable. Not chosen because it is newer and adds a compiled Rust
  component to the supply chain without a feature this deployment needs.
- **Gunicorn with Uvicorn workers**: see Option 5.
- **Uvicorn proxy headers with `--forwarded-allow-ips`**: rejected in ADR-0009 Option 2.
- **Running migrations at serving startup**: every replica would race to migrate, and a failed
  migration would take down serving instead of failing a single job.

## Security Impact

Intended effects, none of them tested yet:

- Closes the event-loop blocking half of F-27. A slow dependency call ties up one thread, not the
  whole worker.
- Bounds per-container concurrency and refuses overload with 503 instead of unbounded queueing
  (§62; OWASP API4:2023, unrestricted resource consumption).
- Slow-header and slow-body clients are cut off at the proxy, and slow bodies also by the
  wrapper's cumulative deadline.
- `--no-proxy-headers` prevents Uvicorn from overriding ADR-0009. A deployment that drops the
  flag would reintroduce a second trust rule, which is why task 21.3 tests for it.
- The non-root user, root-owned application files, and secret-free image limit what a code
  execution bug in the process can change.
- Removing the flag or exposing Uvicorn's port directly would lose the header-read timeout.
  Port exposure is a deployment control this ADR states but cannot enforce in code.

## Human Escalation

Under Requirement 29.1 and §139, the following are not decided autonomously and are recorded as
`ESCALATED` in the Gap_Register when task 21.3 reaches them:

- the production hosting target (and with it, nginx versus Envoy, the replica count, the
  termination grace period, and network policy restricting port 8000 to the proxy);
- the TLS certificate issuer and how certificates and private keys are stored and rotated;
- production database roles and credentials, including whether the migrate job uses a
  DDL-capable role separate from the serving role, and the secret manager that holds them;
- the production values of `AGENTPAY_TRUSTED_PROXIES`.

## Open Questions for Checkpoint 3

1. **Header-read deadline in the wrapper.** The design row and task 21.2 place header-read
   timeouts in the wrapper as well as the proxy. As explained in section 3, the wrapper cannot
   observe header reading. Proposed: header-read timeouts live at the proxy only, and task 21.5's
   "slow header reads time out" case is tested against the proxy configuration or dropped from the
   ASGI harness.
2. **Drain order.** Accept section 5's reading, in which Requirement 14.4's bound comes from
   `--timeout-graceful-shutdown` and the wrapper's lifespan wait covers orphaned threads, as a
   correction to design C1's sentence that the wrapper's lifespan handler is the drain.
3. **Passing the drain timeout to Uvicorn.** Either the image entrypoint expands
   `AGENTPAY_DRAIN_TIMEOUT_SECONDS` into `--timeout-graceful-shutdown`, or a small launcher calls
   `uvicorn.run()` with values from `AppConfig`. Proposed: the entrypoint, to avoid a new CLI
   command.
4. **Database pool sizing** relative to `AGENTPAY_MAX_INFLIGHT_REQUESTS`, to be set from a load
   test rather than guessed.
5. **`agentpay migrate` without a database URL** currently falls back to the `alembic.ini` SQLite
   default. Proposed for task 21.3: fail with a non-zero exit in production-like environments when
   neither `AGENTPAY_DATABASE_URL` nor `DATABASE_URL` is set.

## Revisit When

- A Uvicorn release changes the default or name of `--proxy-headers`, `--forwarded-allow-ips`,
  `--timeout-graceful-shutdown`, or the shutdown order in section 5. Uvicorn is still on 0.x
  releases with a "Beta" development-status classifier, so flags are re-checked on each upgrade.
- Measurements show one process per container is the bottleneck, and multiple workers per
  container are needed.
- `handle_request` becomes natively async, which would remove the thread offload and change the
  drain logic.
- The hosting target provides its own TLS-terminating load balancer that can enforce the
  section 3 timeouts, which may remove the separate proxy.
- HTTP/2 or HTTP/3 is required on the backend hop.

## Sources

Checked when this ADR was written. Content was rephrased for compliance with licensing
restrictions.

- [Uvicorn on PyPI](https://pypi.org/project/uvicorn/): release 0.54.0, uploaded 2026-09-25,
  release files published with provenance; lists Hypercorn, Granian, and Daphne as alternative
  ASGI servers. [PyPI JSON metadata](https://pypi.org/pypi/uvicorn/json) gives the development
  status classifier.
- [Uvicorn settings](https://uvicorn.dev/settings/): `--proxy-headers` / `--no-proxy-headers`
  (enabled by default, limited to `--forwarded-allow-ips`), `--forwarded-allow-ips` (defaults to
  `$FORWARDED_ALLOW_IPS`, else `127.0.0.1` and `::1`), `--lifespan`, `--limit-concurrency`,
  `--timeout-keep-alive`, `--timeout-graceful-shutdown`, `--no-server-header`, `--workers`.
- [Uvicorn deployment guide](https://uvicorn.dev/deployment/): running behind nginx, the
  proxy-headers section, the note that `scope["client"]` is `None` behind a Unix socket, and the
  Gunicorn worker guidance.
- [Uvicorn `server.py` source, `main` branch](https://github.com/Kludex/uvicorn/blob/main/uvicorn/server.py):
  SIGTERM handling and the shutdown order (close listeners, drain with timeout, then lifespan
  shutdown).
- [Uvicorn `flow_control.py` source](https://github.com/Kludex/uvicorn/blob/main/uvicorn/protocols/http/flow_control.py):
  the plain-text 503 response used by `--limit-concurrency`.
- [nginx `ngx_http_core_module`](https://nginx.org/en/docs/http/ngx_http_core_module.html):
  `client_header_timeout`, `client_body_timeout` (between two reads), `client_max_body_size`.
- [Envoy HTTP connection manager API](https://www.envoyproxy.io/docs/envoy/latest/api-v3/extensions/filters/network/http_connection_manager/v3/http_connection_manager.proto):
  `request_headers_timeout`, `request_timeout`, `stream_idle_timeout`, `use_remote_address`.
- [Python 3.12 `asyncio.to_thread`](https://docs.python.org/3.12/library/asyncio-task.html#running-in-threads):
  context propagation into the thread.
- [Python 3.12 `concurrent.futures.ThreadPoolExecutor`](https://docs.python.org/3.12/library/concurrent.futures.html#threadpoolexecutor):
  default `max_workers` of `min(32, os.cpu_count() + 4)`.
