"""Indexing, stale detection, and reconciliation of incident embeddings."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest
import structlog
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from app.core.config import EmbeddingSettings
from app.modules.incidents.models import Incident, IncidentSeverity
from app.modules.similarity import indexing
from app.modules.similarity.indexing import (
    IndexOutcome,
    ReconcileResult,
    find_stale_incident_ids,
    index_incident,
    reconcile,
)
from app.modules.similarity.models import IncidentEmbedding
from app.modules.similarity.runtime import SimilarityRuntime
from app.modules.similarity.text import content_hash, embedding_text

pytestmark = pytest.mark.integration

Factory = async_sessionmaker[AsyncSession]
AUTH = "/api/v1/auth"
ORGS = "/api/v1/organizations"


async def _org_id(client: AsyncClient) -> UUID:
    email = f"{uuid4().hex[:10]}@example.com"
    reg = await client.post(AUTH + "/register", json={"email": email, "password": "password99"})
    hdrs = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    org = await client.post(
        ORGS, json={"name": "Org", "slug": f"org-{uuid4().hex[:10]}"}, headers=hdrs
    )
    return UUID(org.json()["id"])


async def _make_incident(
    factory: Factory,
    org_id: UUID,
    title: str = "Checkout 502 errors",
    description: str | None = None,
) -> UUID:
    async with factory() as s:
        inc = Incident(
            org_id=org_id, title=title, description=description, severity=IncidentSeverity.SEV2
        )
        s.add(inc)
        await s.commit()
        return inc.id


async def _get_row(factory: Factory, incident_id: UUID) -> IncidentEmbedding | None:
    async with factory() as s:
        return await s.get(IncidentEmbedding, incident_id)


async def _count_rows(factory: Factory, incident_id: UUID) -> int:
    async with factory() as s:
        res = await s.execute(
            select(func.count())
            .select_from(IncidentEmbedding)
            .where(IncidentEmbedding.incident_id == incident_id)
        )
        return int(res.scalar_one())


async def test_index_writes_row_with_incident_org(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    settings = EmbeddingSettings()
    org = await _org_id(client)
    iid = await _make_incident(test_session_factory, org, description="gateway timeouts")
    outcome = await index_incident(test_session_factory, settings, iid)
    assert outcome is IndexOutcome.WRITTEN
    row = await _get_row(test_session_factory, iid)
    assert row is not None
    assert row.org_id == org
    assert row.model == settings.embed_model
    text = embedding_text("Checkout 502 errors", "gateway timeouts")
    assert row.content_hash == content_hash(settings.embed_model, text)
    assert len(row.embedding) == 1024


async def _version(factory: Factory, incident_id: UUID) -> int:
    async with factory() as s:
        return (
            await s.execute(select(Incident.version).where(Incident.id == incident_id))
        ).scalar_one()


async def test_incident_version_increments_on_edit_and_status_change(
    client: AsyncClient, test_session_factory: Factory
) -> None:
    email = f"{uuid4().hex[:10]}@example.com"
    reg = await client.post(AUTH + "/register", json={"email": email, "password": "password99"})
    hdrs = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    org = await client.post(
        ORGS, json={"name": "Org", "slug": f"org-{uuid4().hex[:10]}"}, headers=hdrs
    )
    url = f"{ORGS}/{org.json()['id']}/incidents"
    created = await client.post(url, json={"title": "v", "severity": "sev2"}, headers=hdrs)
    iid = UUID(created.json()["id"])
    assert await _version(test_session_factory, iid) == 1
    patched = await client.patch(f"{url}/{iid}", json={"title": "v2"}, headers=hdrs)
    assert patched.status_code == 200
    assert await _version(test_session_factory, iid) == 2
    changed = await client.patch(
        f"{url}/{iid}/status", json={"incident_status": "resolved"}, headers=hdrs
    )
    assert changed.status_code == 200
    assert await _version(test_session_factory, iid) == 3


async def test_unchanged_text_advances_source_version_and_clears_staleness(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    settings = EmbeddingSettings()
    iid = await _make_incident(test_session_factory, await _org_id(client))
    assert await index_incident(test_session_factory, settings, iid) is IndexOutcome.WRITTEN
    async with test_session_factory() as s:
        await s.execute(
            update(Incident).where(Incident.id == iid).values(severity=IncidentSeverity.SEV1)
        )
        await s.commit()
    async with test_session_factory() as s:
        assert iid in await find_stale_incident_ids(s, settings, 1000)
    assert await index_incident(test_session_factory, settings, iid) is IndexOutcome.UNCHANGED
    row = await _get_row(test_session_factory, iid)
    assert row is not None
    assert row.source_version == await _version(test_session_factory, iid) == 2
    async with test_session_factory() as s:
        assert iid not in await find_stale_incident_ids(s, settings, 1000)


async def test_aba_unchanged_cannot_mark_mismatched_row_current(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    settings = EmbeddingSettings()
    org = await _org_id(client)
    iid = await _make_incident(test_session_factory, org, "text A")
    await index_incident(test_session_factory, settings, iid)  # row: A at v1
    async with test_session_factory() as s:
        await s.execute(update(Incident).where(Incident.id == iid).values(title="text B"))
        await s.commit()  # v2
    # A stale-looking writer leaves B's hash in the row at version 2.
    await indexing._write_embedding(
        test_session_factory,
        settings,
        similarity_runtime,
        incident_id=iid,
        org_id=org,
        text="text B",
        source_version=2,
    )
    async with test_session_factory() as s:
        await s.execute(update(Incident).where(Incident.id == iid).values(title="text A"))
        await s.commit()  # v3, text back to A
    # Compute-and-compare happened against B's row; simulate the UNCHANGED UPDATE
    # for text A: it must not advance a row that holds B's hash.
    async with test_session_factory() as s:
        result = await s.execute(
            update(IncidentEmbedding)
            .where(
                IncidentEmbedding.incident_id == iid,
                IncidentEmbedding.content_hash == content_hash(settings.embed_model, "text A"),
                IncidentEmbedding.model == settings.embed_model,
                IncidentEmbedding.source_version < 3,
            )
            .values(source_version=3)
        )
        await s.commit()
    assert result.rowcount == 0  # type: ignore[attr-defined]
    row = await _get_row(test_session_factory, iid)
    assert row is not None
    assert row.source_version == 2
    async with test_session_factory() as s:
        assert iid in await find_stale_incident_ids(s, settings, 1000)
    # The real path heals it: hash differs, so it is rewritten.
    assert await index_incident(test_session_factory, settings, iid) is IndexOutcome.WRITTEN


async def test_index_changed_title_rewrites_hash(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    settings = EmbeddingSettings()
    iid = await _make_incident(test_session_factory, await _org_id(client))
    await index_incident(test_session_factory, settings, iid)
    first = await _get_row(test_session_factory, iid)
    assert first is not None
    async with test_session_factory() as s:
        await s.execute(update(Incident).where(Incident.id == iid).values(title="Database down"))
        await s.commit()
    assert await index_incident(test_session_factory, settings, iid) is IndexOutcome.WRITTEN
    second = await _get_row(test_session_factory, iid)
    assert second is not None
    assert second.content_hash != first.content_hash
    assert second.content_hash == content_hash(
        settings.embed_model, embedding_text("Database down", None)
    )


async def test_index_missing_incident_returns_missing(
    test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    outcome = await index_incident(test_session_factory, EmbeddingSettings(), uuid4())
    assert outcome is IndexOutcome.MISSING_INCIDENT


async def test_index_disabled_and_not_ready_outcomes(
    client: AsyncClient, test_session_factory: Factory
) -> None:
    settings = EmbeddingSettings()
    iid = await _make_incident(test_session_factory, await _org_id(client))
    # No runtime installed.
    assert await index_incident(test_session_factory, settings, iid) is IndexOutcome.DISABLED
    loading = SimilarityRuntime(lambda: None)  # type: ignore[arg-type,return-value]
    try:
        outcome = await index_incident(test_session_factory, settings, iid, runtime=loading)
        assert outcome is IndexOutcome.NOT_READY
    finally:
        loading.shutdown()
    assert await _get_row(test_session_factory, iid) is None


async def test_failed_runtime_gives_a_distinct_outcome_and_reconcile_stops(
    client: AsyncClient, test_session_factory: Factory
) -> None:
    def boom() -> None:
        raise RuntimeError("bad files")

    failed = SimilarityRuntime(boom)  # type: ignore[arg-type]
    failed.start_loading()
    await failed.wait_ready(10.0)
    try:
        iid = await _make_incident(test_session_factory, await _org_id(client))
        settings = EmbeddingSettings()
        outcome = await index_incident(test_session_factory, settings, iid, runtime=failed)
        assert outcome is IndexOutcome.MODEL_FAILED
        result = await reconcile(test_session_factory, settings, runtime=failed)
        assert result.written == 0
        assert result.found == 1  # stopped after the first failure, did not grind on
    finally:
        failed.shutdown()


async def test_index_error_is_swallowed(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    iid = await _make_incident(test_session_factory, await _org_id(client))

    async def boom(texts: list[str]) -> list[list[float]]:
        raise RuntimeError("embed exploded")

    similarity_runtime.embed = boom  # type: ignore[method-assign]
    outcome = await index_incident(test_session_factory, EmbeddingSettings(), iid)
    assert outcome is IndexOutcome.ERROR
    assert await _get_row(test_session_factory, iid) is None


async def test_concurrent_index_same_incident_no_conflict(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    settings = EmbeddingSettings()
    iid = await _make_incident(test_session_factory, await _org_id(client))
    results = await asyncio.gather(
        index_incident(test_session_factory, settings, iid),
        index_incident(test_session_factory, settings, iid),
    )
    assert all(r in (IndexOutcome.WRITTEN, IndexOutcome.UNCHANGED) for r in results)
    assert IndexOutcome.ERROR not in results
    assert await _count_rows(test_session_factory, iid) == 1


async def test_delete_incident_cascades_embedding(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    iid = await _make_incident(test_session_factory, await _org_id(client))
    await index_incident(test_session_factory, EmbeddingSettings(), iid)
    assert await _count_rows(test_session_factory, iid) == 1
    async with test_session_factory() as s:
        await s.execute(delete(Incident).where(Incident.id == iid))
        await s.commit()
    assert await _count_rows(test_session_factory, iid) == 0
    outcome = await index_incident(test_session_factory, EmbeddingSettings(), iid)
    assert outcome is IndexOutcome.MISSING_INCIDENT


async def test_stale_detection_missing_older_and_wrong_model(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    settings = EmbeddingSettings()
    org = await _org_id(client)
    missing = await _make_incident(test_session_factory, org, "missing one")
    older = await _make_incident(test_session_factory, org, "older one")
    wrong = await _make_incident(test_session_factory, org, "wrong model")
    fresh = await _make_incident(test_session_factory, org, "fresh one")
    for i in (older, wrong, fresh):
        await index_incident(test_session_factory, settings, i)
    async with test_session_factory() as s:
        await s.execute(
            update(Incident).where(Incident.id == older).values(title="older one edited")
        )
        await s.execute(
            update(IncidentEmbedding)
            .where(IncidentEmbedding.incident_id == wrong)
            .values(model="some/other-model")
        )
        await s.commit()
    async with test_session_factory() as s:
        stale = await find_stale_incident_ids(s, settings, 100)
    mine = [i for i in stale if i in {missing, older, wrong, fresh}]
    assert set(mine) == {missing, older, wrong}
    async with test_session_factory() as s:
        limited = await find_stale_incident_ids(s, settings, 1)
    assert len(limited) == 1


async def _index_everything(factory: Factory, settings: EmbeddingSettings) -> None:
    """Drain stale rows left by other tests so counts below are exact."""
    while True:
        async with factory() as s:
            ids = await find_stale_incident_ids(s, settings, 100)
        if not ids:
            return
        for i in ids:
            await index_incident(factory, settings, i)


async def test_reconcile_indexes_stale_then_is_idempotent(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    settings = EmbeddingSettings()
    await _index_everything(test_session_factory, settings)
    org = await _org_id(client)
    for n in range(3):
        await _make_incident(test_session_factory, org, f"stale {n}")
    result = await reconcile(test_session_factory, settings)
    assert result == ReconcileResult(found=3, written=3)
    again = await reconcile(test_session_factory, settings)
    assert again == ReconcileResult(found=0, written=0)


async def test_reconcile_respects_max_per_run(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    settings = EmbeddingSettings(reconcile_max_per_run=2, reconcile_batch_size=1)
    await _index_everything(test_session_factory, EmbeddingSettings())
    org = await _org_id(client)
    for n in range(3):
        await _make_incident(test_session_factory, org, f"capped {n}")
    result = await reconcile(test_session_factory, settings)
    assert result.written == 2


async def test_reconcile_time_budget_stops_a_run_early(
    client: AsyncClient,
    test_session_factory: Factory,
    similarity_runtime: SimilarityRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = EmbeddingSettings(reconcile_time_budget_seconds=2)
    await _index_everything(test_session_factory, EmbeddingSettings())
    org = await _org_id(client)
    for n in range(3):
        await _make_incident(test_session_factory, org, f"budgeted {n}")

    ticks = iter(range(1000))  # a fake clock that moves one second per reading
    monkeypatch.setattr(indexing, "logger", structlog.get_logger("test"))
    with capture_logs() as logs:
        result = await reconcile(test_session_factory, settings, clock=lambda: float(next(ticks)))
    assert result == ReconcileResult(found=1, written=1, budget_stopped=True)
    event = next(e for e in logs if e["event"] == "similarity.reconcile")
    assert event["budget_stopped"] is True
    assert event["written"] == 1

    # The next run picks up where this one stopped.
    ticks = iter(range(1000))
    resumed = await reconcile(test_session_factory, settings, clock=lambda: float(next(ticks)))
    assert resumed.written == 1 and resumed.budget_stopped is True


async def test_reconcile_within_budget_reports_not_stopped(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    await _index_everything(test_session_factory, EmbeddingSettings())
    org = await _org_id(client)
    await _make_incident(test_session_factory, org, "plenty of time")
    result = await reconcile(test_session_factory, EmbeddingSettings())
    assert result == ReconcileResult(found=1, written=1, budget_stopped=False)


async def test_reconcile_stops_when_batch_repeats_failures(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    settings = EmbeddingSettings(reconcile_batch_size=5)
    await _index_everything(test_session_factory, EmbeddingSettings())
    org = await _org_id(client)
    await _make_incident(test_session_factory, org, "always fails")

    async def boom(texts: list[str]) -> list[list[float]]:
        raise RuntimeError("nope")

    similarity_runtime.embed = boom  # type: ignore[method-assign]
    result = await asyncio.wait_for(reconcile(test_session_factory, settings), timeout=10)
    assert result.written == 0
    assert result.found == 1


async def test_reconcile_stops_on_not_ready(
    client: AsyncClient, test_session_factory: Factory
) -> None:
    org = await _org_id(client)
    await _make_incident(test_session_factory, org, "waiting")
    loading = SimilarityRuntime(lambda: None)  # type: ignore[arg-type,return-value]
    try:
        result = await reconcile(test_session_factory, EmbeddingSettings(), runtime=loading)
    finally:
        loading.shutdown()
    assert result.written == 0
    assert result.found >= 1


async def test_index_log_event_has_no_incident_text(
    client: AsyncClient,
    test_session_factory: Factory,
    similarity_runtime: SimilarityRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The module logger may already be cached by earlier tests; use a fresh one.
    monkeypatch.setattr(indexing, "logger", structlog.get_logger())
    marker = "zebra-unique-marker-title"
    iid = await _make_incident(
        test_session_factory, await _org_id(client), marker, "hidden-description-text"
    )
    with capture_logs() as logs:
        await index_incident(test_session_factory, EmbeddingSettings(), iid)
    events = [e for e in logs if e["event"] == "similarity.index"]
    assert len(events) == 1
    event = events[0]
    assert event["incident_id"] == str(iid)
    assert event["outcome"] == "written"
    assert isinstance(event["duration_ms"], int)
    dumped = repr(logs)
    assert marker not in dumped
    assert "hidden-description-text" not in dumped


async def test_stale_read_cannot_overwrite_newer_embedding(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    settings = EmbeddingSettings()
    org = await _org_id(client)
    iid = await _make_incident(test_session_factory, org, "version A title")
    version_a = await _version(test_session_factory, iid)
    await index_incident(test_session_factory, settings, iid)
    async with test_session_factory() as s:
        await s.execute(update(Incident).where(Incident.id == iid).values(title="version B title"))
        await s.commit()
    assert await index_incident(test_session_factory, settings, iid) is IndexOutcome.WRITTEN

    # A late job that read version A's text and timestamp now tries to write.
    late = await indexing._write_embedding(
        test_session_factory,
        settings,
        similarity_runtime,
        incident_id=iid,
        org_id=org,
        text=embedding_text("version A title", None),
        source_version=version_a,
    )
    assert late is IndexOutcome.UNCHANGED
    row = await _get_row(test_session_factory, iid)
    assert row is not None
    assert row.content_hash == content_hash(
        settings.embed_model, embedding_text("version B title", None)
    )
    async with test_session_factory() as s:
        assert iid not in await find_stale_incident_ids(s, settings, 1000)
