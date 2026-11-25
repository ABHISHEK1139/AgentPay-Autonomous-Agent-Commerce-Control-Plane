"""Repository-wide pytest guards that keep the default suite hermetic (Req 28.3, 28.4).

- ``pytest_sessionstart`` aborts the run with exit code 3 when any environment variable holds
  a live-mode payment credential. The message names the variable, never its value.
- The autouse ``_block_non_loopback_network`` fixture makes ``socket.connect`` and
  ``socket.connect_ex`` raise for any non-loopback destination unless the test is marked
  ``live``. Loopback servers (for example ``test_live_server_e2e.py``) keep working.

The decision logic lives in ``apps/api/tests/support/live_guard.py`` so it can be tested
without a pytest session.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from support.live_guard import (
    LIVE_CREDENTIAL_EXIT_CODE,
    NetworkAccessBlockedError,
    find_live_credential_variables,
    is_loopback_destination,
    live_credential_exit_message,
)


def pytest_sessionstart(session: pytest.Session) -> None:
    """Refuse to run any test while a live-mode payment credential is in the environment."""
    live_variables = find_live_credential_variables(os.environ)
    if live_variables:
        pytest.exit(
            live_credential_exit_message(live_variables),
            returncode=LIVE_CREDENTIAL_EXIT_CODE,
        )


def _guard[R](original: Callable[[socket.socket, Any], R], test_id: str) -> Callable[..., R]:
    def guarded(self: socket.socket, address: Any) -> R:
        if not is_loopback_destination(self.family, address):
            raise NetworkAccessBlockedError(
                f"{test_id} tried to connect to non-loopback address {address!r}. "
                "The default test suite is hermetic; mark the test with @pytest.mark.live "
                "if it must reach an external service."
            )
        return original(self, address)

    return guarded


@pytest.fixture(autouse=True)
def _block_non_loopback_network(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Block outbound connections to non-loopback addresses for tests not marked ``live``."""
    if request.node.get_closest_marker("live") is not None:
        yield
        return
    test_id = request.node.nodeid
    monkeypatch.setattr(socket.socket, "connect", _guard(socket.socket.connect, test_id))
    monkeypatch.setattr(socket.socket, "connect_ex", _guard(socket.socket.connect_ex, test_id))
    yield
