"""Opt-in tracing: off by default, hygienic spans, log correlation."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import ObservabilitySettings, Settings
from app.observability.http import RequestContextMiddleware
from app.observability.tracing import add_trace_context, configure_tracing

ENDPOINT = "http://collector.invalid:4318"


def _settings(endpoint: str | None = ENDPOINT) -> Settings:
    return Settings(
        observability=ObservabilitySettings.model_validate(
            {"OTEL_EXPORTER_OTLP_ENDPOINT": endpoint} if endpoint else {}
        )
    )


def _build_app(engine: AsyncEngine | None = None) -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)

    @app.get("/items/{item_id}")
    async def item(item_id: int) -> dict[str, int]:
        if engine is not None:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT :p"), {"p": "topsecretvalue"})
        return {"id": item_id}

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("kaboom")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {}

    @app.get("/metrics")
    async def metrics() -> dict[str, str]:
        return {}

    return app


@pytest.fixture
def exporter() -> InMemorySpanExporter:
    return InMemorySpanExporter()


@pytest.fixture(autouse=True)
def _uninstrument() -> object:
    yield
    SQLAlchemyInstrumentor().uninstrument()
    RedisInstrumentor().uninstrument()
    HTTPXClientInstrumentor().uninstrument()


@pytest_asyncio.fixture
async def traced(exporter: InMemorySpanExporter) -> AsyncIterator[AsyncClient]:
    app = _build_app()
    assert configure_tracing(_settings(), "devpulse-api", app=app, exporter=exporter)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
        ) as client:
            yield client
    finally:
        FastAPIInstrumentor.uninstrument_app(app)


def _values(spans: tuple[ReadableSpan, ...]) -> list[str]:
    return [str(v) for s in spans for v in (s.attributes or {}).values()]


def test_tracing_off_without_endpoint() -> None:
    before = trace.get_tracer_provider()
    assert configure_tracing(_settings(None), "devpulse-api", app=FastAPI()) is False
    assert trace.get_tracer_provider() is before
    assert not isinstance(trace.get_tracer_provider(), TracerProvider)


async def test_request_produces_server_and_sql_spans(
    exporter: InMemorySpanExporter, db_engine: AsyncEngine
) -> None:
    app = _build_app(db_engine)
    assert configure_tracing(
        _settings(), "devpulse-api", app=app, engine=db_engine, exporter=exporter
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            assert (await client.get("/items/7")).status_code == 200
    finally:
        FastAPIInstrumentor.uninstrument_app(app)
    spans = exporter.get_finished_spans()
    server = [s for s in spans if s.kind is trace.SpanKind.SERVER]
    assert len(server) == 1
    assert server[0].name == "GET /items/{item_id}"
    sql = [s for s in spans if s.kind is trace.SpanKind.CLIENT and "SELECT" in str(s.attributes)]
    assert sql
    assert all(s.parent is not None for s in sql)
    assert not any("topsecretvalue" in v for v in _values(spans))


async def test_no_auth_header_in_span_attributes(
    traced: AsyncClient, exporter: InMemorySpanExporter
) -> None:
    await traced.get("/items/1", headers={"Authorization": "Bearer secret", "Cookie": "sid=secret"})
    spans = exporter.get_finished_spans()
    assert spans
    assert not any("secret" in v for v in _values(spans))


async def test_health_and_metrics_excluded(
    traced: AsyncClient, exporter: InMemorySpanExporter
) -> None:
    await traced.get("/healthz")
    await traced.get("/metrics")
    assert exporter.get_finished_spans() == ()


async def test_unhandled_error_marks_server_span(
    traced: AsyncClient, exporter: InMemorySpanExporter
) -> None:
    response = await traced.get("/boom")
    assert response.status_code == 500
    server = [s for s in exporter.get_finished_spans() if s.kind is trace.SpanKind.SERVER]
    assert len(server) == 1
    assert server[0].status.status_code is StatusCode.ERROR
    assert any(e.name == "exception" for e in server[0].events)


def test_log_lines_carry_trace_id(exporter: InMemorySpanExporter) -> None:
    assert add_trace_context(None, "info", {"event": "x"}) == {"event": "x"}
    provider = TracerProvider()
    with provider.get_tracer("t").start_as_current_span("s"):
        out = add_trace_context(None, "info", {"event": "x"})
    assert re.fullmatch(r"[0-9a-f]{32}", out["trace_id"])
    assert re.fullmatch(r"[0-9a-f]{16}", out["span_id"])


async def test_query_string_not_recorded_on_server_span(
    traced: AsyncClient, exporter: InMemorySpanExporter
) -> None:
    await traced.get("/items/1?token=abc123")
    spans = exporter.get_finished_spans()
    assert spans
    assert not [
        (s.name, k) for s in spans for k, v in (s.attributes or {}).items() if "abc123" in str(v)
    ]


async def test_query_string_not_recorded_on_httpx_span(exporter: InMemorySpanExporter) -> None:
    from httpx import MockTransport, Response

    provider = TracerProvider()
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    from app.observability.tracing import _StripQueryExporter

    provider.add_span_processor(SimpleSpanProcessor(_StripQueryExporter(exporter)))
    async with AsyncClient(transport=MockTransport(lambda r: Response(200))) as client:
        HTTPXClientInstrumentor.instrument_client(client, tracer_provider=provider)
        await client.get("http://upstream.invalid/a?token=abc123")
    spans = exporter.get_finished_spans()
    assert spans
    assert not [
        (s.name, k) for s in spans for k, v in (s.attributes or {}).items() if "abc123" in str(v)
    ]


async def test_exclusion_is_anchored_to_exact_paths(
    traced: AsyncClient, exporter: InMemorySpanExporter
) -> None:
    await traced.get("/healthz")
    assert exporter.get_finished_spans() == ()
    await traced.get("/foo/metrics-x")
    assert any(s.kind is trace.SpanKind.SERVER for s in exporter.get_finished_spans())


def test_job_span_retry_is_not_an_error_but_failure_is(exporter: InMemorySpanExporter) -> None:
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    from app.observability.tracing import job_span

    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    class ControlError(Exception):
        pass

    with (
        pytest.raises(ControlError),
        job_span("retry_job", control_flow=(ControlError,), tracer_provider=provider),
    ):
        raise ControlError
    with pytest.raises(RuntimeError), job_span("fail_job", tracer_provider=provider):
        raise RuntimeError("bad")

    by_name = {s.name: s for s in exporter.get_finished_spans()}
    assert by_name["retry_job"].status.status_code is StatusCode.UNSET
    assert not by_name["retry_job"].events
    assert by_name["fail_job"].status.status_code is StatusCode.ERROR
    assert any(e.name == "exception" for e in by_name["fail_job"].events)
