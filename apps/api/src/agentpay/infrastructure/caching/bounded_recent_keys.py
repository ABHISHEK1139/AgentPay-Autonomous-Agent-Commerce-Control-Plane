"""Thread-safe bounded in-memory cache with FIFO eviction (Req 9.1, 9.2, F-08)."""

from __future__ import annotations

import threading
from collections import OrderedDict


class BoundedRecentKeys:
    """Thread-safe bounded set backed by OrderedDict with FIFO insertion-order eviction.

    Re-adding an existing key does not refresh its position in the eviction order.
    """

    def __init__(self, max_entries: int = 100_000, *, max_size: int | None = None) -> None:
        effective_limit = max_size if max_size is not None else max_entries
        if effective_limit <= 0:
            raise ValueError("max_entries must be positive")
        self._max_entries = effective_limit
        self._cache: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    @property
    def max_size(self) -> int:
        return self._max_entries

    def add(self, key: str) -> None:
        """Add a key to the cache. Evicts the least recently inserted key if full."""
        with self._lock:
            if key in self._cache:
                return  # Do NOT refresh position (Req 9.2, ADR-0008)
            if len(self._cache) >= self._max_entries:
                self._cache.popitem(last=False)  # FIFO eviction
            self._cache[key] = None

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        with self._lock:
            return key in self._cache

    def __len__(self) -> int:
        with self._lock:
            return len(self._cache)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
