"""Deterministic stand-ins for the fastembed models. Tests never load real models."""

from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import EmbeddingSettings
from app.modules.similarity.indexing import index_incident
from app.modules.similarity.models import EMBEDDING_DIM
from app.modules.similarity.runtime import RuntimeState, SimilarityRuntime
from app.modules.similarity.text import EMBED_INSTRUCTION

_WORD = re.compile(r"\w+")


def _bucket(word: str) -> int:
    digest = hashlib.sha256(word.encode()).digest()
    return int.from_bytes(digest[:4], "big") % EMBEDDING_DIM


class FakeEmbedder:
    """Hashed bag of lowercase words, L2-normalized. Stable across processes.

    The task instruction is stripped first: every text carries it, and its shared
    words would otherwise push all fake cosines toward 1.
    """

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for text in texts:
            text = text.removeprefix(EMBED_INSTRUCTION)
            vec = [0.0] * EMBEDDING_DIM
            for word in _WORD.findall(text.lower()):
                vec[_bucket(word)] += 1.0
            norm = math.sqrt(sum(v * v for v in vec))
            out.append([v / norm for v in vec] if norm else vec)
        return out


async def make_ready_runtime() -> SimilarityRuntime:
    runtime = SimilarityRuntime(FakeEmbedder)
    runtime.start_loading()
    assert await runtime.wait_ready(10.0)
    return runtime


class InlineJobQueue:
    """Runs the index job in the request's own task, so tests see the row right away."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._settings = EmbeddingSettings(enabled=True)

    async def enqueue_index(self, incident_id: UUID, version: int | None = None) -> None:
        await index_incident(self._session_factory, self._settings, incident_id)


class RecordingJobQueue:
    """Records enqueue calls and does nothing else, like a queue whose worker is busy."""

    def __init__(self) -> None:
        self.calls: list[tuple[UUID, int | None]] = []

    async def enqueue_index(self, incident_id: UUID, version: int | None = None) -> None:
        self.calls.append((incident_id, version))


class FakeRuntime:
    """Stands in for `SimilarityRuntime` where a test only needs its lifecycle."""

    def __init__(self, ready: bool = True) -> None:
        self.ready = ready
        self.started = False
        self.down = False
        self.timeout: float | None = None
        self.state = RuntimeState.READY if ready else RuntimeState.FAILED

    def start_loading(self) -> None:
        self.started = True

    async def wait_ready(self, timeout: float) -> bool:  # noqa: ASYNC109
        self.timeout = timeout
        return self.ready

    def shutdown(self) -> None:
        self.down = True


class FakeEngine:
    def __init__(self) -> None:
        self.disposed = False

    async def dispose(self) -> None:
        self.disposed = True


def make_snapshot(
    cache: Path, name: str, files: dict[str, bytes], *, revision: str = "rev1"
) -> Path:
    """Lay out `files` as an HF cache snapshot for model `name`; returns the snapshot dir."""
    root = cache / ("models--" + name.replace("/", "--"))
    snap = root / "snapshots" / revision
    for rel, data in files.items():
        path = snap / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (root / "refs").mkdir(exist_ok=True)
    (root / "refs" / "main").write_text(revision)
    return snap
