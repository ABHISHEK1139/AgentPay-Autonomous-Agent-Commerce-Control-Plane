"""Zero-dependency Prometheus-compatible metrics infrastructure (§47)."""

from __future__ import annotations

import math
import threading
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class _HistogramState:
    """Constant-size aggregate per label set (F-46).

    ``sum`` is kept as a compensated (Neumaier) running total so that ``collect()`` returns
    exactly what ``builtins.sum`` returned over the retained observations before F-46;
    CPython 3.12+ ``sum`` uses the same compensation for floats.
    """

    count: int = 0
    running_sum: float = 0.0
    compensation: float = 0.0
    bucket_counts: dict[float, int] = field(default_factory=dict)

    def add(self, value: float) -> None:
        total = self.running_sum + value
        if abs(self.running_sum) >= abs(value):
            self.compensation += (self.running_sum - total) + value
        else:
            self.compensation += (value - total) + self.running_sum
        self.running_sum = total
        self.count += 1

    @property
    def sum(self) -> float:
        if self.compensation and math.isfinite(self.compensation):
            return self.running_sum + self.compensation
        return self.running_sum


class Counter:
    """Monotonically increasing cumulative metric counter."""

    def __init__(self, name: str, description: str = "") -> None:
        self.name = name
        self.description = description
        self._lock = threading.Lock()
        # tuple of sorted (key, val) -> count
        self._values: dict[tuple[tuple[str, str], ...], float] = defaultdict(float)

    def increment(self, amount: float = 1.0, labels: dict[str, str] | None = None) -> None:
        """Increments the counter by amount."""
        if amount < 0:
            raise ValueError("Counter cannot be decremented")
        label_key = tuple(sorted((labels or {}).items()))
        with self._lock:
            self._values[label_key] += amount

    def get_value(self, labels: dict[str, str] | None = None) -> float:
        """Gets current counter value for given labels."""
        label_key = tuple(sorted((labels or {}).items()))
        with self._lock:
            return self._values.get(label_key, 0.0)

    def collect(self) -> list[dict[str, Any]]:
        """Collects all label sets and values."""
        with self._lock:
            return [
                {"name": self.name, "labels": dict(labels), "value": val}
                for labels, val in self._values.items()
            ]


class Histogram:
    """Tracks the statistical distribution of numeric values (e.g. durations)."""

    DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

    def __init__(
        self, name: str, description: str = "", buckets: tuple[float, ...] = DEFAULT_BUCKETS
    ) -> None:
        self.name = name
        self.description = description
        self.buckets = sorted(set(buckets))
        self._lock = threading.Lock()
        self._records: dict[tuple[tuple[str, str], ...], _HistogramState] = {}

    def record(self, value: float, labels: dict[str, str] | None = None) -> None:
        """Records an observed numeric value using bounded aggregate storage."""
        label_key = tuple(sorted((labels or {}).items()))
        with self._lock:
            state = self._records.setdefault(label_key, _HistogramState())
            if not state.bucket_counts:
                state.bucket_counts = dict.fromkeys(self.buckets, 0)
            state.add(value)
            if not math.isnan(value):
                bucket_index = bisect_left(self.buckets, value)
                if bucket_index < len(self.buckets):
                    bucket = self.buckets[bucket_index]
                    state.bucket_counts[bucket] += 1

    def collect(self) -> list[dict[str, Any]]:
        """Collects histogram statistics without retaining individual observations."""
        with self._lock:
            results = []
            for labels, state in self._records.items():
                bucket_counts: dict[float, int] = {}
                cumulative = 0
                for bucket in self.buckets:
                    cumulative += state.bucket_counts.get(bucket, 0)
                    bucket_counts[bucket] = cumulative
                results.append(
                    {
                        "name": self.name,
                        "labels": dict(labels),
                        "count": state.count,
                        "sum": state.sum,
                        "avg": state.sum / state.count if state.count else 0.0,
                        "buckets": bucket_counts,
                    }
                )
            return results


class Meter:
    """Metrics registry supporting Counter, Histogram, and Prometheus exposition (§47)."""

    def __init__(self, name: str = "agentpay") -> None:
        self.name = name
        self._lock = threading.Lock()
        self._counters: dict[str, Counter] = {}
        self._histograms: dict[str, Histogram] = {}

    def create_counter(self, name: str, description: str = "") -> Counter:
        """Creates or returns an existing counter."""
        with self._lock:
            if name not in self._counters:
                self._counters[name] = Counter(name, description)
            return self._counters[name]

    def create_histogram(
        self,
        name: str,
        description: str = "",
        buckets: tuple[float, ...] = Histogram.DEFAULT_BUCKETS,
    ) -> Histogram:
        """Creates or returns an existing histogram."""
        with self._lock:
            if name not in self._histograms:
                self._histograms[name] = Histogram(name, description, buckets)
            return self._histograms[name]

    def collect(self) -> dict[str, Any]:
        """Collects all metric snapshots into a dictionary."""
        with self._lock:
            counters = [c.collect() for c in self._counters.values()]
            histograms = [h.collect() for h in self._histograms.values()]
            return {"counters": counters, "histograms": histograms}

    def to_prometheus(self) -> str:
        """Formats all registered metrics into standard Prometheus exposition format."""
        lines: list[str] = []
        with self._lock:
            for counter in self._counters.values():
                if counter.description:
                    lines.append(f"# HELP {counter.name} {counter.description}")
                lines.append(f"# TYPE {counter.name} counter")
                for entry in counter.collect():
                    labels_str = ",".join(f'{k}="{v}"' for k, v in entry["labels"].items())
                    label_suffix = f"{{{labels_str}}}" if labels_str else ""
                    lines.append(f"{counter.name}{label_suffix} {entry['value']}")

            for hist in self._histograms.values():
                if hist.description:
                    lines.append(f"# HELP {hist.name} {hist.description}")
                lines.append(f"# TYPE {hist.name} histogram")
                for entry in hist.collect():
                    base_labels = entry["labels"]
                    for b_le, b_cnt in entry["buckets"].items():
                        b_lbls = dict(base_labels)
                        b_lbls["le"] = str(b_le)
                        b_str = ",".join(f'{k}="{v}"' for k, v in sorted(b_lbls.items()))
                        lines.append(f"{hist.name}_bucket{{{b_str}}} {b_cnt}")
                    b_inf = dict(base_labels)
                    b_inf["le"] = "+Inf"
                    inf_str = ",".join(f'{k}="{v}"' for k, v in sorted(b_inf.items()))
                    lines.append(f"{hist.name}_bucket{{{inf_str}}} {entry['count']}")
                    base_str = ",".join(f'{k}="{v}"' for k, v in sorted(base_labels.items()))
                    base_suffix = f"{{{base_str}}}" if base_str else ""
                    lines.append(f"{hist.name}_sum{base_suffix} {entry['sum']}")
                    lines.append(f"{hist.name}_count{base_suffix} {entry['count']}")

        return "\n".join(lines) + "\n"

    def clear(self) -> None:
        """Clears all registered metrics."""
        with self._lock:
            self._counters.clear()
            self._histograms.clear()
