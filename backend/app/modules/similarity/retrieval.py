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
from app.core.timing import elapsed_ms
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


async def _nearest_incidents(
    db: AsyncSession,
    incident: Incident,
    vector: list[float],
    k: int,
    model: str,
) -> list[tuple[Incident, float]]:
    """Nearest same-org incidents embedded by `model`, as (incident, cosine similarity)."""
    distance = IncidentEmbedding.embedding.cosine_distance(vector)
    stmt = (
        select(Incident, distance.label("distance"))
        .join(IncidentEmbedding, IncidentEmbedding.incident_id == Incident.id)
        .where(Incident.org_id == incident.org_id)
        .where(IncidentEmbedding.org_id == incident.org_id)
        .where(IncidentEmbedding.model == model)
        .where(Incident.id != incident.id)
        .order_by(distance, Incident.id)
        .limit(k)
    )
    return [(row.Incident, 1.0 - float(row.distance)) for row in await db.execute(stmt)]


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

    start = time.perf_counter()
    vector = await _stored_vector(db, incident, settings.embed_model)
    candidates = await _nearest_incidents(
        db, incident, vector, settings.top_k, settings.embed_model
    )
    dense_ms = elapsed_ms(start)

    matches = [SimilarMatch(inc, score) for inc, score in candidates if score >= min_score]

    logger.info(
        "similarity.search",
        org_id=str(incident.org_id),
        incident_id=str(incident.id),
        candidate_n=len(candidates),
        result_n=len(matches),
        dense_ms=dense_ms,
        total_ms=elapsed_ms(total_start),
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
