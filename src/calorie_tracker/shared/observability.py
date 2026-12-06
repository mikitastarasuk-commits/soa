"""Observability: Prometheus metrics, structured JSON logs and OpenTelemetry tracing.

* Metrics are served on a separate port (``METRICS_PORT``, 9100) that is not routed
  by the gateway; Prometheus finds every instance through Consul.
* Every log line is one JSON object with ``service``, ``instance``, ``trace_id`` and
  ``span_id``, so Loki can find all lines of one request and Grafana can jump from a
  line to its trace in Jaeger.
* Traces are exported over OTLP/HTTP (``OTEL_EXPORTER_OTLP_ENDPOINT``). The W3C
  ``traceparent`` crosses HTTP calls (httpx instrumentation) and RabbitMQ messages
  (``Event.trace_context``), so one trace covers gateway -> diary -> catalog ->
  outbox -> analytics -> diary.
"""

import json
import logging
import os
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, SpanKind
from prometheus_client import Counter, Gauge, Histogram, start_http_server

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 0.75, 1, 2, 3, 5, 10)
LAG_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300)

HTTP_REQUESTS = Counter(
    "calorietrack_http_requests_total",
    "HTTP requests handled by the service",
    ["method", "route", "status"],
)
HTTP_LATENCY = Histogram(
    "calorietrack_http_request_duration_seconds",
    "HTTP request latency",
    ["method", "route"],
    buckets=LATENCY_BUCKETS,
)
HTTP_IN_FLIGHT = Gauge("calorietrack_http_requests_in_flight", "Requests being processed")
EVENTS_PUBLISHED = Counter(
    "calorietrack_events_published_total",
    "Domain events published from the outbox",
    ["event_type"],
)
EVENTS_CONSUMED = Counter(
    "calorietrack_events_consumed_total",
    "Messages consumed from RabbitMQ",
    ["queue", "event_type", "outcome"],
)
EVENT_LAG = Histogram(
    "calorietrack_event_lag_seconds",
    "Replication lag: time from an event's occurrence to its consumption",
    ["queue", "event_type"],
    buckets=LAG_BUCKETS,
)
OUTBOX_PENDING = Gauge("calorietrack_outbox_pending_messages", "Unpublished outbox rows")
OUTBOX_OLDEST_AGE = Gauge(
    "calorietrack_outbox_oldest_pending_age_seconds", "Age of the oldest unpublished outbox row"
)
SAGAS = Counter("calorietrack_sagas_total", "Finished AddFoodEntry sagas", ["outcome"])
SAGA_DURATION = Histogram(
    "calorietrack_saga_duration_seconds",
    "Time from saga start to its completion or abort",
    ["outcome"],
    buckets=LAG_BUCKETS,
)
KCAL_CONFIRMED = Counter("calorietrack_kcal_confirmed_total", "Kilocalories in confirmed entries")
AUTH_DENIED = Counter(
    "calorietrack_auth_denied_total",
    "Requests refused by authentication or authorization",
    ["reason"],
)

tracer = trace.get_tracer("calorietrack")


class JsonFormatter(logging.Formatter):
    """One JSON object per line with the active trace and span ids."""

    def __init__(self, service: str, instance: str) -> None:
        super().__init__()
        self._service = service
        self._instance = instance

    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "service": self._service,
            "instance": self._instance,
            "logger": record.name,
            "message": record.getMessage(),
        }
        span_context = trace.get_current_span().get_span_context()
        if span_context.is_valid:
            data["trace_id"] = format(span_context.trace_id, "032x")
            data["span_id"] = format(span_context.span_id, "016x")
        fields = getattr(record, "fields", None)
        if isinstance(fields, Mapping):
            data.update(fields)
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=str)


def configure_logging(service: str, instance: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(service, instance))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    for name in ("uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    logging.getLogger("uvicorn.access").disabled = True
    for noisy in ("httpx", "aiormq", "aio_pika"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def configure_tracing(service: str, instance: str) -> None:
    """Install the tracer provider; spans are exported only when an endpoint is set."""
    provider = TracerProvider(
        resource=Resource.create({"service.name": service, "service.instance.id": instance})
    )
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    HTTPXClientInstrumentor().instrument()


def start_metrics_server(port: int) -> None:
    start_http_server(port)


def current_trace_id() -> str | None:
    span_context = trace.get_current_span().get_span_context()
    return format(span_context.trace_id, "032x") if span_context.is_valid else None


def inject_context() -> dict[str, str]:
    """W3C trace context of the current span, to be carried inside a message."""
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier


@contextmanager
def message_span(
    name: str, carrier: Mapping[str, str], kind: SpanKind, attributes: Mapping[str, str]
) -> Generator[Span]:
    """A span that continues the trace a message was produced in."""
    with tracer.start_as_current_span(
        name, context=propagate.extract(dict(carrier)), kind=kind, attributes=dict(attributes)
    ) as span:
        yield span
