"""Guards that keep the default test suite hermetic (Req 28.3, 28.4).

Two pure checks live here so they can be tested without starting a pytest session:

- :func:`find_live_credential_variables` names every environment variable whose value is a
  live-mode payment credential. The repository-root ``conftest.py`` aborts the run when any
  are found, naming the variables and never their values.
- :func:`is_loopback_destination` decides whether a ``socket.connect`` target is local. The
  root ``conftest.py`` blocks every other destination unless the test is marked ``live``.

The loopback check never resolves hostnames: a DNS lookup is itself a network call, so any
hostname other than ``localhost`` is treated as non-loopback and blocked.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Mapping

# Value prefixes of live-mode credentials: Razorpay key IDs, and Stripe secret, restricted,
# and publishable keys. Test-mode equivalents (``rzp_test_``, ``sk_test_``...) are allowed.
LIVE_CREDENTIAL_PREFIXES: tuple[str, ...] = ("rzp_live_", "sk_live_", "rk_live_", "pk_live_")

LIVE_CREDENTIAL_EXIT_CODE = 3

_LOOPBACK_HOSTNAMES = frozenset({"localhost"})


class NetworkAccessBlockedError(RuntimeError):
    """Raised when a default-suite test tries to connect to a non-loopback address.

    This deliberately is not an ``OSError``: code under test that retries or degrades on
    connection errors must not swallow it and let the test pass silently.
    """


def find_live_credential_variables(environ: Mapping[str, str]) -> list[str]:
    """Return the sorted names of variables whose value starts with a live-credential prefix."""
    return sorted(
        name for name, value in environ.items() if value.startswith(LIVE_CREDENTIAL_PREFIXES)
    )


def live_credential_exit_message(variable_names: list[str]) -> str:
    """Build the abort message. It names the variables and never includes their values."""
    names = ", ".join(variable_names)
    return (
        f"Live payment credentials found in environment variable(s): {names}. "
        "The test suite only runs with test-mode credentials; unset these variables and "
        "run it again."
    )


def is_loopback_host(host: str) -> bool:
    """Return True when ``host`` is ``localhost`` or a loopback IPv4/IPv6 literal."""
    if host.lower() in _LOOPBACK_HOSTNAMES:
        return True
    # Drop an IPv6 zone index such as "fe80::1%eth0" before parsing.
    literal = host.split("%", 1)[0]
    try:
        address = ipaddress.ip_address(literal)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_loopback
    return address.is_loopback


def is_loopback_destination(family: int, address: object) -> bool:
    """Return True when a ``socket.connect`` target stays on this machine.

    Unix-domain sockets are always local. For IPv4 and IPv6 the address is a tuple whose
    first element is the host. Any other family or shape is treated as non-loopback.
    """
    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is not None and family == af_unix:
        return True
    if family not in (socket.AF_INET, socket.AF_INET6):
        return False
    if not isinstance(address, tuple) or not address:
        return False
    host = address[0]
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="replace")
    if not isinstance(host, str):
        return False
    return is_loopback_host(host)
