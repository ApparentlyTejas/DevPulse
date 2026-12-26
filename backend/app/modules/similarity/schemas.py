"""Response schemas for similar-incident search."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.modules.incidents.models import IncidentSeverity, IncidentStatus
from app.modules.similarity.retrieval import SimilarMatch


class SimilarIncidentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    severity: IncidentSeverity
    incident_status: IncidentStatus
    created_at: datetime
    resolved_at: datetime | None
    score: float

    @classmethod
    def from_match(cls, m: SimilarMatch) -> SimilarIncidentOut:
        inc = m.incident
        return cls(
            id=inc.id,
            title=inc.title,
            severity=inc.severity,
            incident_status=inc.incident_status,
            created_at=inc.created_at,
            resolved_at=inc.resolved_at,
            score=m.score,
        )
