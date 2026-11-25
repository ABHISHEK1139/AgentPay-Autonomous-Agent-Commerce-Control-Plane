"""Regression reproduction for Finding F-28 (Task 13.1).

Validates: Requirements 2.2, 2.3, 10.1, 18.9.
Issue: With static_dir set, server.py does not treat /.well-known/ as an API prefix
and serves SPA index.html for discovery requests.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

from agentpay.api.factory import create_app
from agentpay.server import create_request_handler


def test_f28_well_known_is_treated_as_api_route(tmp_path: Path) -> None:
    """F-28: Requests to /.well-known/* must route to the API, not serve SPA index.html."""
    spa_index_marker = "<html>SPA DISCOVERY FALLBACK TEST</html>"
    (tmp_path / "index.html").write_text(spa_index_marker)

    app = create_app()
    handler_cls = create_request_handler(app, static_dir=tmp_path)

    rfile = io.BytesIO(b"GET /.well-known/agent-commerce HTTP/1.1\r\nHost: localhost\r\n\r\n")
    wfile = io.BytesIO()

    class MockSocket:
        def makefile(self, mode: str, *args: object, **kwargs: object) -> io.BytesIO:
            if "b" in mode and "r" in mode:
                return rfile
            return wfile

        def settimeout(self, t: float | None) -> None:
            pass

        def sendall(self, data: bytes) -> None:
            wfile.write(data)

    handler_cls(cast(Any, MockSocket()), ("127.0.0.1", 54321), MagicMock())
    output = wfile.getvalue().decode("utf-8", errors="replace")

    # UNMODIFIED: server.py returns 200 with Content-Type: text/html and index.html content
    # FIXED: server.py recognizes /.well-known/ as an API prefix and serves application/json
    assert spa_index_marker not in output, (
        f"GET /.well-known/agent-commerce served SPA index.html instead of API response:\n{output}"
    )
    assert "application/json" in output, (
        f"Expected application/json response for /.well-known/agent-commerce, got:\n{output}"
    )
