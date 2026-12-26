"""FastAPI app factory + ASGI entrypoint.

Uvicorn runs `app.main:app`. The factory makes the app importable for tests
without triggering side effects at import time.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from arq import create_pool
from arq.connections import ArqRedis
from fastapi import FastAPI, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import make_asgi_app

from app import __version__
from app.api import api_router
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging, get_logger
from app.db.engine import create_engine
from app.db.health import check_database, check_redis
from app.db.redis import create_redis
from app.db.session import build_sessionmaker
from app.observability.errors import configure_error_reporting
from app.observability.http import REQUEST_ID_HEADER, RequestContextMiddleware
from app.observability.tracing import API_SERVICE_NAME, configure_tracing
from app.workers.queue import arq_redis_settings
from app.workers.serialization import job_deserializer, job_serializer

logger = get_logger(__name__)


async def _create_arq_pool(settings: Settings) -> ArqRedis | None:
    """The API never loads the model; it only enqueues index jobs for the worker."""
    if not settings.embeddings.enabled:
        return None
    try:
        return await create_pool(
            arq_redis_settings(settings, conn_retries=0),
            job_serializer=job_serializer,
            job_deserializer=job_deserializer,
        )
    except Exception as exc:
        # Indexing is best effort: the reconciler heals anything missed.
        logger.warning("arq.pool_unavailable", error=type(exc).__name__)
        return None


def _build_lifespan(
    settings: Settings,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """Build the lifespan context manager bound to the `Settings` given to `create_app`."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Application lifespan: startup before yield, shutdown after.

        Startup:
          - build the async SQLAlchemy engine + sessionmaker
          - build the async Redis client
          - stash both on `app.state` for dependencies to find
        Shutdown:
          - dispose the engine (closes pooled connections cleanly)
          - close the Redis client
        """
        logger.info(
            "app.startup",
            app_env=settings.app_env,
            version=__version__,
            debug=settings.app_debug,
        )

        engine = create_engine(settings)
        configure_tracing(settings, API_SERVICE_NAME, engine=engine)
        sessionmaker = build_sessionmaker(engine)
        app.state.db_engine = engine
        app.state.db_sessionmaker = sessionmaker

        redis_client = create_redis(settings)
        app.state.redis = redis_client

        arq_pool = await _create_arq_pool(settings)
        app.state.arq_pool = arq_pool

        try:
            yield
        finally:
            logger.info("app.shutdown")
            if arq_pool is not None:
                await arq_pool.aclose()
            await redis_client.aclose()
            await engine.dispose()

    return lifespan


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build a FastAPI application.

    Passing settings explicitly is useful in tests; in production we let it
    pull from the cached `get_settings()`.
    """
    settings = settings or get_settings()

    configure_logging(
        log_level=settings.app_log_level,
        json_logs=settings.app_env != "local",
    )

    app = FastAPI(
        title="DevPulse API",
        version=__version__,
        description="AI-powered engineering operations platform.",
        debug=settings.app_debug,
        lifespan=_build_lifespan(settings),
        docs_url="/docs",
        redoc_url=None,
        openapi_url=f"{settings.api.v1_prefix}/openapi.json",
    )

    _configure_cors(app, settings)
    # Added after CORS so it is the outermost layer and sees every response.
    app.add_middleware(RequestContextMiddleware)
    _register_health_endpoints(app, settings)
    if settings.observability.metrics_enabled:
        # A route rather than `mount`: a mount at "/metrics" only matches "/metrics/..."
        # and answers the bare path with a 307, which Prometheus would not follow.
        app.add_route("/metrics", make_asgi_app())
    app.include_router(api_router, prefix=settings.api.v1_prefix)

    configure_error_reporting(settings)
    # Last, so the server span wraps every other middleware. The engine is built in the
    # lifespan, so SQLAlchemy is instrumented there.
    configure_tracing(settings, API_SERVICE_NAME, app=app)

    return app


def _configure_cors(app: FastAPI, settings: Settings) -> None:
    """Strict CORS. Never use '*' with credentials."""
    if not settings.api.cors_origins:
        return
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.api.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        expose_headers=[REQUEST_ID_HEADER],
        max_age=600,
    )


def _register_health_endpoints(app: FastAPI, settings: Settings) -> None:
    """Liveness + readiness probes.

    /healthz: process is alive — never depends on external services.
    /readyz:  process is ready to serve traffic. Real DB + Redis probes.
              Returns 503 if any dependency is unreachable so load balancers
              will route traffic away from this instance.
    """

    @app.get("/healthz", tags=["health"], include_in_schema=False)
    async def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok", "version": __version__})

    @app.get("/readyz", tags=["health"], include_in_schema=False)
    async def readyz() -> JSONResponse:
        db_result = await check_database(app.state.db_engine)
        redis_result = await check_redis(app.state.redis)

        overall_ok = db_result["status"] == "ok" and redis_result["status"] == "ok"
        # Informational only: similarity never changes the status code.
        similarity_status = "enabled" if settings.embeddings.enabled else "disabled"
        return JSONResponse(
            status_code=status.HTTP_200_OK if overall_ok else status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "ready" if overall_ok else "not_ready",
                "checks": {
                    "db": db_result,
                    "redis": redis_result,
                    "similarity": {"status": similarity_status},
                },
                "version": __version__,
            },
        )


# Module-level `app` for `uvicorn app.main:app`.
app: FastAPI = create_app()
