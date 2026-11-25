"""Unit tests for the hermetic-suite guards in ``support.live_guard`` and the root conftest.

Covers Req 28.3 (live payment credentials abort the run) and Req 28.4 (the default suite
cannot reach non-loopback addresses).
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from support.live_guard import (
    LIVE_CREDENTIAL_EXIT_CODE,
    NetworkAccessBlockedError,
    find_live_credential_variables,
    is_loopback_destination,
    is_loopback_host,
    live_credential_exit_message,
)

_REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("prefix", ["rzp_live_", "sk_live_", "rk_live_", "pk_live_"])
def test_live_credential_prefix_is_detected(prefix: str) -> None:
    environ = {"PATH": "/usr/bin", "PAYMENT_KEY": f"{prefix}abc123"}
    assert find_live_credential_variables(environ) == ["PAYMENT_KEY"]


def test_test_mode_credentials_are_allowed() -> None:
    environ = {
        "RAZORPAY_KEY_ID": "rzp_test_abc",
        "STRIPE_SECRET_KEY": "sk_test_abc",
        "OPENROUTER_API_KEY": "sk-or-v1-abc",
        "NOTE": "contains sk_live_ but does not start with it",
    }
    assert find_live_credential_variables(environ) == []


def test_exit_message_names_variables_and_never_values() -> None:
    secret = "sk_live_supersecretvalue"
    names = find_live_credential_variables({"B_KEY": secret, "A_KEY": "rzp_live_x"})
    message = live_credential_exit_message(names)
    assert names == ["A_KEY", "B_KEY"]
    assert "A_KEY" in message
    assert "B_KEY" in message
    assert secret not in message
    assert "rzp_live_x" not in message


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "127.8.9.10", "::1", "localhost", "LOCALHOST", "::ffff:127.0.0.1"]
)
def test_loopback_hosts_are_allowed(host: str) -> None:
    assert is_loopback_host(host)


@pytest.mark.parametrize(
    "host", ["", "0.0.0.0", "10.0.0.1", "192.0.2.1", "::", "2001:db8::1", "api.razorpay.com"]
)
def test_non_loopback_hosts_are_blocked(host: str) -> None:
    assert not is_loopback_host(host)


def test_destination_shapes() -> None:
    assert is_loopback_destination(socket.AF_INET, ("127.0.0.1", 80))
    assert is_loopback_destination(socket.AF_INET6, ("::1", 80, 0, 0))
    assert not is_loopback_destination(socket.AF_INET, ("192.0.2.1", 443))
    assert not is_loopback_destination(socket.AF_INET, ())
    assert not is_loopback_destination(socket.AF_INET, "127.0.0.1")
    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is not None:
        assert is_loopback_destination(af_unix, "/tmp/agentpay.sock")


def test_default_suite_blocks_non_loopback_connect() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(NetworkAccessBlockedError, match="non-loopback"):
            sock.connect(("192.0.2.1", 443))
        with pytest.raises(NetworkAccessBlockedError, match="non-loopback"):
            sock.connect_ex(("192.0.2.1", 443))


def test_default_suite_allows_loopback_connect() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=5):
            accepted, _ = server.accept()
            accepted.close()


def test_live_credential_in_environment_aborts_the_run() -> None:
    secret = "sk_live_guardprobe0000"
    env = dict(os.environ)
    env["AGENTPAY_GUARD_PROBE"] = secret
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--collect-only", "-q"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == LIVE_CREDENTIAL_EXIT_CODE
    assert "AGENTPAY_GUARD_PROBE" in output
    assert secret not in output
