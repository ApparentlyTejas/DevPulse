"""HTTP metrics, the /metrics endpoint, and the similarity and indexing counters."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY
from sqlalchemy import delete

from app.core.config import EmbeddingSettings, Settings
from app.main import create_app
from app.modules.similarity.indexing import IndexOutcome, index_incident, reconcile
from app.modules.similarity.models import IncidentEmbedding
from app.modules.similarity.runtime import SimilarityRuntime
from app.workers.queue import get_job_queue
from tests.api_helpers import Factory, create_incident, register_org, similar_url
from tests.similarity_fakes import RecordingJobQueue

pytestmark = pytest.mark.integration

_INCIDENT_ROUTE = "/api/v1/organizations/{org_id}/incidents/{incident_id}"


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


async def test_known_route_counted_by_template(client: AsyncClient) -> None:
    org, h = await register_org(client)
    inc = await create_incident(client, org, h, "template check")
    labels = {"route": _INCIDENT_ROUTE, "method": "GET", "status": "200"}
    before = _sample("http_requests_total", **labels)
    resp = await client.get(f"/api/v1/organizations/{org}/incidents/{inc}", headers=h)
    assert resp.status_code == 200
    assert _sample("http_requests_total", **labels) - before == 1
    assert _sample("http_request_duration_seconds_count", route=_INCIDENT_ROUTE, method="GET") > 0


async def test_unknown_paths_share_unmatched(client: AsyncClient) -> None:
    labels = {"route": "unmatched", "method": "GET", "status": "404"}
    before = _sample("http_requests_total", **labels)
    assert (await client.get("/wp-login.php")).status_code == 404
    assert (await client.get("/api/v1/xyz123")).status_code == 404
    assert _sample("http_requests_total", **labels) - before == 2
    body = (await client.get("/metrics")).text
    assert "wp-login" not in body
    assert "xyz123" not in body


async def test_unknown_methods_share_other(client: AsyncClient) -> None:
    def methods() -> set[str]:
        return {
            s.labels["method"]
            for m in REGISTRY.collect()
            if m.name in ("http_requests", "http_request_duration_seconds")
            for s in m.samples
            if "method" in s.labels
        }

    await client.request("ZZTOP1", "/api/v1/x")
    await client.request("ZZTOP2", "/api/v1/x")
    seen = methods()
    assert "OTHER" in seen
    assert not any(m.startswith("ZZTOP") for m in seen)
    assert seen <= {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "OTHER"}


async def test_metrics_endpoint_serves_text(client: AsyncClient) -> None:
    resp = await client.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain; version=0.0.4")
    assert "http_requests_total" in resp.text
    assert (await client.get("/api/v1/metrics")).status_code != 200


async def test_scrapes_are_not_counted(client: AsyncClient) -> None:
    await client.get("/metrics")
    assert not any(
        s.labels.get("route") == "/metrics"
        for m in REGISTRY.collect()
        if m.name == "http_requests"
        for s in m.samples
    )


async def test_metrics_disabled_is_404() -> None:
    settings = Settings()
    settings.observability.metrics_enabled = False
    app = create_app(settings)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/metrics")).status_code == 404


# --- similarity --------------------------------------------------------------


async def test_similar_ok_outcome(
    client: AsyncClient, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await register_org(client)
    src = await create_incident(client, org, h, "Checkout gateway timeout")
    await create_incident(client, org, h, "Checkout gateway timeout errors")
    before = _sample("devpulse_similar_requests_total", outcome="ok")
    before_n = _sample("devpulse_similar_query_duration_seconds_count")
    resp = await client.get(similar_url(org, src), headers=h)
    assert resp.status_code == 200
    assert _sample("devpulse_similar_requests_total", outcome="ok") - before == 1
    assert _sample("devpulse_similar_query_duration_seconds_count") - before_n == 1


async def test_similar_not_indexed_outcome(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await register_org(client)
    src = await create_incident(client, org, h, "Checkout gateway timeout")
    async with test_session_factory() as s:
        await s.execute(delete(IncidentEmbedding).where(IncidentEmbedding.incident_id == src))
        await s.commit()
    client._transport.app.dependency_overrides[get_job_queue] = lambda: RecordingJobQueue()  # type: ignore[attr-defined]
    before = _sample("devpulse_similar_requests_total", outcome="not_indexed")
    assert (await client.get(similar_url(org, src), headers=h)).status_code == 503
    assert _sample("devpulse_similar_requests_total", outcome="not_indexed") - before == 1


async def test_similar_disabled_outcome(client: AsyncClient) -> None:
    org, h = await register_org(client)
    src = await create_incident(client, org, h, "Anything")
    before = _sample("devpulse_similar_requests_total", outcome="disabled")
    assert (await client.get(similar_url(org, src), headers=h)).status_code == 200
    assert _sample("devpulse_similar_requests_total", outcome="disabled") - before == 1


# --- indexing ----------------------------------------------------------------


async def test_index_incident_counts_each_outcome(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    from uuid import uuid4

    org, h = await register_org(client)
    iid = await create_incident(client, org, h, "index me")
    settings = EmbeddingSettings()

    def count(outcome: IndexOutcome) -> float:
        return _sample("devpulse_index_jobs_total", outcome=outcome.value)

    embed_before = _sample("devpulse_embed_duration_seconds_count")
    # The inline queue may already have indexed it; force a rewrite for a WRITTEN result.
    async with test_session_factory() as s:
        await s.execute(delete(IncidentEmbedding).where(IncidentEmbedding.incident_id == iid))
        await s.commit()
    w, u, m = (
        count(IndexOutcome.WRITTEN),
        count(IndexOutcome.UNCHANGED),
        count(IndexOutcome.MISSING_INCIDENT),
    )
    assert await index_incident(test_session_factory, settings, iid) is IndexOutcome.WRITTEN
    assert await index_incident(test_session_factory, settings, iid) is IndexOutcome.UNCHANGED
    assert (
        await index_incident(test_session_factory, settings, uuid4())
        is IndexOutcome.MISSING_INCIDENT
    )
    assert count(IndexOutcome.WRITTEN) - w == 1
    assert count(IndexOutcome.UNCHANGED) - u == 1
    assert count(IndexOutcome.MISSING_INCIDENT) - m == 1
    assert _sample("devpulse_embed_duration_seconds_count") - embed_before == 1


async def test_reconcile_counts_runs_and_indexed(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await register_org(client)
    await create_incident(client, org, h, "stale one")
    async with test_session_factory() as s:
        await s.execute(delete(IncidentEmbedding))
        await s.commit()
    runs = _sample("devpulse_reconcile_runs_total", budget_stopped="false")
    indexed = _sample("devpulse_reconcile_indexed_total")
    result = await reconcile(test_session_factory, EmbeddingSettings())
    assert result.indexed >= 1
    assert _sample("devpulse_reconcile_runs_total", budget_stopped="false") - runs == 1
    assert _sample("devpulse_reconcile_indexed_total") - indexed == result.indexed


async def test_reconcile_budget_stopped_label(
    client: AsyncClient, test_session_factory: Factory, similarity_runtime: SimilarityRuntime
) -> None:
    org, h = await register_org(client)
    await create_incident(client, org, h, "stale two")
    async with test_session_factory() as s:
        await s.execute(delete(IncidentEmbedding))
        await s.commit()
    before = _sample("devpulse_reconcile_runs_total", budget_stopped="true")
    ticks = iter([0.0, 1000.0, 2000.0, 3000.0])
    result = await reconcile(
        test_session_factory,
        EmbeddingSettings(reconcile_time_budget_seconds=2),
        clock=lambda: next(ticks),
    )
    assert result.budget_stopped
    assert _sample("devpulse_reconcile_runs_total", budget_stopped="true") - before == 1
