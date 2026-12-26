"""Prometheus metrics for the API and the worker.

Every metric lives in the default process-global registry. That is correct only
while each container runs a single process (one uvicorn worker, one arq worker),
which is how compose runs them. With several processes per container each would
keep its own counters and a scrape would see whichever answered, so multiprocess
mode would be needed first. Labels never carry raw paths or any user, org or
incident identifier.
"""

from __future__ import annotations

import threading

from prometheus_client import Counter, Gauge, Histogram, start_http_server
from prometheus_client.registry import REGISTRY

from app.core.logging import get_logger

logger = get_logger(__name__)

# --- API ---------------------------------------------------------------------

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests by route template.", ["method", "route", "status"]
)
HTTP_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration by route template.",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)
HTTP_IN_PROGRESS = Gauge("http_requests_in_progress", "HTTP requests currently being served.")

# --- AI calls (Anthropic only) -----------------------------------------------

AI_REQUESTS = Counter(
    "devpulse_ai_requests_total",
    "Calls to Anthropic by kind and outcome.",
    ["kind", "outcome"],
)
AI_DURATION = Histogram(
    "devpulse_ai_request_duration_seconds",
    "Duration of calls to Anthropic.",
    ["kind"],
    buckets=(0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0, 60.0, 90.0, 120.0),
)

# --- Similarity --------------------------------------------------------------

SIMILAR_REQUESTS = Counter(
    "devpulse_similar_requests_total", "Similar-incident requests by outcome.", ["outcome"]
)
SIMILAR_QUERY_DURATION = Histogram(
    "devpulse_similar_query_duration_seconds",
    "Duration of similar-incident retrieval.",
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

# --- Worker ------------------------------------------------------------------

INDEX_JOBS = Counter("devpulse_index_jobs_total", "Index job outcomes.", ["outcome"])
EMBED_DURATION = Histogram(
    "devpulse_embed_duration_seconds",
    "Duration of one embedding call.",
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)
RECONCILE_RUNS = Counter("devpulse_reconcile_runs_total", "Reconciler runs.", ["budget_stopped"])
RECONCILE_INDEXED = Counter("devpulse_reconcile_indexed_total", "Incidents the reconciler indexed.")


class _LazyGauge:
    """A gauge that only exists once it is first set.

    A plain prometheus Gauge exports 0 the moment it is created, which would make
    a worker with embeddings off look like a model that never loaded. Creating it
    on first `set` keeps the series absent in that case.
    """

    def __init__(self, name: str, documentation: str) -> None:
        self._name = name
        self._documentation = documentation
        self._gauge: Gauge | None = None
        self._lock = threading.Lock()

    def set(self, value: float) -> None:
        with self._lock:
            if self._gauge is None:
                self._gauge = Gauge(self._name, self._documentation)
            self._gauge.set(value)

    def discard(self) -> None:
        """Unregister the gauge again. Used by tests to restore the absent state."""
        with self._lock:
            if self._gauge is not None:
                REGISTRY.unregister(self._gauge)
                self._gauge = None


MODEL_READY = _LazyGauge(
    "devpulse_worker_model_ready", "1 once the worker's similarity models are loaded, else 0."
)

_server_started = False


def start_worker_metrics_server(port: int) -> None:
    """Serve the registry on `port`. Idempotent, and never stops the worker from starting."""
    global _server_started
    if _server_started:
        return
    try:
        start_http_server(port)
    except OSError as exc:
        logger.warning("worker.metrics_server_failed", port=port, error=type(exc).__name__)
        return
    _server_started = True
    logger.info("worker.metrics_server_started", port=port)
