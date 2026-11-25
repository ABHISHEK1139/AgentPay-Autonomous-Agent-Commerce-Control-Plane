"""ASGI production serving wrapper (§13, ADR-0012, F-14, F-27).

Provides:
- In-flight request concurrency bounding with 503 SERVER_BUSY
- Cumulative body read deadline with 408 REQUEST_TIMEOUT
- Lifespan startup (executor configuration) and graceful shutdown (SIGTERM drain)
- Thread offload for synchronous domain request handling
- Peer address extraction from ASGI scope client
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("agentpay.serving")

MAX_REQUEST_BODY_BYTES = 1024 * 1024  # 1 MiB (§13, ADR-0012)

STANDARD_SECURITY_HEADERS: list[tuple[bytes, bytes]] = [
    (b"content-type", b"application/json"),
    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"),
    (b"strict-transport-security", b"max-age=63072000; includeSubDomains; preload"),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
]


class PayloadTooLargeError(Exception):
    """Request body exceeded MAX_REQUEST_BODY_BYTES."""


class AsgiServingApp:
    """Production ASGI wrapper with concurrency control, timeouts, and graceful drain."""

    def __init__(
        self,
        app: Any | None = None,
        *,
        app_factory: Callable[[], Any] | None = None,
        max_inflight: int = 64,
        drain_timeout_seconds: float = 25.0,
        body_read_timeout_seconds: float = 30.0,
    ) -> None:
        self._app = app
        self._app_factory = app_factory
        self.max_inflight = max(1, max_inflight)
        self.drain_timeout_seconds = max(0.1, drain_timeout_seconds)
        self.body_read_timeout_seconds = max(0.1, body_read_timeout_seconds)
        self._semaphore = asyncio.Semaphore(self.max_inflight)
        self._inflight_threads = 0
        self._shutting_down = False
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None

    def get_app(self) -> Any:
        if self._app is None:
            if self._app_factory is not None:
                self._app = self._app_factory()
            else:
                from agentpay.api.factory import create_app

                self._app = create_app()
        return self._app

    async def _send_error(
        self,
        send: Any,
        status: int,
        code: str,
        message: str,
        request_id: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Send standard error envelope response."""
        err_body = {
            "error": {
                "code": code,
                "message": message,
                "request_id": request_id,
            }
        }
        if details:
            err_body["error"]["details"] = details  # type: ignore[assignment]
        raw_bytes = json.dumps(err_body).encode("utf-8")
        hdrs: list[tuple[bytes, bytes]] = list(STANDARD_SECURITY_HEADERS)
        hdrs.append((b"content-length", str(len(raw_bytes)).encode("latin1")))

        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [[k, v] for k, v in hdrs],
            }
        )
        await send({"type": "http.response.body", "body": raw_bytes})

    async def _read_body(self, receive: Any) -> bytes:
        """Read request body chunks up to MAX_REQUEST_BODY_BYTES."""
        body_bytes = b""
        more_body = True
        while more_body:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return b""
            chunk = message.get("body", b"")
            if len(body_bytes) + len(chunk) > MAX_REQUEST_BODY_BYTES:
                raise PayloadTooLargeError()
            body_bytes += chunk
            more_body = message.get("more_body", False)
        return body_bytes

    async def handle_lifespan(self, receive: Any, send: Any) -> None:
        """Manage lifespan events: configure executor on startup, drain on shutdown."""
        while True:
            message = await receive()
            msg_type = message.get("type")
            if msg_type == "lifespan.startup":
                try:
                    loop = asyncio.get_running_loop()
                    self._executor = concurrent.futures.ThreadPoolExecutor(
                        max_workers=self.max_inflight,
                        thread_name_prefix="agentpay-worker",
                    )
                    loop.set_default_executor(self._executor)
                    self.get_app()
                    await send({"type": "lifespan.startup.complete"})
                except Exception as exc:
                    await send({"type": "lifespan.startup.failed", "message": str(exc)})
                    return
            elif msg_type == "lifespan.shutdown":
                self._shutting_down = True
                # Graceful drain: wait for in-flight requests to complete up to drain timeout
                deadline = time.monotonic() + self.drain_timeout_seconds
                while self._inflight_threads > 0 and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                if self._executor is not None:
                    self._executor.shutdown(wait=False, cancel_futures=True)
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            await self.handle_lifespan(receive, send)
            return
        if scope_type != "http":
            return

        method = scope.get("method", "GET").upper()
        path = scope.get("path", "/")
        raw_qs = scope.get("query_string", b"")
        if isinstance(raw_qs, bytes):
            qs = raw_qs.decode("latin1")
        elif raw_qs:
            qs = str(raw_qs)
        else:
            qs = ""
        request_target = f"{path}?{qs}" if qs else path
        raw_headers = scope.get("headers", [])
        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in raw_headers}
        req_id = headers.get("x-request-id", f"req_{uuid.uuid4().hex[:12]}")

        # 1. Reject new requests if shutting down (§14.4)
        if self._shutting_down:
            await self._send_error(
                send,
                503,
                "SERVER_BUSY",
                "Server is shutting down and no longer accepting new requests",
                req_id,
            )
            return

        # 2. In-flight concurrency limit (§14.5)
        # Check if saturated before acquiring without blocking/queueing
        if self._semaphore.locked():
            await self._send_error(
                send,
                503,
                "SERVER_BUSY",
                "Server is currently overloaded. Max in-flight requests exceeded.",
                req_id,
                details={"max_inflight": self.max_inflight},
            )
            return

        try:
            await self._semaphore.acquire()
        except (asyncio.CancelledError, Exception):
            return

        self._inflight_threads += 1
        try:
            # 3. Cumulative body read deadline (§14.6)
            try:
                body_bytes = await asyncio.wait_for(
                    self._read_body(receive),
                    timeout=self.body_read_timeout_seconds,
                )
            except TimeoutError:
                await self._send_error(
                    send,
                    408,
                    "REQUEST_TIMEOUT",
                    f"Request body read timed out after {self.body_read_timeout_seconds}s",
                    req_id,
                )
                return
            except PayloadTooLargeError:
                await self._send_error(
                    send,
                    413,
                    "PAYLOAD_TOO_LARGE",
                    "Request body exceeds maximum permitted size",
                    req_id,
                )
                return

            # Check content-type for mutating verbs
            if method in ("POST", "PUT", "PATCH") and body_bytes:
                ct = headers.get("content-type", "").strip().lower()
                if not ct.startswith("application/json"):
                    await self._send_error(
                        send,
                        415,
                        "UNSUPPORTED_MEDIA_TYPE",
                        "Content-Type must be application/json for mutating requests",
                        req_id,
                    )
                    return

            # Parse JSON body
            body_json = None
            if body_bytes:
                try:
                    body_json = json.loads(body_bytes.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    await self._send_error(
                        send,
                        422,
                        "INVALID_REQUEST_BODY",
                        "Request body must be valid JSON",
                        req_id,
                    )
                    return

            # 4. Offload synchronous domain execution to worker thread (§14.4, F-27)
            client_tuple = scope.get("client")
            peer_addr = client_tuple[0] if client_tuple and len(client_tuple) > 0 else None
            app_instance = self.get_app()

            response = await asyncio.to_thread(
                app_instance.handle_request,
                method,
                request_target,
                headers,
                body_json,
                raw_body=body_bytes,
                peer_address=peer_addr,
            )

            status_code, resp_data = response
            resp_bytes = json.dumps(resp_data).encode("utf-8")

            resp_headers: list[list[bytes]] = [
                [b"content-type", b"application/json"],
                [b"content-length", str(len(resp_bytes)).encode("latin1")],
            ]
            if hasattr(response, "headers") and response.headers:
                for hk, hv in response.headers.items():
                    if hk.lower() not in ("content-type", "content-length"):
                        resp_headers.append([hk.encode("latin1"), hv.encode("latin1")])

            # Apply standard security headers
            for sec_k, sec_v in STANDARD_SECURITY_HEADERS:
                if not any(h[0].lower() == sec_k.lower() for h in resp_headers):
                    resp_headers.append([sec_k, sec_v])

            await send(
                {
                    "type": "http.response.start",
                    "status": status_code,
                    "headers": resp_headers,
                }
            )
            await send({"type": "http.response.body", "body": resp_bytes})

        finally:
            self._inflight_threads -= 1
            self._semaphore.release()


_app_instance: Any = None
_serving_instance: AsgiServingApp | None = None


async def asgi_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    """Canonical ASGI entry point for production servers (Uvicorn)."""
    global _app_instance, _serving_instance
    if _serving_instance is None:
        from agentpay.api.factory import create_app

        if _app_instance is None:
            _app_instance = create_app()
        _serving_instance = getattr(_app_instance, "_serving_app", None)
        if _serving_instance is None:
            _serving_instance = AsgiServingApp(app=_app_instance)
    await _serving_instance(scope, receive, send)


__all__ = ["AsgiServingApp", "asgi_app"]
