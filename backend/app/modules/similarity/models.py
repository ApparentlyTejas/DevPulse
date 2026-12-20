"""SQLAlchemy model for incident embeddings.

One row per incident, holding the dense vector of its title + description.
`model` and `content_hash` let the indexer skip unchanged text and re-embed
when the configured model changes.
"""

from __future__ import annotations

from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

EMBEDDING_DIM = 1024


class IncidentEmbedding(Base, TimestampMixin):
    __tablename__ = "incident_embeddings"

    incident_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("incidents.id", ondelete="CASCADE"),
        primary_key=True,
    )
    org_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIM), nullable=False)
    model: Mapped[str] = mapped_column(String(200), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # The incident's version when the text was embedded. A write carrying an
    # older version never overwrites a newer one.
    source_version: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (Index("ix_incident_embeddings_org_id", "org_id"),)
