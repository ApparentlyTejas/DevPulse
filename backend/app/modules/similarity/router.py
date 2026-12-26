"""Similar-incident HTTP endpoint, nested under incidents."""

from __future__ import annotations

import time
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.config import get_settings
from app.core.rate_limit import rate_limit_by_org
from app.db.session import DbSession
from app.modules.auth.deps import CurrentUser
from app.modules.incidents.service import IncidentNotFoundError, OrgNotFoundError
from app.modules.similarity import retrieval
from app.modules.similarity.schemas import SimilarIncidentOut
from app.observability import metrics
from app.workers.queue import JobQueueDep, enqueue_index_safely

router = APIRouter()

_settings = get_settings()
_similar_rate_limit = Depends(
    rate_limit_by_org(
        scope="similar",
        limit=_settings.embeddings.similar_rate_limit_per_minute,
        window_seconds=60,
    )
)


@router.get(
    "/similar",
    response_model=list[SimilarIncidentOut],
    dependencies=[_similar_rate_limit],
)
async def list_similar_incidents(
    org_id: UUID,
    incident_id: UUID,
    db: DbSession,
    current_user: CurrentUser,
    queue: JobQueueDep,
) -> list[SimilarIncidentOut]:
    embeddings = get_settings().embeddings
    start = time.perf_counter()
    try:
        matches = await retrieval.find_similar(db, embeddings, org_id, incident_id, current_user.id)
    except OrgNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found"
        ) from exc
    except IncidentNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Incident not found"
        ) from exc
    except retrieval.SimilarityNotIndexedError as exc:
        metrics.SIMILAR_REQUESTS.labels("not_indexed").inc()
        # The worker owns the model. Ask it to index this version (one job per
        # incident version) and let the client retry.
        await enqueue_index_safely(queue, exc.incident_id, exc.version)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="This incident is still being indexed.",
            headers={"Retry-After": "5"},
        ) from exc
    metrics.SIMILAR_QUERY_DURATION.observe(time.perf_counter() - start)
    metrics.SIMILAR_REQUESTS.labels("ok" if embeddings.enabled else "disabled").inc()
    return [SimilarIncidentOut.from_match(m) for m in matches]
