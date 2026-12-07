"""Repository-wide pytest guards that keep the default suite hermetic (Req 28.3, 28.4).

- ``pytest_sessionstart`` aborts the run with exit code 3 when any environment variable holds
  a live-mode payment credential. The message names the variable, never its value.
- The autouse ``_block_non_loopback_network`` fixture makes ``socket.connect`` and
  ``socket.connect_ex`` raise for any non-loopback destination unless the test is marked
  ``live``. Loopback servers (for example ``test_live_server_e2e.py``) keep working.
- The autouse ``_close_sqlalchemy_resources`` fixture retains database resources until
  test teardown, then closes connections and disposes their pools and engines. This also
  covers fixtures that return a session factory without explicitly disposing its engine.

The decision logic lives in ``apps/api/tests/support/live_guard.py`` so it can be tested
without a pytest session.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from threading import Lock
from typing import Any

import pytest
from sqlalchemy import Connection, Engine, event
from sqlalchemy.pool import Pool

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


@contextmanager
def _sqlalchemy_test_resources() -> Iterator[None]:
    """Own SQLAlchemy resources until teardown, including pools replaced by dispose().

    Strong references prevent pooled SQLite connections from being garbage-collected
    before explicit cleanup (which raises ResourceWarning on Python 3.13). Register each
    connection after its pool and engine so ExitStack closes it first, even on failure.
    Keep old pools too: disposing an engine leaves checked-out connections in that pool.
    """
    engines: set[Engine] = set()
    pools: set[Pool] = set()
    registration_lock = Lock()
    with ExitStack() as resources:

        def retain_connection(connection: Connection) -> None:
            # Worker-thread checkouts must register their cleanup in the same order.
            with registration_lock:
                engine = connection.engine
                if engine not in engines:
                    engines.add(engine)
                    resources.callback(engine.dispose)
                pool = engine.pool
                if pool not in pools:
                    pools.add(pool)
                    resources.callback(pool.dispose)
                resources.callback(connection.close)

        event.listen(Engine, "engine_connect", retain_connection)
        try:
            yield
        finally:
            event.remove(Engine, "engine_connect", retain_connection)


@pytest.fixture(autouse=True)
def _close_sqlalchemy_resources() -> Iterator[None]:
    """Release databases after dependent function-scoped fixtures finish teardown."""
    with _sqlalchemy_test_resources():
        yield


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
