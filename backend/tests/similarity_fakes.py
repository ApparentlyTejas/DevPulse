"""Deterministic stand-ins for the fastembed models. Tests never load real models."""

from __future__ import annotations

import hashlib
import math
import re
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import EmbeddingSettings
from app.modules.similarity.indexing import index_incident
from app.modules.similarity.models import EMBEDDING_DIM
from app.modules.similarity.runtime import SimilarityRuntime

_WORD = re.compile(r"\w+")


def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


def _bucket(word: str) -> int:
    digest = hashlib.sha256(word.encode()).digest()
    return int.from_bytes(digest[:4], "big") % EMBEDDING_DIM


class FakeEmbedder:
    """Hashed bag of lowercase words, L2-normalized. Stable across processes."""

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for text in texts:
            vec = [0.0] * EMBEDDING_DIM
            for word in _WORD.findall(text.lower()):
                vec[_bucket(word)] += 1.0
            norm = math.sqrt(sum(v * v for v in vec))
            out.append([v / norm for v in vec] if norm else vec)
        return out


class FakeReranker:
    """Jaccard overlap of lowercase word sets, already in [0, 1]."""

    def score(self, query: str, documents: list[str]) -> list[float]:
        q = _words(query)
        scores: list[float] = []
        for doc in documents:
            d = _words(doc)
            union = q | d
            scores.append(len(q & d) / len(union) if union else 0.0)
        return scores


async def make_ready_runtime(*, with_reranker: bool = True) -> SimilarityRuntime:
    runtime = SimilarityRuntime(lambda: (FakeEmbedder(), FakeReranker() if with_reranker else None))
    runtime.start_loading()
    assert await runtime.wait_ready(10.0)
    return runtime


class InlineJobQueue:
    """Runs the index job in the request's own task, so tests see the row right away."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._settings = EmbeddingSettings(enabled=True)

    async def enqueue_index(self, incident_id: UUID) -> None:
        await index_incident(self._session_factory, self._settings, incident_id)
