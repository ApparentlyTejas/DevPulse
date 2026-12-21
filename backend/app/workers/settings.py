"""arq worker definition: index jobs plus the self-healing reconciler cron."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from arq import Retry, cron
from arq.connections import RedisSettings
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import EmbeddingSettings, get_settings
from app.core.logging import get_logger
from app.db.engine import create_engine
from app.db.session import build_sessionmaker
from app.modules.similarity.indexing import IndexOutcome, index_incident, reconcile
from app.modules.similarity.runtime import build_fastembed_runtime, get_runtime, set_runtime
from app.workers.queue import arq_redis_settings
from app.workers.serialization import job_deserializer, job_serializer

logger = get_logger(__name__)

MAX_TRIES = 5
INDEX_JOB_TIMEOUT_SECONDS = 120
# Headroom over the reconciler's own time budget, so it always ends itself first.
RECONCILE_TIMEOUT_MARGIN_SECONDS = 60
NOT_READY_DEFER_SECONDS = 30
ERROR_DEFER_SECONDS = 15


def _factory(ctx: dict[str, Any]) -> async_sessionmaker[AsyncSession]:
    factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    return factory


def _embedding_settings(ctx: dict[str, Any]) -> EmbeddingSettings:
    settings: EmbeddingSettings | None = ctx.get("embedding_settings")
    return settings if settings is not None else get_settings().embeddings


async def index_incident_job(ctx: dict[str, Any], incident_id: str) -> str:
    outcome = await index_incident(_factory(ctx), _embedding_settings(ctx), UUID(incident_id))
    if outcome is IndexOutcome.NOT_READY:
        # Models are still loading; try again shortly.
        raise Retry(defer=NOT_READY_DEFER_SECONDS)
    if outcome is IndexOutcome.ERROR:
        # arq only retries on `Retry`; any other exception fails the job for good.
        tries = int(ctx.get("job_try", 1))
        if tries < MAX_TRIES:
            raise Retry(defer=ERROR_DEFER_SECONDS * tries)
        raise RuntimeError("index_incident failed after retries")
    if outcome is IndexOutcome.MODEL_FAILED:
        # The model never loaded; retrying cannot help. Fail loudly, once.
        logger.error("similarity.index_model_failed", incident_id=incident_id)
    return outcome.value


async def reconcile_job(ctx: dict[str, Any]) -> dict[str, int | bool]:
    result = await reconcile(_factory(ctx), _embedding_settings(ctx))
    return {
        "found": result.found,
        "written": result.written,
        "budget_stopped": result.budget_stopped,
    }


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    engine = create_engine(settings)
    ctx["engine"] = engine
    ctx["session_factory"] = build_sessionmaker(engine)
    ctx["embedding_settings"] = settings.embeddings
    if settings.embeddings.enabled:
        runtime = build_fastembed_runtime(settings.embeddings)
        set_runtime(runtime)
        runtime.start_loading()
        # Only the worker embeds, so a worker without a model is useless. Wait for the
        # load and exit non-zero on failure: a restart policy retries transient causes
        # (a failed download), while a tampered cache keeps failing, loudly.
        if not await runtime.wait_ready(settings.embeddings.ready_wait_seconds):
            logger.error(
                "similarity.model_failed",
                model=settings.embeddings.embed_model,
                state=runtime.state.value,
            )
            runtime.shutdown()
            set_runtime(None)
            await engine.dispose()
            raise RuntimeError("similarity model failed to load or verify; refusing to start")
    logger.info("worker.startup", embeddings_enabled=settings.embeddings.enabled)


async def shutdown(ctx: dict[str, Any]) -> None:
    runtime = get_runtime()
    if runtime is not None:
        runtime.shutdown()
        set_runtime(None)
    engine: AsyncEngine | None = ctx.get("engine")
    if engine is not None:
        await engine.dispose()
    logger.info("worker.shutdown")


def _redis_settings() -> RedisSettings:
    return arq_redis_settings(get_settings(), conn_retries=RedisSettings().conn_retries)


class WorkerSettings:
    functions = [index_incident_job]  # noqa: RUF012
    cron_jobs = [  # noqa: RUF012
        cron(
            reconcile_job,
            minute=set(range(0, 60, 10)),
            unique=True,
            timeout=get_settings().embeddings.reconcile_time_budget_seconds
            + RECONCILE_TIMEOUT_MARGIN_SECONDS,
        )
    ]
    max_tries = MAX_TRIES
    job_timeout = INDEX_JOB_TIMEOUT_SECONDS
    # `arq --check` (compose healthcheck) reads this key; refresh well inside its TTL.
    health_check_interval = 30
    redis_settings = _redis_settings()
    # JSON instead of arq's default pickle, so a forged job cannot run code here.
    job_serializer = staticmethod(job_serializer)
    job_deserializer = staticmethod(job_deserializer)
    on_startup = startup
    on_shutdown = shutdown
