"""Opt-in OpenTelemetry tracing and the log correlation processor.

Nothing is installed unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set. Span hygiene is
deliberate: the FastAPI instrumentor is left on its defaults (no header capture),
and the SQLAlchemy instrumentor records statements, never parameter values.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from sqlalchemy.ext.asyncio import AsyncEngine

from app import __version__
from app.core.config import Settings

API_SERVICE_NAME = "devpulse-api"
WORKER_SERVICE_NAME = "devpulse-worker"
# Regexes searched against the full request URL, so anchor them to the exact paths.
EXCLUDED_URLS = r"^https?://[^/]+/(healthz|readyz|metrics)(\?.*)?$"
_URL_ATTRIBUTES = ("http.url", "url.full", "http.target")
_QUERY_ATTRIBUTES = ("url.query",)

# The global provider can be set once per process; later calls only add instrumentation.
_global_provider: TracerProvider | None = None


def _clean_attributes(attributes: Mapping[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = dict(attributes)
    for key in _URL_ATTRIBUTES:
        value = cleaned.get(key)
        if isinstance(value, str) and "?" in value:
            cleaned[key] = value.split("?", 1)[0]
    for key in _QUERY_ATTRIBUTES:
        if key in cleaned:
            cleaned[key] = ""
    return cleaned


def _without_query(span: ReadableSpan) -> ReadableSpan:
    attributes = span.attributes or {}
    if not any(k in attributes for k in (*_URL_ATTRIBUTES, *_QUERY_ATTRIBUTES)):
        return span
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=_clean_attributes(attributes),
        events=span.events,
        links=span.links,
        kind=span.kind,
        status=span.status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class _StripQueryExporter(SpanExporter):
    """Removes query strings from URL attributes just before export.

    Query strings can carry tokens. The instrumentors write the URL attributes both when
    a span starts and again later, and finished spans are read-only, so the export
    boundary is the one place that covers every instrumentor.
    """

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._inner.export([_without_query(s) for s in spans])

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


def _build_provider(
    settings: Settings, service_name: str, exporter: SpanExporter | None
) -> TracerProvider:
    obs = settings.observability
    provider = TracerProvider(
        resource=Resource.create({"service.name": service_name, "service.version": __version__}),
        sampler=ParentBased(TraceIdRatioBased(obs.otel_sample_ratio)),
    )
    if exporter is not None:
        # Injected exporters (tests) want spans immediately, not on a batch timer.
        provider.add_span_processor(SimpleSpanProcessor(_StripQueryExporter(exporter)))
    else:
        endpoint = f"{(obs.otel_endpoint or '').rstrip('/')}/v1/traces"
        provider.add_span_processor(
            BatchSpanProcessor(_StripQueryExporter(OTLPSpanExporter(endpoint=endpoint)))
        )
    return provider


def configure_tracing(
    settings: Settings,
    service_name: str,
    *,
    app: FastAPI | None = None,
    engine: AsyncEngine | None = None,
    exporter: SpanExporter | None = None,
) -> bool:
    """Install tracing when an endpoint is configured. Returns whether it was installed.

    With an injected `exporter` the provider stays local (passed to the
    instrumentors) so tests never leak a global provider.
    """
    global _global_provider
    if settings.observability.otel_endpoint is None and exporter is None:
        return False

    if exporter is not None:
        provider = _build_provider(settings, service_name, exporter)
    else:
        if _global_provider is None:
            _global_provider = _build_provider(settings, service_name, None)
            trace.set_tracer_provider(_global_provider)
        provider = _global_provider

    if app is not None:
        FastAPIInstrumentor.instrument_app(
            app, tracer_provider=provider, excluded_urls=EXCLUDED_URLS
        )
    if engine is not None:
        # The async engine wraps a sync one; that is the object SQLAlchemy emits events on.
        SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine, tracer_provider=provider)
    # Process-wide instrumentors: skip when already on (create_app and the lifespan both call).
    for global_instrumentor in (RedisInstrumentor(), HTTPXClientInstrumentor()):
        if not global_instrumentor.is_instrumented_by_opentelemetry:
            global_instrumentor.instrument(tracer_provider=provider)
    return True


@contextmanager
def job_span(
    name: str,
    *,
    control_flow: tuple[type[BaseException], ...] = (),
    tracer_provider: trace.TracerProvider | None = None,
) -> Iterator[trace.Span]:
    """A manual span around a worker job. A no-op when tracing is off.

    Exceptions in `control_flow` (such as arq's Retry) pass through without marking the span
    as an error. Any other exception is recorded, marks the span ERROR and is re-raised.
    """
    tracer = trace.get_tracer("devpulse.worker", tracer_provider=tracer_provider)
    with tracer.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False
    ) as span:
        try:
            yield span
        except control_flow:
            raise
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(trace.StatusCode.ERROR)
            raise


def add_trace_context(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """structlog processor: add trace_id and span_id when a span is active."""
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        event_dict["trace_id"] = format(ctx.trace_id, "032x")
        event_dict["span_id"] = format(ctx.span_id, "016x")
    return event_dict
