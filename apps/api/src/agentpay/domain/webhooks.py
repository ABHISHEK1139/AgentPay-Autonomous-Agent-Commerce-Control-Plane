"""Webhook replay identity domain value object (§42, §61, ADR-0008)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ReplayIdentity:
    """Immutable identity of an external webhook delivery derived strictly from signed content.

    Prevents replay attacks orchestrated via unsigned header mutation (F-01, F-02, F-20).
    """

    provider: str
    account_id: str
    key: str

    def __post_init__(self) -> None:
        if not isinstance(self.provider, str):
            raise ValueError("provider must be a non-empty string")
        if not self.provider.strip():
            raise ValueError("provider must be a non-empty string")
        if not isinstance(self.key, str):
            raise ValueError("key must be a non-empty string")
        if not self.key.strip():
            raise ValueError("key must be a non-empty string")
        if not isinstance(self.account_id, str):
            raise ValueError("account_id must be a string")

        for field_name, val in (
            ("provider", self.provider),
            ("account_id", self.account_id),
            ("key", self.key),
        ):
            if any(ord(c) < 32 or ord(c) == 127 for c in val):
                raise ValueError(f"{field_name} contains prohibited control characters")

    def storage_key(self) -> str:
        """Compute the deterministic 64-hex SHA-256 storage key for deduplication.

        Format: SHA-256 of canonical JSON array: [2, provider, account_id, key]
        where 2 represents the storage key serialization format version (ADR-0008).
        """
        raw = json.dumps(
            [2, self.provider, self.account_id, self.key],
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()
