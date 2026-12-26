"""Sentry stays off without a DSN, scrubs what it sends, and sees swallowed errors."""

from __future__ import annotations

import warnings
from collections.abc import Iterator
from typing import Any

import pytest
import sentry_sdk
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sentry_sdk.transport import Transport

from app.core.config import ObservabilitySettings, Settings
from app.observability.errors import configure_error_reporting, scrub_event
from app.observability.http import RequestContextMiddleware


class _Capture(Transport):
    def __init__(self, options: dict[str, Any]) -> None:
        super().__init__(options)
        self.events: list[Any] = []

    def capture_envelope(self, envelope: Any) -> None:
        for item in envelope.items:
            if item.type == "event":
                self.events.append(item.payload.json)


def test_scrub_event_strips_sensitive_fields() -> None:
    event = {
        "message": "boom",
        "request": {
            "url": "http://t/x",
            "method": "POST",
            "query_string": "token=abc",
            "headers": {"Authorization": "Bearer s", "cookie": "sid=s", "Accept": "*/*"},
            "data": {"password": "hunter2"},
            "cookies": {"sid": "s"},
        },
    }
    out = scrub_event(event, {})
    req = out["request"]
    assert req["headers"]["Authorization"] == "[Filtered]"
    assert req["headers"]["cookie"] == "[Filtered]"
    assert req["headers"]["Accept"] == "*/*"
    assert "data" not in req and "cookies" not in req and "query_string" not in req
    assert req["url"] == "http://t/x"
    assert out["message"] == "boom"
    assert scrub_event({"message": "no request"}, {}) == {"message": "no request"}


def test_error_reporting_off_without_dsn() -> None:
    assert configure_error_reporting(Settings(observability=ObservabilitySettings())) is False


def test_error_reporting_collects_no_pii_and_warns_nothing() -> None:
    settings = Settings(
        observability=ObservabilitySettings.model_validate({"SENTRY_DSN": "http://k@localhost:1/1"})
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert configure_error_reporting(settings)
    try:
        client = sentry_sdk.get_client()
        collected = client.options["data_collection"]
        assert not client.should_send_default_pii()
        assert collected["user_info"] is False
        assert collected["cookies"]["mode"] == "off"
        assert collected["http_headers"]["request"]["mode"] == "off"
        assert collected["http_bodies"] == []
        assert collected["url_query_params"]["mode"] == "off"
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.init()


@pytest.fixture
def sentry_capture() -> Iterator[_Capture]:
    holder: list[_Capture] = []

    def factory(options: dict[str, Any]) -> _Capture:
        t = _Capture(options)
        holder.append(t)
        return t

    settings = Settings(
        observability=ObservabilitySettings.model_validate({"SENTRY_DSN": "http://k@localhost:1/1"})
    )
    assert configure_error_reporting(settings)
    # Swap in the fake transport on the live client, keeping before_send and options.
    client = sentry_sdk.get_client()
    client.transport = factory(client.options)  # type: ignore[arg-type]
    try:
        yield holder[0]
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.init()


async def test_unhandled_route_error_is_captured_once_and_scrubbed(
    sentry_capture: _Capture,
) -> None:
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("kaboom")

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    ) as client:
        response = await client.get("/boom", headers={"Authorization": "Bearer " + "x" * 12})
    assert response.status_code == 500
    sentry_sdk.flush()
    assert len(sentry_capture.events) == 1
    event = sentry_capture.events[0]
    assert event["exception"]["values"][0]["type"] == "RuntimeError"
    # Header collection is off, and scrub_event is the second layer if it ever turns on.
    assert "Bearer" not in str(event["request"].get("headers", {}))


async def test_expected_503_is_not_reported(sentry_capture: _Capture) -> None:
    from fastapi import HTTPException

    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)

    @app.get("/indexing")
    async def indexing() -> None:
        raise HTTPException(status_code=503, detail="still being indexed")

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("kaboom")

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    ) as client:
        assert (await client.get("/indexing")).status_code == 503
        sentry_sdk.flush()
        assert sentry_capture.events == []
        assert (await client.get("/boom")).status_code == 500
    sentry_sdk.flush()
    assert len(sentry_capture.events) == 1


def test_default_denylist_scrubber_runs_in_scrub_event() -> None:
    event = {"extra": {"password": "hunter2", "note": "ok"}}
    out = scrub_event(event, {})
    assert out["extra"]["password"] != "hunter2"  # noqa: S105
    assert out["extra"]["note"] == "ok"


@pytest.fixture
def worker_ctx() -> dict[str, Any]:
    return {"session_factory": None, "embedding_settings": None, "job_try": 5}


async def _run_job(monkeypatch: pytest.MonkeyPatch, outcome: Any, ctx: dict[str, Any]) -> None:
    from app.workers import settings as worker

    async def fake_index(*_a: Any, **_k: Any) -> Any:
        return outcome

    monkeypatch.setattr(worker, "index_incident", fake_index)
    await worker.index_incident_job(ctx, "00000000-0000-0000-0000-000000000001")


async def test_failed_job_is_captured_once(
    monkeypatch: pytest.MonkeyPatch, sentry_capture: _Capture, worker_ctx: dict[str, Any]
) -> None:
    from app.modules.similarity.indexing import IndexOutcome

    with pytest.raises(RuntimeError):
        await _run_job(monkeypatch, IndexOutcome.ERROR, worker_ctx)
    sentry_sdk.flush()
    assert len(sentry_capture.events) == 1


async def test_retry_is_not_captured(
    monkeypatch: pytest.MonkeyPatch, sentry_capture: _Capture, worker_ctx: dict[str, Any]
) -> None:
    from arq import Retry

    from app.modules.similarity.indexing import IndexOutcome

    with pytest.raises(Retry):
        await _run_job(monkeypatch, IndexOutcome.NOT_READY, worker_ctx)
    sentry_sdk.flush()
    assert sentry_capture.events == []


async def test_model_failed_is_captured_once(
    monkeypatch: pytest.MonkeyPatch, sentry_capture: _Capture, worker_ctx: dict[str, Any]
) -> None:
    from app.modules.similarity.indexing import IndexOutcome

    await _run_job(monkeypatch, IndexOutcome.MODEL_FAILED, worker_ctx)
    sentry_sdk.flush()
    assert len(sentry_capture.events) == 1
    assert sentry_capture.events[0]["level"] == "error"
