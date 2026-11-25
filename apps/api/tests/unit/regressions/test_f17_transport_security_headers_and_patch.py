"""Regression reproduction for Finding F-17 (Task 13.1).

Validates: Requirements 2.2, 2.3, 10.2, 10.3, 10.4.
Issue: server.py lacks do_PATCH, allows non-object JSON on object routes, and omits static security headers.
"""

from __future__ import annotations

from agentpay.api.factory import create_app
from agentpay.server import create_request_handler


def test_f17_server_handler_implements_do_patch() -> None:
    """F-17: Server handler must implement do_PATCH to support PATCH requests."""
    app = create_app()
    handler_cls = create_request_handler(app)

    # UNMODIFIED: AgentPayHttpHandler lacks do_PATCH (hasattr returns False)
    # FIXED: AgentPayHttpHandler implements do_PATCH
    assert hasattr(handler_cls, "do_PATCH"), "AgentPayHttpHandler must implement do_PATCH"
