# Production Serving Guide

## 1. Overview

AgentPay implements a high-reliability, bounded-concurrency production serving architecture conforming to
**ADR-0012**, **F-14**, and **F-27** (Requirements 14.1 through 14.7).

### Architecture

```text
client ──TLS──▶ reverse proxy (nginx or Envoy) ──HTTP/1.1 over TCP──▶ Uvicorn ──▶ agentpay.api.serving:asgi_app
                 TLS, header/body timeouts,                          one worker   peer from scope["client"],
                 body size cap (1 MiB), appends XFF                  per container in-flight limit, thread offload,
                                                                                  body deadline, lifespan drain
```

- **TLS Termination & Edge Protection**: An external reverse proxy (nginx, Envoy, or cloud load balancer)
  terminates TLS, enforces header timeouts, limits maximum request body size to 1 MiB, and appends the
  incoming client IP to `X-Forwarded-For`.
- **ASGI Process**: Runs Uvicorn with `--no-proxy-headers` executing `agentpay.api.serving:asgi_app`.
- **Serving Wrapper (`AsgiServingApp`)**: Bounds concurrent in-flight requests (`AGENTPAY_MAX_INFLIGHT_REQUESTS`,
  default 64) returning HTTP 503 `SERVER_BUSY` when saturated, enforces a cumulative body read deadline
  (`AGENTPAY_BODY_READ_TIMEOUT_SECONDS`, default 30s) returning HTTP 408 `REQUEST_TIMEOUT`, offloads synchronous
  domain execution to worker threads via `asyncio.to_thread`, and gracefully drains in-flight requests on SIGTERM
  up to `AGENTPAY_DRAIN_TIMEOUT_SECONDS` (default 25s).

---

## 2. Reverse Proxy Requirements

Any reverse proxy placed before AgentPay must satisfy:

1. **TLS Termination**: Terminate TLS with valid certificates before proxying over TCP port 8000.
2. **Body Size Limiting**: Enforce a maximum body size of 1 MiB (e.g. `client_max_body_size 1m;` in nginx).
3. **Timeouts**: Enforce header read timeout (e.g. `client_header_timeout 60s;`) and body timeout (`client_body_timeout 30s;`).
4. **Proxy Headers**: Append the client connection address to `X-Forwarded-For` (`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`).
5. **Trusted Network Range**: Run in an IP range declared in `AGENTPAY_TRUSTED_PROXIES` so client IP resolution walks the trusted hops correctly (ADR-0009).

---

## 3. Uvicorn Serving Configuration

The container entry point executes Uvicorn with:

```bash
uvicorn agentpay.api.serving:asgi_app \
  --host 0.0.0.0 \
  --port 8000 \
  --no-proxy-headers \
  --lifespan on \
  --workers 1 \
  --timeout-graceful-shutdown 25 \
  --timeout-keep-alive 5 \
  --no-server-header
```

### Critical Flags

- **`--no-proxy-headers` (Mandatory)**: Disables Uvicorn's default implicit trust of `X-Forwarded-For` from `127.0.0.1`
  or loopback. The application's `ClientIpResolver` is the single source of truth for proxy trust (ADR-0009).
- **`--lifespan on`**: Ensures that wrapper startup hooks initialize worker pools, and shutdown hooks coordinate
  the graceful request drain.
- **`--workers 1`**: One worker process per container. Multi-replica scaling is achieved by running multiple container
  instances rather than in-process worker forks.
- **`--timeout-graceful-shutdown 25`**: Bounds Uvicorn's socket drain on SIGTERM to 25 seconds.

---

## 4. Health and Readiness Probes

AgentPay exposes two probe endpoints:

### Liveness Probe (`GET /api/v1/health`)
- Verifies the process is alive.
- Returns HTTP 200 with basic status and version.

### Readiness Probe (`GET /api/v1/ready`)
- Evaluates operational readiness of critical dependencies (§14.2, §14.3):
  1. `database`: Verifies DB connectivity with `SELECT 1` within 2.0s.
  2. `migrations`: Verifies current database revision matches the Alembic head revision.
  3. `shared_state`: Verifies reachability of the shared rate limiting / locking table.
  4. `payment_provider`: Validates provider credentials configuration without making external network calls.
- **Response**:
  - All checks pass: HTTP 200 `{"status": "READY", "checks": {"database": "OK", "migrations": "OK", "shared_state": "OK", "payment_provider": "OK"}}`.
  - Any check fails: HTTP 503 `{"status": "NOT_READY", "failed_checks": ["database"]}`.
  - Zero secrets, connection strings, passwords, or stack traces are leaked in readiness responses.

---

## 5. Database Migrations

Database schema migrations are **strictly decoupled** from serving startup (§14.7, ADR-0012).
The serving process never creates tables or applies migrations at startup.

Before deploying or starting new serving containers, run the migration job:

```bash
# Execute Alembic migration to head using environment database URL
agentpay migrate
```

If the database is not at head revision, the readiness probe (`GET /api/v1/ready`) returns 503, preventing traffic
from routing to the replica until migrations have completed.

---

## 6. Container Image Security

- **Base Image**: Python 3.12 slim (`python:3.12-slim`).
- **User**: Dedicated unprivileged user `agentpay` with numeric UID `10001:10001`. Application files are owned by `root:root` with read-only permissions (`755`).
- **Secrets**: Zero secrets are baked into the image. All configuration is supplied at runtime via environment variables.

---

## 7. Environment Reference

| Variable | Description | Default |
|---|---|---|
| `AGENTPAY_MAX_INFLIGHT_REQUESTS` | Maximum concurrent in-flight HTTP requests per container | `64` |
| `AGENTPAY_DRAIN_TIMEOUT_SECONDS` | Maximum seconds to wait for in-flight requests on SIGTERM | `25.0` |
| `AGENTPAY_BODY_READ_TIMEOUT_SECONDS` | Cumulative deadline for reading HTTP request body | `30.0` |
| `AGENTPAY_TRUSTED_PROXIES` | Comma-separated CIDR list of trusted reverse proxy addresses (`ClientIpResolver`) | `()` (empty — no implicit trusted proxies) |
| `AGENTPAY_DATABASE_URL` | PostgreSQL connection URL | — |
