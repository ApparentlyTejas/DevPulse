"""Dense similar-incident retrieval.

Exact pgvector cosine search within the source incident's org, restricted to
vectors produced by the configured model. The score is cosine similarity
(1 - cosine distance). Every query is restricted to the source incident's org.
Nothing here writes.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import EmbeddingSettings
from app.core.logging import get_logger
from app.modules.incidents import service as incidents_service
from app.modules.incidents.models import Incident
from app.modules.similarity.models import IncidentEmbedding

logger = get_logger(__name__)


class SimilarityNotIndexedError(Exception):
    """The source incident has no stored vector from the configured model yet.

    Retrieval never embeds (only the worker loads the model), so the caller
    decides what to do: the endpoint asks for an index job and tells the client
    to retry, prompts simply go without context.
    """

    def __init__(self, incident_id: UUID, version: int) -> None:
        super().__init__(f"incident {incident_id} version {version} is not indexed")
        self.incident_id = incident_id
        self.version = version


@dataclass(frozen=True)
class SimilarMatch:
    incident: Incident
    score: float


async def dense_candidates(
    db: AsyncSession,
    org_id: UUID,
    source_id: UUID,
    vector: list[float],
    k: int,
    model: str,
) -> list[tuple[UUID, float]]:
    """Nearest same-org incidents embedded by `model`, as (incident_id, cosine similarity)."""
    distance = IncidentEmbedding.embedding.cosine_distance(vector)
    stmt = (
        select(IncidentEmbedding.incident_id, distance.label("distance"))
        .where(IncidentEmbedding.org_id == org_id)
        .where(IncidentEmbedding.incident_id != source_id)
        .where(IncidentEmbedding.model == model)
        .order_by(distance, IncidentEmbedding.incident_id)
        .limit(k)
    )
    return [(row.incident_id, 1.0 - float(row.distance)) for row in await db.execute(stmt)]


def _ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


async def _stored_vector(db: AsyncSession, incident: Incident, model: str) -> list[float]:
    """The incident's stored vector from the configured model, within its own org."""
    stored = await db.scalar(
        select(IncidentEmbedding.embedding).where(
            IncidentEmbedding.incident_id == incident.id,
            IncidentEmbedding.org_id == incident.org_id,
            IncidentEmbedding.model == model,
        )
    )
    if stored is None:
        raise SimilarityNotIndexedError(incident.id, incident.version)
    return [float(x) for x in stored]


async def _load_incidents(db: AsyncSession, org_id: UUID, ids: list[UUID]) -> dict[UUID, Incident]:
    if not ids:
        return {}
    rows = await db.scalars(select(Incident).where(Incident.org_id == org_id, Incident.id.in_(ids)))
    return {inc.id: inc for inc in rows}


async def find_similar_for_incident(
    db: AsyncSession,
    settings: EmbeddingSettings,
    incident: Incident,
    *,
    min_score: float,
) -> list[SimilarMatch]:
    """Matches for `incident`, or [] when disabled.

    Raises `SimilarityNotIndexedError` when the incident has no current-model vector.
    """
    if not settings.enabled:
        return []

    total_start = time.perf_counter()
    org_id, source_id = incident.org_id, incident.id

    start = time.perf_counter()
    vector = await _stored_vector(db, incident, settings.embed_model)
    candidates = await dense_candidates(
        db, org_id, source_id, vector, settings.top_k, settings.embed_model
    )
    dense_ms = _ms(start)

    kept = [(i, score) for i, score in candidates if score >= min_score]
    by_id = await _load_incidents(db, org_id, [i for i, _ in kept])
    matches = [SimilarMatch(by_id[i], score) for i, score in kept if i in by_id]

    logger.info(
        "similarity.search",
        org_id=str(org_id),
        incident_id=str(source_id),
        candidate_n=len(candidates),
        result_n=len(matches),
        dense_ms=dense_ms,
        total_ms=_ms(total_start),
    )
    return matches


async def find_similar(
    db: AsyncSession,
    settings: EmbeddingSettings,
    org_id: UUID,
    incident_id: UUID,
    user_id: UUID,
) -> list[SimilarMatch]:
    incident = await incidents_service.get_incident(db, org_id, incident_id, user_id)
    return await find_similar_for_incident(db, settings, incident, min_score=settings.min_score)
