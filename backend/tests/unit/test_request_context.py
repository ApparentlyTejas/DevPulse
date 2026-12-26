"""Request IDs, the access log and the observability settings."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager

import pytest
import structlog
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from structlog.contextvars import merge_contextvars
from structlog.testing import LogCapture

from app.core.config import ObservabilitySettings, Settings
from app.observability import http as http_module
from app.observability.http import REQUEST_ID_HEADER, RequestContextMiddleware


def _build_app() -> FastAPI:
    app = FastAPI()

    @app.get("/items/{item_id}")
    async def item(item_id: int) -> dict[str, int]:
        structlog.get_logger().info("route.event")
        return {"id": item_id}

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        structlog.get_logger().info("route.event")
        return {}

    return app


@contextmanager
def _capture() -> Iterator[list[dict]]:  # type: ignore[type-arg]
    """Capture events with contextvars merged in, whatever earlier tests configured.

    Loggers cached on first use keep the processors they first saw, so this
    swaps in fresh, uncached loggers for the middleware and the routes.
    """
    cap = LogCapture()
    saved = dict(structlog.get_config())
    structlog.configure(processors=[merge_contextvars, cap], cache_logger_on_first_use=False)
    original = http_module.logger
    http_module.logger = structlog.get_logger()
    try:
        yield cap.entries
    finally:
        http_module.logger = original
        structlog.configure(**saved)


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    wrapped = RequestContextMiddleware(_build_app())
    async with AsyncClient(transport=ASGITransport(app=wrapped), base_url="http://t") as c:
        yield c


async def test_generates_request_id_when_absent(client: AsyncClient) -> None:
    resp = await client.get("/ping")
    assert re.fullmatch(r"[0-9a-f]{32}", resp.headers[REQUEST_ID_HEADER])


async def test_keeps_valid_inbound_request_id(client: AsyncClient) -> None:
    resp = await client.get("/ping", headers={REQUEST_ID_HEADER: "abcd-1234-efgh"})
    assert resp.headers[REQUEST_ID_HEADER] == "abcd-1234-efgh"


class _RawHeaderApp:
    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})


@pytest.mark.parametrize(
    "bad", ["bad\nid", "x" * 10_000, "", "short"], ids=["newline", "10kb", "empty", "short"]
)
async def test_replaces_invalid_request_id(bad: str) -> None:
    # httpx refuses a raw newline in a header, so drive the middleware at the ASGI level.
    sent: list[dict] = []  # type: ignore[type-arg]

    async def send(message: dict) -> None:  # type: ignore[type-arg]
        sent.append(message)

    async def receive() -> dict:  # type: ignore[type-arg]
        return {"type": "http.request"}

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/ping",
        "headers": [(b"x-request-id", bad.encode())],
        "client": ("1.2.3.4", 1),
    }
    with _capture() as logs:
        await RequestContextMiddleware(_RawHeaderApp())(scope, receive, send)  # type: ignore[arg-type]
    start = next(m for m in sent if m["type"] == "http.response.start")
    value = dict(start["headers"])[b"x-request-id"].decode()
    assert re.fullmatch(r"[0-9a-f]{32}", value)
    if bad:
        assert bad not in repr(logs)


async def test_request_id_bound_in_logs_and_cleared(client: AsyncClient) -> None:
    with _capture() as logs:
        resp = await client.get("/ping")
    event = next(e for e in logs if e["event"] == "route.event")
    assert event["request_id"] == resp.headers[REQUEST_ID_HEADER]
    assert "request_id" not in structlog.contextvars.get_contextvars()


async def test_access_log_uses_route_template(client: AsyncClient) -> None:
    with _capture() as logs:
        await client.get("/items/42?secret=x")
    access = [e for e in logs if e["event"] == "http.request"]
    assert len(access) == 1
    assert access[0]["route"] == "/items/{item_id}"
    assert access[0]["status"] == 200
    assert isinstance(access[0]["duration_ms"], int)
    assert "secret" not in repr(logs)


async def test_unmatched_route_is_logged_as_unmatched(client: AsyncClient) -> None:
    with _capture() as logs:
        resp = await client.get("/wp-login.php")
    access = next(e for e in logs if e["event"] == "http.request")
    assert resp.status_code == 404
    assert access["route"] == "unmatched"
    assert access["status"] == 404


def test_observability_defaults() -> None:
    s = ObservabilitySettings()
    assert s.metrics_enabled is True
    assert s.worker_metrics_port == 9101
    assert s.otel_endpoint is None
    assert s.otel_sample_ratio == 1.0
    assert s.sentry_dsn is None
    assert Settings().observability.metrics_enabled is True


def test_empty_sentry_dsn_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SENTRY_DSN", "")
    assert ObservabilitySettings().sentry_dsn is None


def test_sentry_dsn_and_otel_endpoint_read_from_plain_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SENTRY_DSN", "https://k@o.ingest.sentry.io/1")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://tempo:4318")
    s = ObservabilitySettings()
    assert s.sentry_dsn is not None
    assert s.sentry_dsn.get_secret_value() == "https://k@o.ingest.sentry.io/1"
    assert s.otel_endpoint == "http://tempo:4318"


def test_metrics_enabled_uses_prefixed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBSERVABILITY_METRICS_ENABLED", "false")
    assert ObservabilitySettings().metrics_enabled is False


def test_sample_ratio_is_bounded() -> None:
    with pytest.raises(ValidationError):
        ObservabilitySettings(otel_sample_ratio=1.5)
    with pytest.raises(ValidationError):
        ObservabilitySettings(otel_sample_ratio=-0.1)


@pytest.mark.parametrize(
    ("candidate", "kept"),
    [
        ("a" * 64, True),
        ("a" * 65, False),
        ("a" * 8, True),
        ("a" * 7, False),
        ("abcd.1234.efgh", False),
        ("abcd_1234_efgh", False),
    ],
    ids=["64", "65", "8", "7", "dot", "underscore"],
)
async def test_request_id_boundaries(client: AsyncClient, candidate: str, kept: bool) -> None:
    resp = await client.get("/ping", headers={REQUEST_ID_HEADER: candidate})
    assert (resp.headers[REQUEST_ID_HEADER] == candidate) is kept


async def test_unhandled_error_keeps_request_id_and_logs() -> None:
    # Registered like create_app does, so Starlette's ServerErrorMiddleware is outside it.
    app = _build_app()
    app.add_middleware(RequestContextMiddleware)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        with _capture() as logs:
            resp = await c.get("/boom", headers={REQUEST_ID_HEADER: "abcd-1234-efgh"})
    assert resp.status_code == 500
    assert resp.headers[REQUEST_ID_HEADER] == "abcd-1234-efgh"
    assert "secret internal detail" not in resp.text
    assert resp.json() == {"detail": "Internal Server Error"}
    access = [e for e in logs if e["event"] == "http.request"]
    assert len(access) == 1
    assert access[0]["status"] == 500
    assert access[0]["request_id"] == "abcd-1234-efgh"
    errors = [e for e in logs if e["event"] == "http.unhandled_error"]
    assert len(errors) == 1
    assert errors[0]["request_id"] == "abcd-1234-efgh"
    assert errors[0]["exc_info"]
