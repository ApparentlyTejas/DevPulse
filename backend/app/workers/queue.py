"""Job queue seam between the API and the arq worker.

The API only depends on `JobQueue`. In production it is backed by an arq pool
on `app.state.arq_pool`; without one (feature off, Redis unavailable at boot)
enqueueing is a no-op. Tests install an inline queue.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Protocol
from uuid import UUID

import structlog
from arq.connections import ArqRedis, RedisSettings
from fastapi import Depends, Request

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

INDEX_JOB_NAME = "index_incident_job"
# arq's pool only bounds the connect; a stalled Redis would hang enqueue forever.
ENQUEUE_TIMEOUT_SECONDS = 2.0


def arq_redis_settings(settings: Settings, *, conn_retries: int | None = None) -> RedisSettings:
    """One place that turns app settings into arq Redis settings (API pool and worker).

    `conn_retries` falls back to arq's own default when not given.
    """
    redis_settings = RedisSettings(
        host=settings.redis.host,
        port=settings.redis.port,
        database=settings.redis.db,
        password=settings.redis.password_value(),
    )
    if conn_retries is not None:
        redis_settings.conn_retries = conn_retries
    return redis_settings


class JobQueue(Protocol):
    async def enqueue_index(self, incident_id: UUID, version: int | None = None) -> None:
        """Queue an index job. With a version the job id is `index:{id}:{version}`, so
        repeated requests for the same incident version queue one job, not many."""
        ...


class ArqJobQueue:
    def __init__(self, pool: ArqRedis) -> None:
        self._pool = pool

    async def enqueue_index(self, incident_id: UUID, version: int | None = None) -> None:
        job_id = None if version is None else f"index:{incident_id}:{version}"
        # arq returns None (and queues nothing) when a job with this id already exists.
        args: list[str] = [str(incident_id)]
        request_id = structlog.contextvars.get_contextvars().get("request_id")
        if request_id:
            args.append(request_id)
        await self._pool.enqueue_job(INDEX_JOB_NAME, *args, _job_id=job_id)


class NullJobQueue:
    async def enqueue_index(self, incident_id: UUID, version: int | None = None) -> None:
        return None


def get_job_queue(request: Request) -> JobQueue:
    pool = getattr(request.app.state, "arq_pool", None)
    if pool is None:
        return NullJobQueue()
    return ArqJobQueue(pool)


JobQueueDep = Annotated[JobQueue, Depends(get_job_queue)]


async def enqueue_index_safely(
    queue: JobQueue, incident_id: UUID, version: int | None = None
) -> None:
    """Enqueue an index job. Indexing must never fail the request, so errors are logged."""
    try:
        await asyncio.wait_for(
            queue.enqueue_index(incident_id, version), timeout=ENQUEUE_TIMEOUT_SECONDS
        )
    except Exception as exc:
        logger.warning(
            "similarity.enqueue_failed", incident_id=str(incident_id), error=type(exc).__name__
        )
