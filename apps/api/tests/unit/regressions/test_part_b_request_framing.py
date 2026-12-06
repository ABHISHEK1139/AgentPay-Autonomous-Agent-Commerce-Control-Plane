"""Part B HTTP framing and actual ASGI body-size boundary probes; no sockets open."""

from __future__ import annotations

import asyncio
from io import BytesIO
from socket import socket
from typing import Any, cast
from unittest.mock import Mock

import pytest

from agentpay.api.app import AgentPayApiApp, ApiResponse
from agentpay.api.serving import MAX_REQUEST_BODY_BYTES, AsgiServingApp
from agentpay.server import create_request_handler


class _MemoryConnection:
    def __init__(self, request: bytes) -> None:
        self.incoming = BytesIO(request)
        self.outgoing = bytearray()

    def makefile(self, mode: str, _buffering: int = -1) -> BytesIO:
        assert mode == "rb"
        return self.incoming

    def sendall(self, data: bytes) -> None:
        self.outgoing.extend(data)

    def settimeout(self, _value: float) -> None:
        return None

    def setblocking(self, _enabled: bool) -> None:
        return None

    def recv(self, size: int) -> bytes:
        return self.incoming.read(size)


def _http_request(
    headers: list[bytes], body: bytes, content_type: bytes = b"application/json"
) -> tuple[int, Mock]:
    app = Mock(spec=AgentPayApiApp)
    app.handle_request.return_value = ApiResponse(200, {"accepted": True})
    wire_request = (
        b"\r\n".join(
            [
                b"POST /agent/carts HTTP/1.1",
                b"Host: localhost",
                b"Content-Type: " + content_type,
                *headers,
                b"",
                b"",
            ]
        )
        + body
    )
    connection = _MemoryConnection(wire_request)
    # The handler uses only the socket methods implemented by this byte-stream fake.
    create_request_handler(app)(cast(socket, connection), ("127.0.0.1", 1), Mock())
    status = int(bytes(connection.outgoing).split(b"\r\n", 1)[0].split()[1])
    return status, app


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        ([b"Transfer-Encoding: chunked"], b"2\r\n{}\r\n0\r\n\r\n"),
        ([b"Transfer-Encoding: chunked", b"Content-Length: 2"], b"{}"),
        ([b"Content-Length: 2", b"Content-Length: 0"], b"{}"),
        ([b"Content-Length: 2", b"Content-Length: 2"], b"{}"),
        ([b"Content-Length: 2, 2"], b"{}"),
        ([b"Content-Length: 99"], b"{}"),
    ],
    ids=[
        "chunked",
        "transfer-encoding-with-length",
        "conflicting-lengths",
        "duplicate-lengths",
        "comma-lengths",
        "short-body",
    ],
)
def test_http_handler_rejects_ambiguous_or_incomplete_body_before_dispatch(
    headers: list[bytes], body: bytes
) -> None:
    status, app = _http_request(headers, body)
    assert status in (400, 411, 501), "Malformed framing reached application dispatch"
    app.handle_request.assert_not_called()


def test_http_handler_accepts_complete_declared_json_body() -> None:
    status, app = _http_request([b"Content-Length: 2"], b"{}")
    assert status == 200
    app.handle_request.assert_called_once()
    assert app.handle_request.call_args.kwargs["raw_body"] == b"{}"


def test_http_handler_rejects_json_prefix_media_type_before_dispatch() -> None:
    status, app = _http_request([b"Content-Length: 2"], b"{}", content_type=b"application/jsonp")
    assert status == 415
    app.handle_request.assert_not_called()


def test_http_handler_does_not_read_past_a_complete_declared_body() -> None:
    status, app = _http_request([b"Content-Length: 2"], b"{}unread-trailing-bytes")
    assert status == 200
    assert app.handle_request.call_args.kwargs["raw_body"] == b"{}"
    assert app.handle_request.call_args.args[3] == {}


@pytest.mark.parametrize("declared_length", [None, b"0", b"1"])
def test_asgi_caps_cumulative_chunks_despite_missing_or_false_length(
    declared_length: bytes | None,
) -> None:
    app = Mock(spec=AgentPayApiApp)
    app.handle_request.return_value = ApiResponse(200, {"accepted": True})
    wrapper = AsgiServingApp(app=app)
    chunks = [b"x" * (MAX_REQUEST_BODY_BYTES // 2), b"x" * (MAX_REQUEST_BODY_BYTES // 2), b"x"]
    received = iter(chunks)
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        chunk = next(received)
        return {"type": "http.request", "body": chunk, "more_body": chunk != b"x"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    headers = [[b"content-type", b"application/json"]]
    if declared_length is not None:
        headers.append([b"content-length", declared_length])
    asyncio.run(
        wrapper(
            {"type": "http", "method": "POST", "path": "/agent/carts", "headers": headers},
            receive,
            send,
        )
    )
    assert sent[0]["status"] == 413
    app.handle_request.assert_not_called()


def test_asgi_parses_json_split_across_chunks_without_content_length() -> None:
    app = Mock(spec=AgentPayApiApp)
    app.handle_request.return_value = ApiResponse(200, {"accepted": True})
    wrapper = AsgiServingApp(app=app)
    chunks = iter([b"{", b"}"])
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        chunk = next(chunks)
        return {"type": "http.request", "body": chunk, "more_body": chunk == b"{"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(
        wrapper(
            {
                "type": "http",
                "method": "POST",
                "path": "/agent/carts",
                "headers": [[b"content-type", b"application/json"]],
            },
            receive,
            send,
        )
    )
    assert sent[0]["status"] == 200
    app.handle_request.assert_called_once()
    assert app.handle_request.call_args.args[3] == {}
    assert app.handle_request.call_args.kwargs["raw_body"] == b"{}"
