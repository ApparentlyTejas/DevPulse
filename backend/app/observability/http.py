"""Pure ASGI middleware: request IDs and the structured access log.

One place computes the request timing and the matched route template, so later
additions (metrics) read the same values instead of measuring again.
"""

from __future__ import annotations

import re
import time
from uuid import uuid4

import structlog
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import get_logger

REQUEST_ID_HEADER = "X-Request-ID"
UNMATCHED_ROUTE = "unmatched"

_HEADER_KEY = REQUEST_ID_HEADER.lower().encode()
# Inbound IDs are echoed and logged, so accept only a conservative shape.
_VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{8,128}")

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

        request_id = _request_id_from(scope)
        tokens = structlog.contextvars.bind_contextvars(request_id=request_id)
        status = 500
        start = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [(k, v) for k, v in message["headers"] if k.lower() != _HEADER_KEY]
                headers.append((_HEADER_KEY, request_id.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            duration_ms = int((time.perf_counter() - start) * 1000)
            route = getattr(scope.get("route"), "path", None) or UNMATCHED_ROUTE
            client = scope.get("client")
            logger.info(
                "http.request",
                method=scope["method"],
                route=route,
                status=status,
                duration_ms=duration_ms,
                client_ip=client[0] if client else None,
            )
            structlog.contextvars.reset_contextvars(**tokens)
