"""Client IP resolution with proxy trust enforcement (Req 6, ADR-0009, F-04)."""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ClientIpResolver:
    """Resolves client IP addresses strictly according to proxy trust rules.

    Rules in order:
    1. Parse peer_address. If missing or invalid, return sentinel 'unknown'.
    2. If peer is outside trusted_proxies, or trusted_proxies is empty, return peer IP.
       Forwarding headers (X-Forwarded-For, X-Real-IP, Client-IP) are completely ignored.
    3. If peer is inside trusted_proxies, split X-Forwarded-For on commas and walk
       from right to left. Return the rightmost IP that is outside trusted_proxies.
       If none qualifies, return peer IP.
    """

    trusted_proxies: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()

    @classmethod
    def from_cidrs(
        cls,
        cidrs: Sequence[str | ipaddress.IPv4Network | ipaddress.IPv6Network] = (),
    ) -> ClientIpResolver:
        parsed: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for item in cidrs:
            if isinstance(item, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
                parsed.append(item)
            elif isinstance(item, str):
                cleaned = item.strip()
                if not cleaned:
                    continue
                parsed.append(ipaddress.ip_network(cleaned, strict=False))
        return cls(trusted_proxies=tuple(parsed))

    def resolve(
        self,
        peer_address_or_headers: str | Mapping[str, str] | None = None,
        headers_or_peer: Mapping[str, str] | str | None = None,
        *,
        peer_address: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> str:
        """Resolve client IP from peer address and headers."""
        actual_peer: str | None = peer_address
        actual_headers: Mapping[str, str] | None = headers

        if isinstance(peer_address_or_headers, Mapping):
            actual_headers = peer_address_or_headers
            if isinstance(headers_or_peer, str):
                actual_peer = headers_or_peer
        elif isinstance(peer_address_or_headers, str) or peer_address_or_headers is None:
            if actual_peer is None and peer_address_or_headers is not None:
                actual_peer = peer_address_or_headers
            if isinstance(headers_or_peer, Mapping):
                actual_headers = headers_or_peer

        if actual_headers is None:
            actual_headers = {}

        # Rule 1: Parse peer_address. If missing or invalid, return "unknown"
        if not actual_peer or not actual_peer.strip():
            return "unknown"

        peer_raw = actual_peer.strip()
        if peer_raw.startswith("[") and "]" in peer_raw:
            peer_host = peer_raw[1 : peer_raw.index("]")]
        elif ":" in peer_raw and peer_raw.count(":") == 1:
            peer_host = peer_raw.split(":")[0]
        else:
            peer_host = peer_raw

        try:
            peer_ip = ipaddress.ip_address(peer_host)
        except ValueError:
            return "unknown"

        # Rule 2: If peer is outside trusted_proxies, or trusted_proxies is empty, return peer IP
        if not self.trusted_proxies or not any(peer_ip in net for net in self.trusted_proxies):
            return str(peer_ip)

        # Rule 3: Peer is in trusted_proxies. Split X-Forwarded-For on commas and walk from right
        xff: str | None = None
        for k, v in actual_headers.items():
            if k.lower() == "x-forwarded-for":
                xff = v
                break

        if not xff or not xff.strip():
            return str(peer_ip)

        parts = [p.strip() for p in xff.split(",") if p.strip()]
        for cand in reversed(parts):
            cand_clean = cand
            if cand_clean.startswith("[") and "]" in cand_clean:
                cand_clean = cand_clean[1 : cand_clean.index("]")]
            elif ":" in cand_clean and cand_clean.count(":") == 1:
                cand_clean = cand_clean.split(":")[0]

            try:
                cand_ip = ipaddress.ip_address(cand_clean)
            except ValueError:
                continue

            if not any(cand_ip in net for net in self.trusted_proxies):
                return str(cand_ip)

        return str(peer_ip)


__all__ = ["ClientIpResolver"]
