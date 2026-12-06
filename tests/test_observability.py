"""Structured logs, RED metrics and trace context propagation through messages."""

import json
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.trace import SpanKind
from prometheus_client import REGISTRY

from calorie_tracker.shared.events import Event
from calorie_tracker.shared.observability import (
    JsonFormatter,
    current_trace_id,
    inject_context,
    message_span,
    tracer,
)
from calorie_tracker.shared.service import observe_requests

trace.set_tracer_provider(TracerProvider())


def sample(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def make_app() -> FastAPI:
    app = FastAPI()

    @app.get("/items/{item_id}")
    async def item(item_id: int) -> dict[str, int]:
        logging.getLogger("test").info("item %d", item_id)
        return {"id": item_id}

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    observe_requests(app, "catalog", "catalog-1")
    FastAPIInstrumentor.instrument_app(app)
    return app


client = TestClient(make_app(), raise_server_exceptions=False)


def test_json_log_line_carries_trace_and_span_ids() -> None:
    formatter = JsonFormatter("diary", "diary-1")
    with tracer.start_as_current_span("work") as span:
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "hello %s", ("world",), None)
        record.fields = {"status": 200}
        line = json.loads(formatter.format(record))
    ids = span.get_span_context()
    assert line["message"] == "hello world"
    assert line["service"] == "diary"
    assert line["instance"] == "diary-1"
    assert line["level"] == "INFO"
    assert line["status"] == 200
    assert line["trace_id"] == format(ids.trace_id, "032x")
    assert line["span_id"] == format(ids.span_id, "016x")


def test_json_log_line_without_span_has_no_trace_id() -> None:
    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "plain", (), None)
    line = json.loads(JsonFormatter("goals", "g1").format(record))
    assert "trace_id" not in line
    assert line["level"] == "WARNING"


def test_request_metrics_use_route_template_and_status() -> None:
    labels = {"method": "GET", "route": "/items/{item_id}", "status": "200"}
    before = sample("calorietrack_http_requests_total", labels)
    count_before = sample(
        "calorietrack_http_request_duration_seconds_count",
        {"method": "GET", "route": "/items/{item_id}"},
    )
    for i in range(3):
        assert client.get(f"/items/{i}").status_code == 200
    assert sample("calorietrack_http_requests_total", labels) == before + 3
    assert (
        sample(
            "calorietrack_http_request_duration_seconds_count",
            {"method": "GET", "route": "/items/{item_id}"},
        )
        == count_before + 3
    )


def test_server_errors_are_counted_as_5xx() -> None:
    labels = {"method": "GET", "route": "/boom", "status": "500"}
    before = sample("calorietrack_http_requests_total", labels)
    assert client.get("/boom").status_code == 500
    assert sample("calorietrack_http_requests_total", labels) == before + 1


def test_response_has_trace_and_instance_headers() -> None:
    resp = client.get("/items/7")
    assert resp.headers["X-Service"] == "catalog"
    assert resp.headers["X-Instance"] == "catalog-1"
    assert len(resp.headers["X-Trace-Id"]) == 32


def test_incoming_traceparent_is_continued() -> None:
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    resp = client.get("/items/1", headers={"traceparent": f"00-{trace_id}-00f067aa0ba902b7-01"})
    assert resp.headers["X-Trace-Id"] == trace_id


def test_event_carries_trace_context_to_the_consumer_span() -> None:
    with tracer.start_as_current_span("POST /diary/entries") as producer:
        event = Event(
            event_type="FoodEntryAdded",
            routing_key="diary.food_entry.added",
            producer="diary@1",
            payload={},
            trace_context=inject_context(),
        )
    received = Event.model_validate_json(event.model_dump_json())
    with message_span(
        "consume FoodEntryAdded", received.trace_context, SpanKind.CONSUMER, {}
    ) as consumer:
        assert current_trace_id() == format(producer.get_span_context().trace_id, "032x")
    assert isinstance(consumer, ReadableSpan)
    assert consumer.get_span_context().trace_id == producer.get_span_context().trace_id
    assert consumer.parent is not None
    assert consumer.parent.span_id == producer.get_span_context().span_id


def test_event_without_context_starts_a_new_trace() -> None:
    with message_span("consume X", {}, SpanKind.CONSUMER, {}) as span:
        assert isinstance(span, ReadableSpan)
        assert span.get_span_context().is_valid
        assert span.parent is None
