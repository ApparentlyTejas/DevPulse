"""Enqueueing from the API and running index jobs on arq."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from arq import Retry, create_pool
from arq.connections import RedisSettings
from arq.worker import Worker
from arq.worker import func as arq_func
from httpx import AsyncClient
from sqlalchemy import delete, func, select
from structlog.testing import capture_logs

from app.core.config import EmbeddingSettings, get_settings
from app.main import create_app
from app.modules.similarity.indexing import IndexOutcome
from app.modules.similarity.models import IncidentEmbedding
from app.modules.similarity.runtime import SimilarityRuntime, set_runtime
from app.workers import settings as worker_module
from app.workers.queue import (
    ArqJobQueue,
    NullJobQueue,
    enqueue_index_safely,
    get_job_queue,
)
from app.workers.serialization import job_deserializer, job_serializer
from app.workers.settings import WorkerSettings, index_incident_job, reconcile_job
from tests.api_helpers import ORGS, Factory, create_incident, register_org, similar_url

pytestmark = pytest.mark.integration


async def _embedding_count(factory: Factory) -> int:
    async with factory() as s:
        return int(
            (await s.execute(select(func.count()).select_from(IncidentEmbedding))).scalar_one()
        )


async def _hash(factory: Factory, incident_id: UUID) -> str | None:
    async with factory() as s:
        return (
            await s.execute(
                select(IncidentEmbedding.content_hash).where(
                    IncidentEmbedding.incident_id == incident_id
                )
            )
        ).scalar_one_or_none()


async def test_create_incident_indexes_via_queue(
    client: AsyncClient, similarity_runtime: SimilarityRuntime, test_session_factory: Factory
) -> None:
    org_id, hdrs = await register_org(client)
    incident_id = await create_incident(client, org_id, hdrs, "Checkout 502 errors")
    assert await _hash(test_session_factory, incident_id) is not None


async def test_edit_title_reindexes(
    client: AsyncClient, similarity_runtime: SimilarityRuntime, test_session_factory: Factory
) -> None:
    org_id, hdrs = await register_org(client)
    url = f"{ORGS}/{org_id}/incidents"
    incident_id = await create_incident(client, org_id, hdrs, "Checkout 502 errors")
    before = await _hash(test_session_factory, incident_id)
    resp = await client.patch(
        f"{url}/{incident_id}", json={"title": "Login timeouts everywhere"}, headers=hdrs
    )
    assert resp.status_code == 200
    after = await _hash(test_session_factory, incident_id)
    assert before is not None and after is not None and before != after


class _ExplodingQueue:
    async def enqueue_index(self, incident_id: UUID, version: int | None = None) -> None:
        raise ConnectionError("redis is down")


async def test_enqueue_failure_does_not_fail_create(client: AsyncClient) -> None:
    client._transport.app.dependency_overrides[get_job_queue] = lambda: _ExplodingQueue()  # type: ignore[attr-defined]
    org_id, hdrs = await register_org(client)
    await create_incident(client, org_id, hdrs, "Disk full")


class _StalledQueue:
    async def enqueue_index(self, incident_id: UUID, version: int | None = None) -> None:
        await asyncio.sleep(30)


async def test_enqueue_timeout_does_not_block_create(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("app.workers.queue.ENQUEUE_TIMEOUT_SECONDS", 0.1)
    client._transport.app.dependency_overrides[get_job_queue] = lambda: _StalledQueue()  # type: ignore[attr-defined]
    org_id, hdrs = await register_org(client)
    start = time.perf_counter()
    await create_incident(client, org_id, hdrs, "Disk full")
    assert time.perf_counter() - start < 5
    assert any(
        "similarity.enqueue_failed" in r.getMessage() and "TimeoutError" in r.getMessage()
        for r in caplog.records
    )


async def test_enqueue_index_safely_swallows_errors() -> None:
    await enqueue_index_safely(_ExplodingQueue(), uuid4())


async def test_feature_disabled_creates_no_rows(
    client: AsyncClient, test_session_factory: Factory
) -> None:
    org_id, hdrs = await register_org(client)
    before = await _embedding_count(test_session_factory)
    await create_incident(client, org_id, hdrs, "Disk full")
    assert await _embedding_count(test_session_factory) == before


async def test_job_queue_defaults_to_null_without_pool() -> None:
    app = create_app()

    class _Req:
        pass

    req = _Req()
    req.app = app  # type: ignore[attr-defined]
    assert isinstance(get_job_queue(req), NullJobQueue)  # type: ignore[arg-type]
    app.state.arq_pool = object()
    assert isinstance(get_job_queue(req), ArqJobQueue)  # type: ignore[arg-type]


async def test_index_job_retries_when_not_ready(test_session_factory: Factory) -> None:
    loading = SimilarityRuntime(
        lambda: (_ for _ in ()).throw(RuntimeError("never loads"))
    )  # not started: LOADING
    set_runtime(loading)
    try:
        with pytest.raises(Retry) as info:
            await index_incident_job(
                {
                    "session_factory": test_session_factory,
                    "embedding_settings": EmbeddingSettings(),
                },
                str(uuid4()),
            )
    finally:
        set_runtime(None)
    assert info.value.defer_score == 30_000


async def test_index_job_does_not_retry_a_failed_model(
    test_session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The module logger may already be cached by earlier tests; use a fresh one.
    monkeypatch.setattr(worker_module, "logger", structlog.get_logger("test"))

    def boom() -> None:
        raise RuntimeError("bad files")

    failed = SimilarityRuntime(boom)  # type: ignore[arg-type]
    failed.start_loading()
    await failed.wait_ready(10.0)
    set_runtime(failed)
    try:
        # Not a Retry and not an exception: a distinct outcome, logged as an error.
        with capture_logs() as logs:
            result = await index_incident_job(
                {
                    "session_factory": test_session_factory,
                    "embedding_settings": EmbeddingSettings(),
                },
                str(uuid4()),
            )
    finally:
        set_runtime(None)
        failed.shutdown()
    assert result == IndexOutcome.MODEL_FAILED.value
    events = [e for e in logs if e["event"] == "similarity.index_model_failed"]
    assert len(events) == 1
    assert events[0]["log_level"] == "error"


async def test_index_job_raises_on_error_outcome(
    test_session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_a: Any, **_k: Any) -> IndexOutcome:
        return IndexOutcome.ERROR

    monkeypatch.setattr("app.workers.settings.index_incident", boom)
    ctx: dict[str, Any] = {
        "session_factory": test_session_factory,
        "embedding_settings": EmbeddingSettings(),
        "job_try": 1,
    }
    with pytest.raises(Retry):
        await index_incident_job(ctx, str(uuid4()))
    ctx["job_try"] = WorkerSettings.max_tries
    with pytest.raises(RuntimeError, match="index_incident failed"):
        await index_incident_job(ctx, str(uuid4()))


async def test_index_job_returns_outcome_value(
    test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    result = await index_incident_job(
        {"session_factory": test_session_factory, "embedding_settings": EmbeddingSettings()},
        str(uuid4()),
    )
    assert result == IndexOutcome.MISSING_INCIDENT.value


async def test_reconcile_job_reports_counts(
    test_session_factory: Factory, similarity_runtime: SimilarityRuntime, client: AsyncClient
) -> None:
    org_id, hdrs = await register_org(client)
    await create_incident(client, org_id, hdrs, "Cache stampede")
    out = await reconcile_job(
        {"session_factory": test_session_factory, "embedding_settings": EmbeddingSettings()}
    )
    assert set(out) == {"found", "indexed", "budget_stopped"}


class _FakePool:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def enqueue_job(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append((args, kwargs))


async def test_arq_queue_uses_a_deduplicating_job_id_for_versioned_requests() -> None:
    pool = _FakePool()
    iid = uuid4()
    await ArqJobQueue(pool).enqueue_index(iid, 7)  # type: ignore[arg-type]
    await ArqJobQueue(pool).enqueue_index(iid)  # type: ignore[arg-type]
    assert pool.calls[0] == (("index_incident_job", str(iid)), {"_job_id": f"index:{iid}:7"})
    assert pool.calls[1][1] == {"_job_id": None}


async def test_same_incident_version_queues_one_job_in_real_redis(redis_url: str) -> None:
    settings = RedisSettings.from_dsn(redis_url)
    pool = await create_pool(settings)
    try:
        iid = uuid4()
        queue = ArqJobQueue(pool)
        for _ in range(3):
            await queue.enqueue_index(iid, 4)
        await queue.enqueue_index(iid, 5)
        queued = [j for j in await pool.queued_jobs() if j.args == (str(iid),)]
        assert sorted(j.job_id for j in queued) == sorted([f"index:{iid}:4", f"index:{iid}:5"])
    finally:
        await pool.aclose()


def test_worker_settings_use_json_serialization() -> None:
    assert WorkerSettings.job_serializer is job_serializer
    assert WorkerSettings.job_deserializer is job_deserializer


async def test_json_job_round_trips_through_real_redis_and_worker(redis_url: str) -> None:
    ran: list[str] = []

    async def canary(ctx: dict[str, Any], incident_id: str) -> dict[str, int | bool]:
        ran.append(incident_id)
        return {"found": 1, "ok": True}

    settings = RedisSettings.from_dsn(redis_url)
    pool = await create_pool(
        settings, job_serializer=job_serializer, job_deserializer=job_deserializer
    )
    try:
        job = await pool.enqueue_job("canary", "abc-123")
        assert job is not None
        worker = Worker(
            functions=[arq_func(canary, name="canary")],
            redis_settings=settings,
            burst=True,
            handle_signals=False,
            job_serializer=job_serializer,
            job_deserializer=job_deserializer,
        )
        try:
            await worker.async_run()
        finally:
            await worker.close()
        assert ran == ["abc-123"]
        assert await job.result(timeout=5) == {"found": 1, "ok": True}
    finally:
        await pool.aclose()


async def test_pickled_job_is_rejected_and_never_executed(redis_url: str) -> None:
    ran: list[str] = []

    async def canary(ctx: dict[str, Any], incident_id: str) -> None:
        ran.append(incident_id)

    settings = RedisSettings.from_dsn(redis_url)
    # An attacker with Redis access would write a pickled job (arq's default format).
    attacker_pool = await create_pool(settings)
    try:
        await attacker_pool.enqueue_job("canary", "pwned")
        worker = Worker(
            functions=[arq_func(canary, name="canary")],
            redis_settings=settings,
            burst=True,
            handle_signals=False,
            job_serializer=job_serializer,
            job_deserializer=job_deserializer,
        )
        try:
            await worker.async_run()
        finally:
            await worker.close()
        assert ran == []
        assert worker.jobs_failed == 1
    finally:
        await attacker_pool.aclose()


def test_worker_settings_shape() -> None:
    assert WorkerSettings.max_tries == 5
    assert [f.__name__ for f in WorkerSettings.functions] == ["index_incident_job"]
    assert WorkerSettings.job_timeout == 120
    (cron_job,) = WorkerSettings.cron_jobs
    assert cron_job.unique is True
    assert cron_job.minute == set(range(0, 60, 10))
    # arq --check's key lives interval + 1 s; 30 s leaves a wide margin for a slow tick.
    assert WorkerSettings.health_check_interval == 30


def test_reconcile_cron_timeout_exceeds_the_time_budget() -> None:
    budget = get_settings().embeddings.reconcile_time_budget_seconds
    (cron_job,) = WorkerSettings.cron_jobs
    assert cron_job.timeout_s == budget + 60
    assert cron_job.timeout_s > budget


async def test_real_arq_worker_indexes_enqueued_incident(
    redis_url: str,
    client: AsyncClient,
    test_session_factory: Factory,
    similarity_runtime: SimilarityRuntime,
) -> None:
    # Create the incident with a queue that does nothing, so only the worker indexes it.
    client._transport.app.dependency_overrides[get_job_queue] = lambda: NullJobQueue()  # type: ignore[attr-defined]
    org_id, hdrs = await register_org(client)
    incident_id = await create_incident(client, org_id, hdrs, "Queue backlog")
    assert await _hash(test_session_factory, incident_id) is None

    settings = RedisSettings.from_dsn(redis_url)
    pool = await create_pool(
        settings, job_serializer=job_serializer, job_deserializer=job_deserializer
    )
    try:
        await ArqJobQueue(pool).enqueue_index(incident_id)
        worker = Worker(
            functions=[index_incident_job],
            redis_settings=settings,
            burst=True,
            max_tries=5,
            ctx={
                "session_factory": test_session_factory,
                "embedding_settings": EmbeddingSettings(),
            },
            handle_signals=False,
            job_serializer=job_serializer,
            job_deserializer=job_deserializer,
        )
        try:
            await worker.async_run()
        finally:
            await worker.close()
    finally:
        await pool.aclose()
    assert await _hash(test_session_factory, incident_id) is not None


async def test_index_job_runs_with_and_without_a_request_id(
    test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    ctx = {"session_factory": test_session_factory, "embedding_settings": EmbeddingSettings()}
    missing = IndexOutcome.MISSING_INCIDENT.value
    assert await index_incident_job(ctx, str(uuid4())) == missing
    assert await index_incident_job(ctx, str(uuid4()), "req-12345678") == missing
    assert "request_id" not in structlog.contextvars.get_contextvars()


async def test_arq_queue_passes_the_request_id_only_when_one_is_bound() -> None:
    pool = _FakePool()
    iid = uuid4()
    await ArqJobQueue(pool).enqueue_index(iid)  # type: ignore[arg-type]
    with structlog.contextvars.bound_contextvars(request_id="req-12345678"):
        await ArqJobQueue(pool).enqueue_index(iid, 3)  # type: ignore[arg-type]
    assert pool.calls[0][0] == ("index_incident_job", str(iid))
    assert pool.calls[1] == (
        ("index_incident_job", str(iid), "req-12345678"),
        {"_job_id": f"index:{iid}:3"},
    )


async def test_similar_503_enqueue_carries_the_callers_request_id(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await register_org(client)
    src = await create_incident(client, org, h, "Checkout payment gateway timeout")
    async with test_session_factory() as s:
        await s.execute(delete(IncidentEmbedding).where(IncidentEmbedding.incident_id == src))
        await s.commit()
    pool = _FakePool()
    client._transport.app.dependency_overrides[get_job_queue] = lambda: ArqJobQueue(pool)  # type: ignore[attr-defined,arg-type]

    resp = await client.get(similar_url(org, src), headers={**h, "X-Request-ID": "caller-req-0001"})

    assert resp.status_code == 503
    assert resp.headers["X-Request-ID"] == "caller-req-0001"
    assert len(pool.calls) == 1
    assert pool.calls[0][0][2] == "caller-req-0001"
