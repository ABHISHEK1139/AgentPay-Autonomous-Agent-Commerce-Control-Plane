"""F-46: bounded histogram storage reports exactly what the unbounded original reported."""

from __future__ import annotations

import math
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.infrastructure.observability.meter import Histogram


def _reference_collect(
    name: str, buckets: list[float], observations: list[tuple[str, float]]
) -> list[dict[str, Any]]:
    """The pre-F-46 algorithm: keep every value, recompute on collect."""
    by_label: dict[tuple[tuple[str, str], ...], list[float]] = {}
    for route, value in observations:
        by_label.setdefault((("route", route),), []).append(value)
    results = []
    for labels, vals in by_label.items():
        total = sum(vals)
        results.append(
            {
                "name": name,
                "labels": dict(labels),
                "count": len(vals),
                "sum": total,
                "avg": total / len(vals) if vals else 0.0,
                "buckets": {b: sum(1 for v in vals if v <= b) for b in buckets},
            }
        )
    return results


@settings(max_examples=200, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from(["a", "b", "c"]),
            st.floats(min_value=-1.0, max_value=50.0, allow_nan=False, allow_infinity=False),
        ),
        max_size=200,
    )
)
def test_bounded_histogram_matches_reference_output(observations: list[tuple[str, float]]) -> None:
    histogram = Histogram("latency_seconds")
    for route, value in observations:
        histogram.record(value, {"route": route})
    expected = _reference_collect("latency_seconds", histogram.buckets, observations)
    key = lambda item: item["labels"]["route"]  # noqa: E731
    assert sorted(histogram.collect(), key=key) == sorted(expected, key=key)


def test_duplicate_bucket_boundaries_match_reference_output() -> None:
    buckets = (1.0, 1.0, 2.0)
    observations = [("only", 1.0), ("only", 2.0), ("only", 3.0)]
    histogram = Histogram("duplicate_boundaries", buckets=buckets)
    for route, value in observations:
        histogram.record(value, {"route": route})

    expected = _reference_collect("duplicate_boundaries", list(buckets), observations)
    assert histogram.collect() == expected


@pytest.mark.parametrize(
    "values",
    [
        (float("nan"), float("inf"), float("-inf")),
        (float("inf"),),
        (float("-inf"),),
        (1.0, float("inf")),
        (float("inf"), 1.0),
        (1.0, float("-inf")),
        (float("-inf"), 1.0),
        (float("inf"), float("-inf")),
        (float("nan"),),
    ],
)
def test_nonfinite_observations_match_reference_output(values: tuple[float, ...]) -> None:
    observations = [("nonfinite", value) for value in values]
    histogram = Histogram("nonfinite", buckets=(float("-inf"), 0.0, 1.0, float("inf")))
    for route, value in observations:
        histogram.record(value, {"route": route})

    [expected] = _reference_collect("nonfinite", list(histogram.buckets), observations)
    [collected] = histogram.collect()
    for field in ("sum", "avg"):
        if math.isnan(expected[field]):
            assert math.isnan(collected[field])
        else:
            assert collected[field] == expected[field]
    assert {key: value for key, value in collected.items() if key not in ("sum", "avg")} == {
        key: value for key, value in expected.items() if key not in ("sum", "avg")
    }


def test_compensated_sum_matches_reference_for_cancellation_sequence() -> None:
    observations = [
        ("cancellation", value) for value in (1e16, 1.0, -1e16, 3.0, 1e-9, -1e-9, 0.25, -0.25)
    ]
    histogram = Histogram("cancellation")
    for route, value in observations:
        histogram.record(value, {"route": route})

    expected = _reference_collect("cancellation", list(histogram.buckets), observations)
    assert histogram.collect() == expected


def test_bucket_boundary_values_are_inclusive() -> None:
    histogram = Histogram("boundaries", buckets=(1.0, 2.0))
    for value in (1.0, 2.0, 2.0000001):
        histogram.record(value)
    [collected] = histogram.collect()
    assert collected["buckets"] == {1.0: 1, 2.0: 2}
    assert collected["count"] == 3
