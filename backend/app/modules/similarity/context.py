"""Similar past incidents as prompt context for triage and postmortems.

Read-only and best effort: nothing here may make triage or postmortem fail, so
`similar_context_for_prompt` swallows every error and returns no context.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import EmbeddingSettings
from app.core.logging import get_logger
from app.modules.ai.models import Postmortem
from app.modules.incidents.models import Incident, IncidentStatus
from app.modules.similarity.retrieval import (
    SimilarityNotIndexedError,
    find_similar_for_incident,
)

logger = get_logger(__name__)

EXCERPT_LIMIT = 1500
_EXCERPT_HEADINGS = ("root cause", "resolution")
_H2 = re.compile(r"^##[ \t]+(.*?)[ \t]*$", re.MULTILINE)


@dataclass(frozen=True)
class SimilarContext:
    title: str
    severity: str
    status: str
    created_at: datetime
    resolved_at: datetime | None
    postmortem_excerpt: str | None


def postmortem_excerpt(markdown: str, limit: int = EXCERPT_LIMIT) -> str:
    """The Root Cause and Resolution sections, or the opening text if neither exists."""
    headings = list(_H2.finditer(markdown))
    sections: list[str] = []
    for i, heading in enumerate(headings):
        if heading.group(1).strip().lower() not in _EXCERPT_HEADINGS:
            continue
        end = headings[i + 1].start() if i + 1 < len(headings) else len(markdown)
        sections.append(markdown[heading.start() : end].strip())
    text = "\n\n".join(sections) if sections else markdown
    return text[:limit]


async def _latest_postmortems(db: AsyncSession, incidents: list[Incident]) -> dict[UUID, str]:
    """Latest postmortem content per incident, in a single query."""
    if not incidents:
        return {}
    rows = await db.execute(
        select(Postmortem.incident_id, Postmortem.content)
        .where(Postmortem.incident_id.in_([i.id for i in incidents]))
        .distinct(Postmortem.incident_id)
        .order_by(Postmortem.incident_id, Postmortem.created_at.desc())
    )
    return dict(rows.tuples().all())


async def similar_context_for_prompt(
    db: AsyncSession, settings: EmbeddingSettings, incident: Incident
) -> list[SimilarContext]:
    """Same-org similar incidents scored above the prompt threshold. Never raises."""
    try:
        # A SAVEPOINT keeps a database error here from aborting the caller's transaction.
        async with db.begin_nested():
            matches = await find_similar_for_incident(
                db, settings, incident, min_score=settings.prompt_min_score
            )
            resolved = [
                m.incident for m in matches if m.incident.incident_status is IncidentStatus.RESOLVED
            ]
            postmortems = await _latest_postmortems(db, resolved)
            contexts = []
            for m in matches:
                inc = m.incident
                markdown = postmortems.get(inc.id)
                contexts.append(
                    SimilarContext(
                        title=inc.title,
                        severity=inc.severity.value,
                        status=inc.incident_status.value,
                        created_at=inc.created_at,
                        resolved_at=inc.resolved_at,
                        postmortem_excerpt=(
                            postmortem_excerpt(markdown) if markdown is not None else None
                        ),
                    )
                )
            return contexts
    except SimilarityNotIndexedError:
        # Not indexed yet: go without context. The panel's own request queues the job.
        logger.info("similarity.prompt_context_skipped", incident_id=str(incident.id))
        return []
    except Exception as exc:
        logger.warning(
            "similarity.prompt_context_failed",
            incident_id=str(incident.id),
            error_type=type(exc).__name__,
        )
        return []
