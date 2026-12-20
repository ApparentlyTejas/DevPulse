"""Response schemas for similar-incident search."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.modules.incidents.models import IncidentSeverity, IncidentStatus


class SimilarIncidentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    severity: IncidentSeverity
    incident_status: IncidentStatus
    created_at: datetime
    resolved_at: datetime | None
    score: float
