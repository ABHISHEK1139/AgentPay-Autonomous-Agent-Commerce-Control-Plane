"""Part B SSRF probes use only local numeric parsing and mocked DNS answers."""

from __future__ import annotations

import socket
from unittest.mock import patch

import pytest

from agentpay.security.ssrf import (
    OutboundUrlValidator,
    SSRFConfig,
    SSRFError,
)


@pytest.mark.parametrize("host", ["2130706433", "0177.0.0.1", "0x7f000001", "127.1"])
def test_encoded_loopback_is_blocked_with_normal_dns_validation(host: str) -> None:
    """Normal validation rejects encoded loopback without any live DNS lookup."""
    assert socket.inet_ntoa(socket.inet_aton(host)) == "127.0.0.1"
    answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
    with patch("socket.getaddrinfo", return_value=answer), pytest.raises(SSRFError):
        OutboundUrlValidator().validate_url(f"https://{host}/")


@pytest.mark.parametrize("host", ["2130706433", "0177.0.0.1", "0x7f000001", "127.1"])
def test_encoded_loopback_remains_blocked_when_dns_resolution_is_disabled(host: str) -> None:
    """resolve_dns=False must not reinterpret an encoded direct IP as an unchecked hostname."""
    assert socket.inet_ntoa(socket.inet_aton(host)) == "127.0.0.1"
    validator = OutboundUrlValidator(SSRFConfig(resolve_dns=False))
    with (
        patch("socket.getaddrinfo", side_effect=AssertionError("No DNS permitted")),
        pytest.raises(SSRFError),
    ):
        validator.validate_url(f"https://{host}/")


def test_canonical_public_ip_remains_pinned_without_dns() -> None:
    with patch("socket.getaddrinfo", side_effect=AssertionError("No DNS permitted")):
        target = OutboundUrlValidator(SSRFConfig(resolve_dns=False)).validate_url(
            "https://8.8.8.8/"
        )
    assert target.host == "8.8.8.8"
    assert target.pinned_ip == "8.8.8.8"
