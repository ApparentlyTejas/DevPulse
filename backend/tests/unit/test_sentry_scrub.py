"""Sentry stays off without a DSN, scrubs what it sends, and sees swallowed errors."""

from __future__ import annotations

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
    assert event["request"]["headers"]["authorization"] == "[Filtered]"
