"""Regression reproduction for Finding F-27 (Task 13.1).

Validates: Requirements 2.2, 2.3, 6.4, 14.5.
Issue: ASGI __call__ executes handle_request synchronously on the event loop,
blocking concurrent requests, and drops scope["client"].
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from agentpay.api.factory import create_app


def test_f27_asgi_does_not_block_event_loop() -> None:
    """F-27: ASGI __call__ must not block the asyncio event loop during request execution."""

    async def _run_test() -> None:
        app = create_app()
        orig_handle = app.handle_request

        def slow_handle(method: str, path: str, *args: Any, **kwargs: Any) -> Any:
            if path == "/api/v1/slow":
                time.sleep(0.4)
                return orig_handle("GET", "/api/v1/health", *args, **kwargs)
            return orig_handle(method, path, *args, **kwargs)

        app.handle_request = slow_handle  # type: ignore[method-assign]

        async def mock_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        fast_finished_at: float = 0.0

        async def mock_send_fast(msg: dict[str, Any]) -> None:
            nonlocal fast_finished_at
            if msg["type"] == "http.response.start":
                fast_finished_at = time.perf_counter()

        async def mock_send_slow(msg: dict[str, Any]) -> None:
            pass

        scope_slow = {"type": "http", "method": "GET", "path": "/api/v1/slow", "headers": []}
        scope_fast = {"type": "http", "method": "GET", "path": "/api/v1/health", "headers": []}

        t0 = time.perf_counter()
        # Gather both slow and fast requests concurrently
        await asyncio.gather(
            app(scope_slow, mock_receive, mock_send_slow),
            app(scope_fast, mock_receive, mock_send_fast),
        )
        fast_elapsed = fast_finished_at - t0

        # UNMODIFIED: synchronous execution on loop thread blocks event loop, so fast request takes ~0.4s
        # FIXED: handle_request offloaded to worker thread, so fast request completes in <0.2s
        assert fast_elapsed < 0.2, (
            f"Fast ASGI request was head-of-line blocked by slow request: took {fast_elapsed:.3f}s (expected <0.2s)"
        )

    asyncio.run(_run_test())
