"""Opt-in OpenTelemetry tracing and the log correlation processor.

Nothing is installed unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set. Span hygiene is
deliberate: the FastAPI instrumentor is left on its defaults (no header capture),
and the SQLAlchemy instrumentor records statements, never parameter values.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Any

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from sqlalchemy.ext.asyncio import AsyncEngine

from app import __version__
from app.core.config import Settings

API_SERVICE_NAME = "devpulse-api"
WORKER_SERVICE_NAME = "devpulse-worker"
EXCLUDED_URLS = "healthz,readyz,metrics"

# The global provider can be set once per process; later calls only add instrumentation.
_global_provider: TracerProvider | None = None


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
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    else:
        endpoint = f"{(obs.otel_endpoint or '').rstrip('/')}/v1/traces"
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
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


def job_span(name: str) -> AbstractContextManager[trace.Span]:
    """A manual span around a worker job. A no-op when tracing is off."""
    return trace.get_tracer("devpulse.worker").start_as_current_span(name)


def add_trace_context(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """structlog processor: add trace_id and span_id when a span is active."""
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        event_dict["trace_id"] = format(ctx.trace_id, "032x")
        event_dict["span_id"] = format(ctx.span_id, "016x")
    return event_dict
