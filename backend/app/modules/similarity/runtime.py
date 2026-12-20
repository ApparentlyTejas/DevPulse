"""Process-wide model runtime.

Models load and run on one single-thread executor, so inference is serialized
and never blocks the event loop. The runtime starts in LOADING and moves to
READY or FAILED exactly once. A failure (including model file verification
failure) is final: the runtime fails closed and callers get
`SimilarityNotReadyError`.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from threading import Event, Lock
from typing import TYPE_CHECKING, Protocol

from app.core.logging import get_logger

if TYPE_CHECKING:
    from app.core.config import EmbeddingSettings

logger = get_logger(__name__)


class Embedder(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]: ...


class Reranker(Protocol):
    def score(self, query: str, documents: list[str]) -> list[float]:
        """Relevance in [0, 1] for each document, same order."""
        ...


class RuntimeState(StrEnum):
    LOADING = "loading"
    READY = "ready"
    FAILED = "failed"


class SimilarityNotReadyError(RuntimeError):
    """Raised when inference is requested before the models are READY."""


class SimilarityRuntime:
    def __init__(self, load_models: Callable[[], tuple[Embedder, Reranker | None]]) -> None:
        self._load_models = load_models
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="similarity")
        self._lock = Lock()
        self._state = RuntimeState.LOADING
        self._started = False
        self._settled = Event()
        self._embedder: Embedder | None = None
        self._reranker: Reranker | None = None

    @property
    def state(self) -> RuntimeState:
        return self._state

    @property
    def has_reranker(self) -> bool:
        return self._reranker is not None

    def start_loading(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        self._executor.submit(self._load)

    def _load(self) -> None:
        try:
            self._load_inner()
        finally:
            self._settled.set()

    def _load_inner(self) -> None:
        start = time.perf_counter()
        try:
            embedder, reranker = self._load_models()
        except Exception as exc:
            self._state = RuntimeState.FAILED
            logger.error(
                "similarity.models",
                state=RuntimeState.FAILED.value,
                load_ms=int((time.perf_counter() - start) * 1000),
                error=type(exc).__name__,
            )
            return
        self._embedder = embedder
        self._reranker = reranker
        self._state = RuntimeState.READY
        logger.info(
            "similarity.models",
            state=RuntimeState.READY.value,
            load_ms=int((time.perf_counter() - start) * 1000),
        )

    async def wait_ready(self, timeout: float) -> bool:  # noqa: ASYNC109
        await asyncio.to_thread(self._settled.wait, timeout)
        return self._state is RuntimeState.READY

    async def embed(self, texts: list[str]) -> list[list[float]]:
        embedder = self._embedder
        if self._state is not RuntimeState.READY or embedder is None:
            raise SimilarityNotReadyError("similarity models are not ready")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, embedder.embed, texts)

    async def rerank(self, query: str, documents: list[str]) -> list[float]:
        if self._state is not RuntimeState.READY:
            raise SimilarityNotReadyError("similarity models are not ready")
        reranker = self._reranker
        if reranker is None:
            raise RuntimeError("this runtime has no reranker")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, reranker.score, query, documents)

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)


_runtime: SimilarityRuntime | None = None


def get_runtime() -> SimilarityRuntime | None:
    return _runtime


def set_runtime(rt: SimilarityRuntime | None) -> None:
    """Install the process runtime. None means similarity is disabled."""
    global _runtime
    _runtime = rt


def build_fastembed_runtime(
    settings: EmbeddingSettings, *, with_reranker: bool = True
) -> SimilarityRuntime:
    from app.modules.similarity.fastembed_models import (
        FastembedEmbedder,
        FastembedReranker,
        download_embedder_files,
        download_reranker_files,
        ensure_verified,
        load_manifest,
    )

    def load() -> tuple[Embedder, Reranker | None]:
        manifest = load_manifest()
        ensure_verified(settings.cache_dir, settings.embed_model, manifest, download_embedder_files)
        embedder = FastembedEmbedder(settings.embed_model, settings.cache_dir)
        reranker: Reranker | None = None
        if with_reranker:
            ensure_verified(
                settings.cache_dir, settings.rerank_model, manifest, download_reranker_files
            )
            reranker = FastembedReranker(settings.rerank_model, settings.cache_dir)
        return embedder, reranker

    return SimilarityRuntime(load)
