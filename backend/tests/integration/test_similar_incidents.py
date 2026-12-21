"""Dense retrieval and the /similar endpoint."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
import structlog
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from app.core.config import EmbeddingSettings, get_settings
from app.main import create_app
from app.modules.incidents.models import Incident
from app.modules.similarity import retrieval
from app.modules.similarity.models import IncidentEmbedding
from app.modules.similarity.retrieval import find_similar_for_incident
from app.modules.similarity.runtime import (
    RuntimeState,
    SimilarityNotReadyError,
    SimilarityRuntime,
    set_runtime,
)

pytestmark = pytest.mark.integration

Factory = async_sessionmaker[AsyncSession]
AUTH = "/api/v1/auth"
ORGS = "/api/v1/organizations"
Hdrs = dict[str, str]


async def _org(client: AsyncClient) -> tuple[UUID, Hdrs]:
    email = f"{uuid4().hex[:10]}@example.com"
    reg = await client.post(AUTH + "/register", json={"email": email, "password": "password99"})
    hdrs = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    org = await client.post(
        ORGS, json={"name": "Org", "slug": f"org-{uuid4().hex[:10]}"}, headers=hdrs
    )
    return UUID(org.json()["id"]), hdrs


async def _incident(
    client: AsyncClient,
    org_id: UUID,
    hdrs: Hdrs,
    title: str,
    description: str | None = None,
) -> UUID:
    body: dict[str, str] = {"title": title, "severity": "sev2"}
    if description is not None:
        body["description"] = description
    resp = await client.post(f"{ORGS}/{org_id}/incidents", json=body, headers=hdrs)
    assert resp.status_code == 201, resp.text
    return UUID(resp.json()["id"])


def _url(org_id: UUID, incident_id: UUID) -> str:
    return f"{ORGS}/{org_id}/incidents/{incident_id}/similar"


async def _similar(client: AsyncClient, org_id: UUID, hdrs: Hdrs, incident_id: UUID) -> list[dict]:  # type: ignore[type-arg]
    resp = await client.get(_url(org_id, incident_id), headers=hdrs)
    assert resp.status_code == 200, resp.text
    return resp.json()  # type: ignore[no-any-return]


async def _run(factory: Factory, incident_id: UUID, min_score: float = 0.0) -> list[UUID]:
    async with factory() as s:
        inc = await s.get(Incident, incident_id)
        assert inc is not None
        matches = await find_similar_for_incident(s, EmbeddingSettings(), inc, min_score=min_score)
        return [m.incident.id for m in matches]


async def _set_model(factory: Factory, incident_id: UUID, model: str) -> None:
    async with factory() as s:
        await s.execute(
            update(IncidentEmbedding)
            .where(IncidentEmbedding.incident_id == incident_id)
            .values(model=model)
        )
        await s.commit()


async def test_returns_related_incidents_best_first(
    client: AsyncClient, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Checkout payment gateway timeout")
    close = await _incident(client, org, h, "Checkout payment gateway timeout errors")
    mid = await _incident(client, org, h, "Payment gateway slow")
    await _incident(client, org, h, "Coffee machine broken in kitchen")
    out = await _similar(client, org, h, src)
    ids = [UUID(o["id"]) for o in out]
    assert ids[:2] == [close, mid]
    assert out[0]["score"] >= out[1]["score"]
    assert {
        "id",
        "title",
        "severity",
        "incident_status",
        "created_at",
        "resolved_at",
        "score",
    } <= set(out[0])


async def test_never_returns_other_org_incidents_with_identical_text(
    client: AsyncClient,
    test_session_factory: Factory,
    similarity_runtime: SimilarityRuntime,
) -> None:
    org_a, ha = await _org(client)
    org_b, hb = await _org(client)
    src = await _incident(client, org_a, ha, "Redis eviction storm", "ECONNRESET on cache nodes")
    mine = await _incident(client, org_a, ha, "Redis eviction storm", "ECONNRESET on cache nodes")
    theirs = await _incident(client, org_b, hb, "Redis eviction storm", "ECONNRESET on cache nodes")
    ids = await _run(test_session_factory, src)
    assert theirs not in ids
    assert ids == [mine]


async def test_source_not_in_own_results(
    client: AsyncClient, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Disk full on db host")
    await _incident(client, org, h, "Disk full on cache host")
    out = await _similar(client, org, h, src)
    assert str(src) not in [o["id"] for o in out]


async def test_capped_at_top_k(client: AsyncClient, similarity_runtime: SimilarityRuntime) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Disk full on db host")
    for i in range(6):
        await _incident(client, org, h, f"Disk full on db host {i}")
    out = await _similar(client, org, h, src)
    assert len(out) == EmbeddingSettings().top_k


async def test_weak_matches_dropped_so_result_can_be_empty(
    client: AsyncClient, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Checkout payment gateway timeout")
    await _incident(client, org, h, "Quarterly offsite catering menu")
    assert await _similar(client, org, h, src) == []


async def test_single_incident_org_returns_empty(
    client: AsyncClient, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Only one")
    assert await _similar(client, org, h, src) == []


async def test_missing_embedding_returns_results_without_writing(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Checkout payment gateway timeout")
    close = await _incident(client, org, h, "Checkout payment gateway timeout errors")
    async with test_session_factory() as s:
        await s.execute(delete(IncidentEmbedding).where(IncidentEmbedding.incident_id == src))
        await s.commit()
    out = await _similar(client, org, h, src)
    assert close in [UUID(o["id"]) for o in out]
    async with test_session_factory() as s:
        count = (
            await s.execute(
                select(func.count())
                .select_from(IncidentEmbedding)
                .where(IncidentEmbedding.incident_id == src)
            )
        ).scalar_one()
    assert count == 0


async def test_special_characters_and_very_short_text_do_not_error(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    weird = await _incident(client, org, h, "It's down: api.example.com:443/v1 & more | !")
    stop = await _incident(client, org, h, "The")
    await _incident(client, org, h, "api.example.com:443/v1 is down")
    await _incident(client, org, h, "O'Brien \\ backslash (paren) <tag> *star*")
    for iid in (weird, stop):
        assert (await client.get(_url(org, iid), headers=h)).status_code == 200
        await _run(test_session_factory, iid)


async def test_other_org_incident_404(
    client: AsyncClient, similarity_runtime: SimilarityRuntime
) -> None:
    org_a, ha = await _org(client)
    org_b, hb = await _org(client)
    inc = await _incident(client, org_b, hb, "Theirs")
    resp = await client.get(_url(org_a, inc), headers=ha)
    assert resp.status_code == 404
    resp = await client.get(_url(org_b, inc), headers=ha)
    assert resp.status_code == 404
    resp = await client.get(_url(org_a, uuid4()), headers=ha)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Incident not found"


async def test_disabled_returns_empty(client: AsyncClient) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Anything")
    assert await _similar(client, org, h, src) == []


async def test_failed_models_return_empty(client: AsyncClient) -> None:
    def boom() -> None:
        raise RuntimeError("bad files")

    runtime = SimilarityRuntime(boom)  # type: ignore[arg-type]
    runtime.start_loading()
    await runtime.wait_ready(10.0)
    assert runtime.state is RuntimeState.FAILED
    set_runtime(runtime)
    try:
        org, h = await _org(client)
        src = await _incident(client, org, h, "Anything")
        assert await _similar(client, org, h, src) == []
    finally:
        set_runtime(None)
        runtime.shutdown()


async def test_loading_models_return_503_with_retry_after(client: AsyncClient) -> None:
    runtime = SimilarityRuntime(lambda: None)  # type: ignore[arg-type,return-value]
    set_runtime(runtime)  # never started: stays LOADING
    try:
        org, h = await _org(client)
        src = await _incident(client, org, h, "Anything")
        resp = await client.get(_url(org, src), headers=h)
        assert resp.status_code == 503
        assert resp.json()["detail"] == "Similar incidents are still warming up."
        assert resp.headers["Retry-After"] == "30"
    finally:
        set_runtime(None)
        runtime.shutdown()


async def test_rate_limited_returns_429(
    client: AsyncClient, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Anything")
    limit = get_settings().embeddings.similar_rate_limit_per_minute
    for _ in range(limit):
        assert (await client.get(_url(org, src), headers=h)).status_code == 200
    resp = await client.get(_url(org, src), headers=h)
    assert resp.status_code == 429
    assert "Retry-After" in resp.headers


async def test_search_log_event_has_timings_and_no_text(
    client: AsyncClient,
    similarity_runtime: SimilarityRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The app caches its logger on first use, so capture_logs would miss it; patch in a fresh one.
    monkeypatch.setattr(retrieval, "logger", structlog.get_logger("test"))
    org, h = await _org(client)
    src = await _incident(client, org, h, "Secretive checkout meltdown")
    await _incident(client, org, h, "Secretive checkout meltdown again")
    with capture_logs() as logs:
        out = await _similar(client, org, h, src)
    events = [e for e in logs if e["event"] == "similarity.search"]
    assert len(events) == 1
    e = events[0]
    assert e["org_id"] == str(org)
    assert e["incident_id"] == str(src)
    assert e["result_n"] == len(out)
    for key in ("candidate_n", "dense_ms", "total_ms"):
        assert isinstance(e[key], int)
    for gone in ("mode", "outcome", "lexical_n", "fused_n", "lexical_ms", "rerank_ms"):
        assert gone not in e
    assert "Secretive" not in repr(e)


async def test_readyz_reports_similarity_state_without_changing_status() -> None:
    from fastapi.testclient import TestClient

    runtime = SimilarityRuntime(lambda: (_ for _ in ()).throw(RuntimeError("x")))  # type: ignore[arg-type,return-value]
    runtime.start_loading()
    await runtime.wait_ready(10.0)
    set_runtime(runtime)
    try:
        app = create_app()
        with TestClient(app) as http:
            resp = http.get("/readyz")
        body = resp.json()
        assert body["checks"]["similarity"] == {"status": "failed"}
        # Status code still follows db/redis only (whatever they are here).
        ok = body["checks"]["db"]["status"] == "ok" and body["checks"]["redis"]["status"] == "ok"
        assert resp.status_code == (200 if ok else 503)
    finally:
        set_runtime(None)
        runtime.shutdown()


async def test_readyz_similarity_disabled_by_default() -> None:
    from fastapi.testclient import TestClient

    set_runtime(None)
    with TestClient(create_app()) as http:
        body = http.get("/readyz").json()
    assert body["checks"]["similarity"] == {"status": "disabled"}


def test_not_ready_error_is_importable() -> None:
    assert issubclass(SimilarityNotReadyError, RuntimeError)


async def test_row_from_another_model_is_never_returned_even_when_nearest(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Checkout payment gateway timeout")
    twin = await _incident(client, org, h, "Checkout payment gateway timeout")
    far = await _incident(client, org, h, "Payment gateway slow")
    assert (await _run(test_session_factory, src))[0] == twin
    await _set_model(test_session_factory, twin, "some/other-model")
    ids = await _run(test_session_factory, src)
    assert twin not in ids
    assert ids == [far]


async def test_stale_model_source_vector_is_not_used_as_the_query(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Checkout payment gateway timeout")
    close = await _incident(client, org, h, "Checkout payment gateway timeout errors")
    await _incident(client, org, h, "Coffee machine broken in kitchen")
    # Poison the source's stored vector with the vector of an unrelated incident,
    # then mark it as produced by another model: it must be recomputed, not used.
    async with test_session_factory() as s:
        other = await s.scalar(
            select(IncidentEmbedding.embedding)
            .join(Incident, Incident.id == IncidentEmbedding.incident_id)
            .where(Incident.title == "Coffee machine broken in kitchen", Incident.org_id == org)
        )
        await s.execute(
            update(IncidentEmbedding)
            .where(IncidentEmbedding.incident_id == src)
            .values(embedding=other, model="some/other-model")
        )
        await s.commit()
    ids = await _run(test_session_factory, src)
    assert ids[0] == close


async def test_threshold_filters_and_scores_are_cosine_similarity(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Checkout payment gateway timeout")
    close = await _incident(client, org, h, "Checkout payment gateway timeout errors")
    out = await _similar(client, org, h, src)
    assert [UUID(o["id"]) for o in out] == [close]
    assert 0.55 <= out[0]["score"] <= 1.0
    assert await _run(test_session_factory, src, min_score=0.999) == []


async def test_results_are_ordered_by_score_then_incident_id(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Disk full on db host")
    twins = [await _incident(client, org, h, "Disk full on cache host") for _ in range(3)]
    assert await _run(test_session_factory, src) == sorted(twins)


async def test_unauthenticated_similar_request_does_not_consume_budget(
    client: AsyncClient, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    src = await _incident(client, org, h, "Anything")
    limit = get_settings().embeddings.similar_rate_limit_per_minute
    for _ in range(limit + 1):
        assert (await client.get(_url(org, src))).status_code in (401, 403)
    assert (await client.get(_url(org, src), headers=h)).status_code == 200


async def test_non_member_cannot_consume_org_budget(
    client: AsyncClient, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await _org(client)
    _, outsider = await _org(client)
    src = await _incident(client, org, h, "Anything")
    limit = get_settings().embeddings.similar_rate_limit_per_minute
    for _ in range(limit + 1):
        assert (await client.get(_url(org, src), headers=outsider)).status_code == 404
    assert (await client.get(_url(org, src), headers=h)).status_code == 200
