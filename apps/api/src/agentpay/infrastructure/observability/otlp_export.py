"""OpenTelemetry OTLP Exporter with bounded queue and deep redaction (§47, Req 16.1, 16.3, 16.5, ADR-0014).

Optional extra: Active only when opentelemetry is installed and an endpoint is configured.
Drops spans when queue is full or endpoint is unreachable without blocking requests.
Deeply redacts all span attributes and event data before export.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Final

from agentpay.infrastructure.observability.redaction import redact
from agentpay.infrastructure.observability.tracer import Span, SpanSink

logger: Final[logging.Logger] = logging.getLogger(__name__)

try:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # type: ignore[import-not-found]
        OTLPSpanExporter,
    )
    from opentelemetry.sdk.trace import (  # type: ignore[import-not-found]
        Event,
        ReadableSpan,
    )
    from opentelemetry.sdk.trace.export import (  # type: ignore[import-not-found]
        BatchSpanProcessor,
    )
    from opentelemetry.trace import (  # type: ignore[import-not-found]
        SpanContext,
        TraceFlags,
        TraceState,
    )

    HAS_OTEL: bool = True
except ImportError:
    Event = None
    HAS_OTEL = False


class OtlpSpanExporterWrapper(SpanSink):
    """Wraps OpenTelemetry BatchSpanProcessor and OTLPSpanExporter with redaction (§47, Req 16.5)."""

    def __init__(
        self,
        endpoint: str,
        max_queue: int = 2048,
        environment: str = "development",
    ) -> None:
        if not HAS_OTEL:
            raise RuntimeError("OpenTelemetry dependencies not installed")

        self.endpoint = endpoint
        self.max_queue = max_queue
        self.environment = environment

        exporter = OTLPSpanExporter(endpoint=endpoint)
        self._processor = BatchSpanProcessor(
            exporter,
            max_queue_size=max_queue,
            max_export_batch_size=min(512, max_queue),
        )

    def on_span_finished(self, span: Span) -> None:
        """Deeply redacts span attributes and queues to bounded batch processor."""
        if not HAS_OTEL:
            return

        try:
            # 1. Deeply redact attributes and events
            clean_attrs = redact(dict(span.attributes))
            clean_events: list[Any] = []
            for ev in span.events:
                raw_ts = ev.get("timestamp")
                if isinstance(raw_ts, int):
                    ev_ts_ns = raw_ts
                elif isinstance(raw_ts, datetime):
                    ev_ts_ns = int(raw_ts.timestamp() * 1e9)
                elif isinstance(raw_ts, str):
                    ev_ts_ns = int(datetime.fromisoformat(raw_ts).timestamp() * 1e9)
                else:
                    ev_ts_ns = None
                clean_ev_attrs = redact(dict(ev.get("attributes", {})))
                if Event is not None:
                    clean_events.append(
                        Event(
                            name=ev["name"],
                            attributes=clean_ev_attrs,
                            timestamp=ev_ts_ns,
                        )
                    )
                else:
                    clean_events.append(
                        {
                            "name": ev["name"],
                            "timestamp": ev_ts_ns,
                            "attributes": clean_ev_attrs,
                        }
                    )

            # 2. Build OpenTelemetry ReadableSpan
            trace_id_int = int(span.trace_id, 16) if len(span.trace_id) == 32 else 1
            span_id_int = int(span.span_id, 16) if len(span.span_id) == 16 else 1
            parent_id_int = (
                int(span.parent_span_id, 16)
                if span.parent_span_id and len(span.parent_span_id) == 16
                else None
            )

            span_ctx = SpanContext(
                trace_id=trace_id_int,
                span_id=span_id_int,
                is_remote=False,
                trace_flags=TraceFlags(TraceFlags.SAMPLED),
                trace_state=TraceState(),
            )

            parent_ctx = (
                SpanContext(
                    trace_id=trace_id_int,
                    span_id=parent_id_int,
                    is_remote=False,
                    trace_flags=TraceFlags(TraceFlags.SAMPLED),
                )
                if parent_id_int
                else None
            )

            start_ns = int(span.start_time.timestamp() * 1e9)
            end_time = span.end_time or span.start_time
            end_ns = int(end_time.timestamp() * 1e9)

            readable = ReadableSpan(
                name=span.name,
                context=span_ctx,
                parent=parent_ctx,
                attributes=clean_attrs,
                events=clean_events,
                start_time=start_ns,
                end_time=end_ns,
            )
            self._processor.on_end(readable)
        except Exception:
            # Drop telemetry gracefully without blocking request processing (§2.4, Req 16.5)
            logger.debug("Failed to queue span to OTLP processor, dropping span", exc_info=True)

    def shutdown(self, timeout_seconds: float = 5.0) -> None:
        """Flushes and shuts down the batch processor."""
        if not HAS_OTEL:
            return
        try:
            self._processor.shutdown()
        except Exception:
            logger.debug("Error during OTLP exporter shutdown", exc_info=True)


def configure(
    endpoint: str | None,
    max_queue: int = 2048,
    disabled: bool = False,
    environment: str = "development",
) -> SpanSink | None:
    """Configures OTLP exporter sink if enabled, or returns None (ADR-0014)."""
    if disabled or not endpoint or not endpoint.strip():
        return None

    if not HAS_OTEL:
        if environment in ("production", "sandbox"):
            raise RuntimeError(
                "OpenTelemetry extra is not installed, but OTLP export was configured in production/sandbox environment."
            )
        logger.warning(
            "OTEL_EXPORTER_OTLP_ENDPOINT configured but 'opentelemetry' extra not installed; skipping OTLP export"
        )
        return None

    return OtlpSpanExporterWrapper(
        endpoint=endpoint.strip(),
        max_queue=max_queue,
        environment=environment,
    )


__all__ = [
    "HAS_OTEL",
    "OtlpSpanExporterWrapper",
    "configure",
]
