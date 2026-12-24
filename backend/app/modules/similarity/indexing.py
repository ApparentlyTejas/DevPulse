"""Indexing and reconciliation of incident embeddings.

`index_incident` embeds one incident's text and upserts it into
`incident_embeddings`. It uses its own short sessions (no transaction is held
open while the model runs), never raises, and is safe to run concurrently for
the same incident. `reconcile` finds stale or missing rows and re-indexes them
in bounded batches, so a lost job heals itself.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, cast
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import EmbeddingSettings
from app.core.logging import get_logger
from app.core.timing import elapsed_ms
from app.modules.incidents.models import Incident
from app.modules.similarity.models import IncidentEmbedding
from app.modules.similarity.runtime import (
    RuntimeState,
    SimilarityNotReadyError,
    SimilarityRuntime,
    get_runtime,
)
from app.modules.similarity.text import content_hash, embedding_text

logger = get_logger(__name__)


class IndexOutcome(StrEnum):
    WRITTEN = "written"
    UNCHANGED = "unchanged"
    MISSING_INCIDENT = "missing_incident"
    NOT_READY = "not_ready"
    MODEL_FAILED = "model_failed"
    DISABLED = "disabled"
    ERROR = "error"


async def _write_embedding(
    session_factory: async_sessionmaker[AsyncSession],
    settings: EmbeddingSettings,
    runtime: SimilarityRuntime,
    *,
    incident_id: UUID,
    org_id: UUID,
    text: str,
    source_version: int,
) -> IndexOutcome:
    """Embed `text` and upsert it, unless a newer version is already stored."""
    new_hash = content_hash(settings.embed_model, text)
    vectors = await runtime.embed([text])
    values = {
        "embedding": vectors[0],
        "model": settings.embed_model,
        "content_hash": new_hash,
        "org_id": org_id,
        "source_version": source_version,
    }
    insert_stmt = insert(IncidentEmbedding).values(incident_id=incident_id, **values)
    stmt = insert_stmt.on_conflict_do_update(
        index_elements=["incident_id"],
        set_={**values, "updated_at": func.now()},
        where=IncidentEmbedding.source_version <= insert_stmt.excluded.source_version,
    )
    async with session_factory() as session:
        result = await session.execute(stmt)
        await session.commit()
    # 0 rows: a newer version already won, so there is nothing left to write.
    rows = cast("CursorResult[Any]", result).rowcount
    return IndexOutcome.WRITTEN if rows else IndexOutcome.UNCHANGED


async def _mark_current_if_unchanged(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    incident_id: UUID,
    content_hash: str,
    model: str,
    source_version: int,
) -> int:
    """Same text as the stored row: record that this incident version is covered.

    Forward-only, and conditional on the row still holding the hash and model we
    compared against, so a concurrent rewrite (A-B-A edits) is never marked current.
    Returns how many rows it advanced (0 or 1).
    """
    async with session_factory() as session:
        result = await session.execute(
            update(IncidentEmbedding)
            .where(
                IncidentEmbedding.incident_id == incident_id,
                IncidentEmbedding.content_hash == content_hash,
                IncidentEmbedding.model == model,
                IncidentEmbedding.source_version < source_version,
            )
            .values(source_version=source_version)
        )
        await session.commit()
    return cast("CursorResult[Any]", result).rowcount


async def _index(
    session_factory: async_sessionmaker[AsyncSession],
    settings: EmbeddingSettings,
    incident_id: UUID,
    runtime: SimilarityRuntime,
) -> IndexOutcome:
    if runtime.state is RuntimeState.FAILED:
        # Final: the runtime never recovers, so retrying cannot help.
        return IndexOutcome.MODEL_FAILED
    if runtime.state is not RuntimeState.READY:
        return IndexOutcome.NOT_READY

    async with session_factory() as session:
        row = (
            await session.execute(
                select(
                    Incident.org_id, Incident.title, Incident.description, Incident.version
                ).where(Incident.id == incident_id)
            )
        ).one_or_none()
        if row is None:
            return IndexOutcome.MISSING_INCIDENT
        org_id, title, description, source_version = row
        stored = (
            await session.execute(
                select(IncidentEmbedding.content_hash, IncidentEmbedding.model).where(
                    IncidentEmbedding.incident_id == incident_id
                )
            )
        ).one_or_none()

    text = embedding_text(title, description)
    new_hash = content_hash(settings.embed_model, text)

    if (
        stored is not None
        and stored.content_hash == new_hash
        and stored.model == settings.embed_model
    ):
        await _mark_current_if_unchanged(
            session_factory,
            incident_id=incident_id,
            content_hash=new_hash,
            model=settings.embed_model,
            source_version=source_version,
        )
        return IndexOutcome.UNCHANGED

    return await _write_embedding(
        session_factory,
        settings,
        runtime,
        incident_id=incident_id,
        org_id=org_id,
        text=text,
        source_version=source_version,
    )


async def index_incident(
    session_factory: async_sessionmaker[AsyncSession],
    settings: EmbeddingSettings,
    incident_id: UUID,
    *,
    runtime: SimilarityRuntime | None = None,
) -> IndexOutcome:
    """Embed one incident and upsert its row. Never raises, never waits."""
    if runtime is None:
        runtime = get_runtime()
    start = time.perf_counter()
    try:
        if runtime is None:
            outcome = IndexOutcome.DISABLED
        else:
            outcome = await _index(session_factory, settings, incident_id, runtime)
    except SimilarityNotReadyError:
        outcome = IndexOutcome.NOT_READY
    except Exception as exc:
        outcome = IndexOutcome.ERROR
        logger.error(
            "similarity.index_error", incident_id=str(incident_id), error=type(exc).__name__
        )
    logger.info(
        "similarity.index",
        incident_id=str(incident_id),
        outcome=outcome.value,
        duration_ms=elapsed_ms(start),
    )
    return outcome


async def find_stale_incident_ids(
    db: AsyncSession, settings: EmbeddingSettings, limit: int
) -> list[UUID]:
    """Incidents with no embedding, an older embedding, or one from another model."""
    stmt = (
        select(Incident.id)
        .outerjoin(IncidentEmbedding, IncidentEmbedding.incident_id == Incident.id)
        .where(
            or_(
                IncidentEmbedding.incident_id.is_(None),
                IncidentEmbedding.source_version < Incident.version,
                IncidentEmbedding.model != settings.embed_model,
            )
        )
        .order_by(Incident.updated_at.asc())
        .limit(limit)
    )
    return list((await db.execute(stmt)).scalars().all())


@dataclass(frozen=True)
class ReconcileResult:
    found: int
    indexed: int  # WRITTEN or UNCHANGED
    budget_stopped: bool = False


# Outcomes after which no later incident in the run can succeed.
_HALTING_OUTCOMES = frozenset(
    {IndexOutcome.NOT_READY, IndexOutcome.DISABLED, IndexOutcome.MODEL_FAILED}
)
_INDEXED_OUTCOMES = frozenset({IndexOutcome.WRITTEN, IndexOutcome.UNCHANGED})


async def reconcile(
    session_factory: async_sessionmaker[AsyncSession],
    settings: EmbeddingSettings,
    *,
    runtime: SimilarityRuntime | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> ReconcileResult:
    """Re-index stale incidents in batches, up to `reconcile_max_per_run`.

    Stops when the runtime cannot embed, when a batch holds only incidents already
    attempted this run (so one that always fails cannot spin the loop), or when the
    time budget is spent. The budget is checked between incidents so a slow embedder
    ends the run before arq's job timeout kills it mid-write. The next run resumes.
    """
    if runtime is None:
        runtime = get_runtime()
    if runtime is None:
        return ReconcileResult(found=0, indexed=0)
    start = time.perf_counter()
    budget_start = clock()
    attempted: set[UUID] = set()
    indexed = 0
    budget_stopped = False
    halted = False
    while not (halted or budget_stopped) and len(attempted) < settings.reconcile_max_per_run:
        batch_size = min(
            settings.reconcile_batch_size, settings.reconcile_max_per_run - len(attempted)
        )
        async with session_factory() as session:
            # Over-fetch by what we already attempted so failures do not mask new work.
            ids = await find_stale_incident_ids(session, settings, batch_size + len(attempted))
        fresh = [i for i in ids if i not in attempted][:batch_size]
        if not fresh:
            break
        for incident_id in fresh:
            if clock() - budget_start >= settings.reconcile_time_budget_seconds:
                budget_stopped = True
                break
            attempted.add(incident_id)
            outcome = await index_incident(session_factory, settings, incident_id, runtime=runtime)
            indexed += outcome in _INDEXED_OUTCOMES
            if outcome in _HALTING_OUTCOMES:
                halted = True
                break
    logger.info(
        "similarity.reconcile",
        found=len(attempted),
        indexed=indexed,
        budget_stopped=budget_stopped,
        duration_ms=elapsed_ms(start),
    )
    return ReconcileResult(found=len(attempted), indexed=indexed, budget_stopped=budget_stopped)
