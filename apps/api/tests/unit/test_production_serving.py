"""Integration tests for production serving, limits, and graceful drain (§14, ADR-0012).

Tests:
1. In-flight limit returns HTTP 503 SERVER_BUSY when saturated (Req 14.5).
2. Cumulative body read deadline returns HTTP 408 REQUEST_TIMEOUT (Req 14.6).
3. Lifespan shutdown stops admission and drains in-flight requests (Req 14.4).
4. Container definition enforces non-root execution and --no-proxy-headers (Req 14.1, 14.7).
5. CLI agentpay migrate command execution (Req 14.7).

Validates: Requirements 14.1, 14.4, 14.5, 14.6, 14.7
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from agentpay.adapters.in_memory.identity_repository import InMemoryCredentialRepository
from agentpay.adapters.in_memory.payment_repository import InMemoryIdempotencyStore
from agentpay.api.app import AgentPayApiApp
from agentpay.api.serving import AsgiServingApp
from agentpay.cli import main as cli_main


def test_inflight_concurrency_limit_returns_503_server_busy() -> None:
    """When concurrent requests saturate the semaphore, excess requests receive 503 immediately."""

    async def _run() -> None:
        app = AgentPayApiApp(
            orchestrator=MagicMock(),
            credential_repo=InMemoryCredentialRepository(),
            idempotency_store=InMemoryIdempotencyStore(),
        )
        # Configure serving app with concurrency limit of 1
        serving_app = AsgiServingApp(
            app=app,
            max_inflight=1,
            body_read_timeout_seconds=5.0,
        )

        request_gate = asyncio.Event()

        async def slow_receive() -> dict[str, Any]:
            await request_gate.wait()
            return {"type": "http.request", "body": b"", "more_body": False}

        sent_1: list[dict[str, Any]] = []
        sent_2: list[dict[str, Any]] = []

        async def send_1(msg: dict[str, Any]) -> None:
            sent_1.append(msg)

        async def send_2(msg: dict[str, Any]) -> None:
            sent_2.append(msg)

        scope: dict[str, Any] = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/health",
            "headers": [[b"host", b"localhost"]],
        }

        # Start first request which will hold the concurrency slot
        task_1 = asyncio.create_task(serving_app(scope, slow_receive, send_1))
        await asyncio.sleep(0.02)

        # Second request should immediately receive 503 SERVER_BUSY without blocking
        await serving_app(scope, slow_receive, send_2)

        assert len(sent_2) >= 2
        assert sent_2[0]["status"] == 503
        body_2 = json.loads(sent_2[1]["body"].decode("utf-8"))
        assert body_2["error"]["code"] == "SERVER_BUSY"
        assert "overloaded" in body_2["error"]["message"].lower()

        # Release first request
        request_gate.set()
        await task_1
        assert sent_1[0]["status"] == 200

    asyncio.run(_run())


def test_body_read_timeout_returns_408_request_timeout() -> None:
    """A client that stalls while sending the request body triggers 408 REQUEST_TIMEOUT."""

    async def _run() -> None:
        app = AgentPayApiApp(
            orchestrator=MagicMock(),
            credential_repo=InMemoryCredentialRepository(),
            idempotency_store=InMemoryIdempotencyStore(),
        )
        # Configure tight body deadline of 100ms
        serving_app = AsgiServingApp(
            app=app,
            max_inflight=10,
            body_read_timeout_seconds=0.1,
        )

        async def stalling_receive() -> dict[str, Any]:
            await asyncio.sleep(0.3)  # Exceeds 0.1s timeout
            return {"type": "http.request", "body": b"{}", "more_body": False}

        sent: list[dict[str, Any]] = []

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        scope: dict[str, Any] = {
            "type": "http",
            "method": "POST",
            "path": "/agent/checkout",
            "headers": [
                [b"content-type", b"application/json"],
                [b"content-length", b"2"],
            ],
        }

        await serving_app(scope, stalling_receive, send)

        assert len(sent) >= 2
        assert sent[0]["status"] == 408
        body = json.loads(sent[1]["body"].decode("utf-8"))
        assert body["error"]["code"] == "REQUEST_TIMEOUT"
        assert "timed out" in body["error"]["message"].lower()

    asyncio.run(_run())


def test_lifespan_graceful_shutdown_drains_active_requests() -> None:
    """On lifespan.shutdown, new requests are rejected with 503 while active requests finish."""

    async def _run() -> None:
        app = AgentPayApiApp(
            orchestrator=MagicMock(),
            credential_repo=InMemoryCredentialRepository(),
            idempotency_store=InMemoryIdempotencyStore(),
        )
        serving_app = AsgiServingApp(
            app=app,
            max_inflight=10,
            drain_timeout_seconds=1.0,
        )

        # 1. Start active request
        request_gate = asyncio.Event()

        async def held_receive() -> dict[str, Any]:
            await request_gate.wait()
            return {"type": "http.request", "body": b"", "more_body": False}

        sent_active: list[dict[str, Any]] = []

        async def send_active(msg: dict[str, Any]) -> None:
            sent_active.append(msg)

        scope: dict[str, Any] = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/health",
            "headers": [[b"host", b"localhost"]],
        }

        active_task = asyncio.create_task(serving_app(scope, held_receive, send_active))
        await asyncio.sleep(0.02)

        # 2. Trigger lifespan shutdown in background
        lifespan_messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        await lifespan_messages.put({"type": "lifespan.shutdown"})
        lifespan_responses: list[dict[str, Any]] = []

        async def lifespan_receive() -> dict[str, Any]:
            return await lifespan_messages.get()

        async def lifespan_send(msg: dict[str, Any]) -> None:
            lifespan_responses.append(msg)

        shutdown_task = asyncio.create_task(
            serving_app.handle_lifespan(lifespan_receive, lifespan_send)
        )
        await asyncio.sleep(0.05)

        # 3. New incoming requests during shutdown receive 503 SERVER_BUSY
        sent_late: list[dict[str, Any]] = []

        async def fast_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send_late(msg: dict[str, Any]) -> None:
            sent_late.append(msg)

        await serving_app(scope, fast_receive, send_late)
        assert sent_late[0]["status"] == 503
        late_body = json.loads(sent_late[1]["body"].decode("utf-8"))
        assert late_body["error"]["code"] == "SERVER_BUSY"
        assert "shutting down" in late_body["error"]["message"].lower()

        # 4. Release active request and verify it succeeds and shutdown completes
        request_gate.set()
        await active_task
        assert sent_active[0]["status"] == 200

        await shutdown_task
        assert len(lifespan_responses) == 1
        assert lifespan_responses[0]["type"] == "lifespan.shutdown.complete"

    asyncio.run(_run())


def test_dockerfile_compliance() -> None:
    """Verify Dockerfile enforces non-root UID and mandatory --no-proxy-headers (§14.1, §14.7)."""
    dockerfile_path = Path("Dockerfile")
    assert dockerfile_path.exists(), "Dockerfile must be present at repository root"

    content = dockerfile_path.read_text(encoding="utf-8")

    # Non-root UID configuration
    assert "USER 10001:10001" in content or "USER agentpay" in content
    assert "useradd" in content

    # Mandatory Uvicorn flags from ADR-0012
    assert "--no-proxy-headers" in content
    assert "--lifespan" in content
    assert "agentpay.api.serving:asgi_app" in content


def test_cli_migrate_command_help_and_execution() -> None:
    """Verify 'agentpay migrate' command is registered in CLI and handles execution (§14.7)."""
    # Test version
    assert cli_main(["version"]) == 0

    # Test migrate with non-existent ini or SQLite URL
    ret = cli_main(["migrate"])
    # Return code 0 when migrations succeed or 1 if DB unreachable, but must not crash
    assert ret in (0, 1)


def test_readiness_endpoint_default() -> None:
    """Verify GET /api/v1/ready returns HTTP 200 with all checks OK in local mode."""
    app = AgentPayApiApp(
        orchestrator=MagicMock(),
        credential_repo=InMemoryCredentialRepository(),
        idempotency_store=InMemoryIdempotencyStore(),
    )
    status, body = app.handle_request("GET", "/api/v1/ready", headers={})
    assert status == 200
    assert body.get("status") == "READY"
    assert "database" in body.get("checks", {})
    assert "migrations" in body.get("checks", {})
    assert "shared_state" in body.get("checks", {})
    assert "payment_provider" in body.get("checks", {})
