"""Opt-in Sentry error reporting with scrubbing of anything request-shaped."""

from __future__ import annotations

from typing import Any

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration

from app import __version__
from app.core.config import Settings

_SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "set-cookie", "proxy-authorization"})
_REDACTED = "[Filtered]"


def scrub_event(event: Any, hint: Any = None) -> Any:
    """before_send: drop credentials, bodies, cookies and query strings from the request."""
    request = event.get("request")
    if isinstance(request, dict):
        headers = request.get("headers")
        if isinstance(headers, dict):
            request["headers"] = {
                k: (_REDACTED if k.lower() in _SENSITIVE_HEADERS else v) for k, v in headers.items()
            }
        for key in ("data", "cookies", "query_string"):
            request.pop(key, None)
    return event


def configure_error_reporting(settings: Settings) -> bool:
    """Initialise Sentry when a DSN is set. Returns whether it was."""
    dsn = settings.observability.sentry_dsn
    if dsn is None:
        return False
    sentry_sdk.init(
        dsn=dsn.get_secret_value(),
        # Collect nothing optional. `send_default_pii` is deprecated in favor of this.
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {"request": {"mode": "off"}},
            "http_bodies": [],
            "url_query_params": {"mode": "off"},
            "database_query_data": False,
            "queues": False,
            "stack_frame_variables": False,
        },
        before_send=scrub_event,
        environment=settings.app_env,
        release=__version__,
        # Unhandled errors are captured explicitly by the request middleware, and the
        # access log line is an ERROR record too, so logs must not create a second event.
        integrations=[LoggingIntegration(event_level=None)],
    )
    return True
