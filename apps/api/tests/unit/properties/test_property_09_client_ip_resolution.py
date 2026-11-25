# Feature: production-readiness-gap-closure, Property 9: Client IP resolution matches the reference model
"""Property 9: Client IP resolution matches the reference model (Req 6.1, 6.2, 6.3, F-04).

Validates: Requirements 6.1, 6.2, 6.3.
"""

from __future__ import annotations

import ipaddress

from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.security.client_ip import ClientIpResolver

_ipv4_addrs = st.builds(
    lambda a, b, c, d: f"{a}.{b}.{c}.{d}",
    st.integers(1, 254),
    st.integers(0, 255),
    st.integers(0, 255),
    st.integers(1, 254),
)

_ipv6_addrs = st.sampled_from(
    [
        "2001:db8::1",
        "2001:db8::2",
        "fd00::1",
        "::1",
        "2606:4700:4700::1111",
    ]
)

_ip_or_invalid = st.one_of(
    _ipv4_addrs,
    _ipv6_addrs,
    st.sampled_from(["", "not-an-ip", "999.999.999.999", "203.0.113.5:8080", "[2001:db8::1]:443"]),
)

_proxy_cidrs = st.lists(
    st.sampled_from(
        [
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "127.0.0.1/32",
            "fd00::/8",
            "2001:db8::/32",
        ]
    ),
    min_size=0,
    max_size=4,
    unique=True,
)


def _strip_port(raw: str) -> str:
    s = raw.strip()
    if s.startswith("[") and "]" in s:
        return s[1 : s.index("]")]
    if ":" in s and s.count(":") == 1:
        return s.split(":")[0]
    return s


def _reference_resolve(
    trusted_cidrs: list[str],
    peer_address: str | None,
    headers: dict[str, str],
) -> str:
    if not peer_address or not peer_address.strip():
        return "unknown"
    try:
        peer_ip = ipaddress.ip_address(_strip_port(peer_address))
    except ValueError:
        return "unknown"

    nets = [ipaddress.ip_network(c, strict=False) for c in trusted_cidrs]
    if not nets or not any(peer_ip in net for net in nets):
        return str(peer_ip)

    xff = None
    for k, v in headers.items():
        if k.lower() == "x-forwarded-for":
            xff = v
            break
    if not xff or not xff.strip():
        return str(peer_ip)

    for cand in reversed([p.strip() for p in xff.split(",") if p.strip()]):
        try:
            cand_ip = ipaddress.ip_address(_strip_port(cand))
        except ValueError:
            continue
        if not any(cand_ip in net for net in nets):
            return str(cand_ip)
    return str(peer_ip)


@settings(max_examples=100)
@given(
    trusted_cidrs=_proxy_cidrs,
    peer=st.one_of(st.none(), _ip_or_invalid),
    xff_entries=st.lists(_ip_or_invalid, min_size=0, max_size=5),
    x_real_ip=st.one_of(st.none(), _ipv4_addrs),
    client_ip=st.one_of(st.none(), _ipv4_addrs),
)
def test_property_09_client_ip_resolution_matches_reference(
    trusted_cidrs: list[str],
    peer: str | None,
    xff_entries: list[str],
    x_real_ip: str | None,
    client_ip: str | None,
) -> None:
    resolver = ClientIpResolver.from_cidrs(trusted_cidrs)
    base_headers: dict[str, str] = {}
    if xff_entries:
        base_headers["X-Forwarded-For"] = ", ".join(xff_entries)

    expected = _reference_resolve(trusted_cidrs, peer, base_headers)
    actual = resolver.resolve(peer_address=peer, headers=base_headers)
    assert actual == expected

    # X-Real-IP and Client-IP must never affect the resolved IP
    spoofed_headers = dict(base_headers)
    if x_real_ip is not None:
        spoofed_headers["X-Real-IP"] = x_real_ip
    if client_ip is not None:
        spoofed_headers["Client-IP"] = client_ip
    assert resolver.resolve(peer_address=peer, headers=spoofed_headers) == expected
