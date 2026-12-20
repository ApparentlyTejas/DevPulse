"""Hybrid similar-incident retrieval.

Dense (pgvector cosine) and lexical (Postgres full-text) candidates are fused
with Reciprocal Rank Fusion, then optionally reranked by a cross-encoder. Every
query is restricted to the source incident's org. Nothing here writes.
"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from sqlalchemy import func, literal, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.config import EmbeddingSettings
from app.core.logging import get_logger
from app.modules.incidents import service as incidents_service
from app.modules.incidents.models import Incident
from app.modules.services.models import Service
from app.modules.similarity.models import IncidentEmbedding
from app.modules.similarity.runtime import (
    RuntimeState,
    SimilarityNotReadyError,
    SimilarityRuntime,
    get_runtime,
)
from app.modules.similarity.text import embedding_text, rerank_text

logger = get_logger(__name__)

RRF_K = 60


class RetrievalMode(StrEnum):
    DENSE = "dense"
    LEXICAL = "lexical"
    HYBRID = "hybrid"
    HYBRID_RERANK = "hybrid_rerank"


@dataclass(frozen=True)
class SimilarMatch:
    incident: Incident
    score: float


def fuse_rrf(ranked_lists: list[list[UUID]], *, k: int = RRF_K, limit: int) -> list[UUID]:
    """Reciprocal Rank Fusion: sum 1/(k + rank) per list, best first, deduped."""
    scores: dict[UUID, float] = defaultdict(float)
    first_seen: dict[UUID, int] = {}
    for ranked in ranked_lists:
        for rank, item in enumerate(ranked, start=1):
            scores[item] += 1.0 / (k + rank)
            first_seen.setdefault(item, len(first_seen))
    ordered = sorted(scores, key=lambda i: (-scores[i], first_seen[i]))
    return ordered[:limit]


async def dense_candidates(
    db: AsyncSession, org_id: UUID, source_id: UUID, vector: list[float], k: int
) -> list[UUID]:
    stmt = (
        select(IncidentEmbedding.incident_id)
        .where(IncidentEmbedding.org_id == org_id)
        .where(IncidentEmbedding.incident_id != source_id)
        .order_by(
            IncidentEmbedding.embedding.cosine_distance(vector), IncidentEmbedding.incident_id
        )
        .limit(k)
    )
    return list((await db.scalars(stmt)).all())


async def lexical_candidates(db: AsyncSession, org_id: UUID, source_id: UUID, k: int) -> list[UUID]:
    """Full-text candidates, with the query built in SQL from the source's own tsvector.

    Roughly:
        to_tsquery('simple', (SELECT string_agg(quote_literal(l), ' | ')
                              FROM incidents s, unnest(tsvector_to_array(s.search_tsv)) l
                              WHERE s.id = :source AND s.org_id = :org))
    Each lexeme is quoted by Postgres, so no user text is ever spliced into
    tsquery syntax. A NULL or empty query matches nothing.
    """
    src = aliased(Incident, name="src")
    lexeme = (
        func.unnest(func.tsvector_to_array(src.search_tsv)).table_valued("lexeme").lateral("lexeme")
    )
    joined_lexemes = (
        select(func.string_agg(func.quote_literal(lexeme.c.lexeme), literal(" | ")))
        .select_from(src)
        .join(lexeme, true())
        .where(src.id == source_id, src.org_id == org_id)
        .scalar_subquery()
    )
    query = func.to_tsquery("simple", joined_lexemes)
    stmt = (
        select(Incident.id)
        .where(Incident.org_id == org_id)
        .where(Incident.id != source_id)
        .where(Incident.search_tsv.op("@@")(query))
        .order_by(func.ts_rank_cd(Incident.search_tsv, query).desc(), Incident.id)
        .limit(k)
    )
    return list((await db.scalars(stmt)).all())


def _ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


async def _stored_or_computed_vector(
    db: AsyncSession, runtime: SimilarityRuntime, incident: Incident
) -> list[float]:
    stored = await db.scalar(
        select(IncidentEmbedding.embedding).where(
            IncidentEmbedding.incident_id == incident.id,
            IncidentEmbedding.org_id == incident.org_id,
        )
    )
    if stored is not None:
        return [float(x) for x in stored]
    vectors = await runtime.embed([embedding_text(incident.title, incident.description)])
    return vectors[0]


async def _load_candidates(
    db: AsyncSession, org_id: UUID, ids: list[UUID]
) -> list[tuple[Incident, str | None]]:
    """Incidents plus current service names, in `ids` order, org-restricted."""
    if not ids:
        return []
    rows = (
        await db.execute(
            select(Incident, Service.name)
            .outerjoin(Service, Service.id == Incident.service_id)
            .where(Incident.org_id == org_id, Incident.id.in_(ids))
        )
    ).all()
    by_id = {inc.id: (inc, name) for inc, name in rows}
    return [by_id[i] for i in ids if i in by_id]


async def find_similar_for_incident(
    db: AsyncSession,
    settings: EmbeddingSettings,
    incident: Incident,
    *,
    min_score: float,
    mode: RetrievalMode = RetrievalMode.HYBRID_RERANK,
) -> list[SimilarMatch]:
    runtime = get_runtime()
    if runtime is None or runtime.state is RuntimeState.FAILED:
        return []
    if runtime.state is RuntimeState.LOADING:
        raise SimilarityNotReadyError("similarity models are still loading")

    total_start = time.perf_counter()
    org_id, source_id = incident.org_id, incident.id
    dense_ids: list[UUID] = []
    lexical_ids: list[UUID] = []
    dense_ms = lexical_ms = rerank_ms = 0

    if mode is not RetrievalMode.LEXICAL:
        start = time.perf_counter()
        vector = await _stored_or_computed_vector(db, runtime, incident)
        dense_ids = await dense_candidates(db, org_id, source_id, vector, settings.candidate_k)
        dense_ms = _ms(start)
    if mode is not RetrievalMode.DENSE:
        start = time.perf_counter()
        lexical_ids = await lexical_candidates(db, org_id, source_id, settings.candidate_k)
        lexical_ms = _ms(start)

    if mode is RetrievalMode.DENSE:
        fused = dense_ids
    elif mode is RetrievalMode.LEXICAL:
        fused = lexical_ids
    else:
        fused = fuse_rrf([dense_ids, lexical_ids], limit=settings.fused_k)

    matches: list[SimilarMatch]
    outcome = "ok"
    if mode is RetrievalMode.HYBRID_RERANK and not runtime.has_reranker:
        # Misconfiguration guard: without scores there is no way to drop weak matches.
        matches = []
        outcome = "no_reranker"
    elif mode is RetrievalMode.HYBRID_RERANK and fused:
        candidates = await _load_candidates(db, org_id, fused)
        source_service = await db.scalar(
            select(Service.name).where(Service.id == incident.service_id, Service.org_id == org_id)
        )
        source_text = rerank_text(incident.title, incident.description, source_service)
        docs = [rerank_text(c.title, c.description, name) for c, name in candidates]
        start = time.perf_counter()
        scores = await runtime.rerank(source_text, docs)
        rerank_ms = _ms(start)
        scored = sorted(
            ((c, s) for (c, _), s in zip(candidates, scores, strict=True) if s >= min_score),
            key=lambda pair: -pair[1],
        )
        matches = [SimilarMatch(c, float(s)) for c, s in scored[: settings.top_k]]
    else:
        # Non-rerank modes: fused order, no threshold.
        top = await _load_candidates(db, org_id, fused[: settings.top_k])
        matches = [SimilarMatch(c, 1.0) for c, _ in top]

    logger.info(
        "similarity.search",
        org_id=str(org_id),
        incident_id=str(source_id),
        mode=mode.value,
        outcome=outcome,
        dense_n=len(dense_ids),
        lexical_n=len(lexical_ids),
        fused_n=len(fused),
        result_n=len(matches),
        dense_ms=dense_ms,
        lexical_ms=lexical_ms,
        rerank_ms=rerank_ms,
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
    return await find_similar_for_incident(
        db, settings, incident, min_score=settings.min_rerank_score
    )
