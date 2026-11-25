"""Property 10: Dedup cache is bounded and evicts in insertion order (Req 9.1, 9.2).

BoundedRecentKeys SHALL strictly maintain a size bound <= max_size.
When capacity is exceeded, oldest keys SHALL be evicted in first-in first-out (FIFO)
order, matching the behavior of a bounded queue.

Validates: Requirements 9.1, 9.2, F-08.
"""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from agentpay.infrastructure.caching.bounded_recent_keys import BoundedRecentKeys


@given(
    max_size=st.integers(min_value=1, max_value=100),
    keys=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=12),
        min_size=1,
        max_size=300,
    ),
)
def test_property_10_bounded_recent_keys_fifo_eviction(max_size: int, keys: list[str]) -> None:
    cache = BoundedRecentKeys(max_size=max_size)

    # Reference FIFO model
    ref: list[str] = []
    for k in keys:
        if k not in ref:
            ref.append(k)
            if len(ref) > max_size:
                ref.pop(0)
        cache.add(k)

    # Invariants
    assert len(cache) <= max_size
    assert len(cache) == len(ref)

    # All keys currently in ref must be present in cache
    for k in ref:
        assert k in cache

    # Check a sample of non-present keys
    for k in set(keys) - set(ref):
        assert k not in cache
