"""Pure ASGI middleware: request IDs and the structured access log.

One place computes the request timing and the matched route template, so later
additions (metrics) read the same values instead of measuring again.
"""

from __future__ import annotations

import re
import time
from uuid import uuid4

import sentry_sdk
import structlog
from opentelemetry import trace
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import get_logger
from app.observability import metrics

REQUEST_ID_HEADER = "X-Request-ID"
UNMATCHED_ROUTE = "unmatched"
METRICS_PATH = "/metrics"

_HEADER_KEY = REQUEST_ID_HEADER.lower().encode()
# Inbound IDs are echoed and logged, so accept only a conservative shape. Matches
# the nginx rule in front of the API, so both layers agree.
_VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9-]{8,64}")

# Method is client-controlled, so anything outside the standard set shares one label value.
_KNOWN_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
OTHER_METHOD = "OTHER"

_ERROR_BODY = b'{"detail":"Internal Server Error"}'

logger = get_logger(__name__)


def _request_id_from(scope: Scope) -> str:
    for key, value in scope["headers"]:
        if key == _HEADER_KEY:
            candidate: str = value.decode("latin-1")
            if _VALID_REQUEST_ID.fullmatch(candidate):
                return candidate
            break
    return uuid4().hex


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Scrapes are not traffic worth counting, and would add a series per scrape.
        method = scope["method"] if scope["method"] in _KNOWN_METHODS else OTHER_METHOD
        record_metrics = scope["path"] != METRICS_PATH
        if record_metrics:
            metrics.HTTP_IN_PROGRESS.inc()
        request_id = _request_id_from(scope)
        tokens = structlog.contextvars.bind_contextvars(request_id=request_id)
        status = 500
        response_started = False
        start = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                headers = [(k, v) for k, v in message["headers"] if k.lower() != _HEADER_KEY]
                headers.append((_HEADER_KEY, request_id.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            try:
                await self.app(scope, receive, send_wrapper)
            except Exception as exc:
                if response_started:
                    raise
                # ServerErrorMiddleware sits outside this one, so its 500 would carry no
                # request ID. Answer here instead, and do not re-raise: that would make it
                # try to send a second response.
                logger.exception("http.unhandled_error", method=method)
                # Nothing outside this layer sees the exception, so tell the span and Sentry
                # here. Both calls are no-ops when tracing or error reporting is off.
                span = trace.get_current_span()
                span.record_exception(exc)
                span.set_status(trace.StatusCode.ERROR)
                sentry_sdk.capture_exception(exc)
                status = 500
                await send_wrapper(
                    {
                        "type": "http.response.start",
                        "status": 500,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(_ERROR_BODY)).encode()),
                        ],
                    }
                )
                await send_wrapper({"type": "http.response.body", "body": _ERROR_BODY})
        finally:
            elapsed = time.perf_counter() - start
            duration_ms = int(elapsed * 1000)
            route = getattr(scope.get("route"), "path", None) or UNMATCHED_ROUTE
            if record_metrics:
                metrics.HTTP_IN_PROGRESS.dec()
                metrics.HTTP_REQUESTS.labels(method, route, str(status)).inc()
                metrics.HTTP_DURATION.labels(method, route).observe(elapsed)
            client = scope.get("client")
            logger.info(
                "http.request",
                method=method,
                route=route,
                status=status,
                duration_ms=duration_ms,
                client_ip=client[0] if client else None,
            )
            structlog.contextvars.reset_contextvars(**tokens)
