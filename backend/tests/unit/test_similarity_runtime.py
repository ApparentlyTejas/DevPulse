import asyncio
import threading
import time

import pytest

from app.modules.similarity.models import EMBEDDING_DIM
from app.modules.similarity.runtime import (
    Embedder,
    Reranker,
    RuntimeState,
    SimilarityNotReadyError,
    SimilarityRuntime,
    get_runtime,
    set_runtime,
)
from tests.similarity_fakes import FakeEmbedder, FakeReranker, make_ready_runtime


def _loader(with_reranker: bool = True):  # type: ignore[no-untyped-def]
    def load() -> tuple[Embedder, Reranker | None]:
        return FakeEmbedder(), FakeReranker() if with_reranker else None

    return load


async def test_embed_before_ready_raises() -> None:
    rt = SimilarityRuntime(_loader())
    assert rt.state is RuntimeState.LOADING
    with pytest.raises(SimilarityNotReadyError):
        await rt.embed(["x"])
    rt.shutdown()


async def test_ready_after_loading_and_vector_dim() -> None:
    rt = await make_ready_runtime()
    assert rt.state is RuntimeState.READY
    vecs = await rt.embed(["hello world", "db slow"])
    assert len(vecs) == 2 and len(vecs[0]) == EMBEDDING_DIM
    rt.shutdown()


async def test_start_loading_is_idempotent() -> None:
    calls = 0

    def load() -> tuple[Embedder, Reranker | None]:
        nonlocal calls
        calls += 1
        return FakeEmbedder(), None

    rt = SimilarityRuntime(load)
    rt.start_loading()
    rt.start_loading()
    assert await rt.wait_ready(10.0)
    assert calls == 1
    rt.shutdown()


async def test_load_failure_sets_failed() -> None:
    def load() -> tuple[Embedder, Reranker | None]:
        raise RuntimeError("boom")

    rt = SimilarityRuntime(load)
    rt.start_loading()
    assert await rt.wait_ready(10.0) is False
    assert rt.state is RuntimeState.FAILED
    with pytest.raises(SimilarityNotReadyError):
        await rt.embed(["x"])
    rt.shutdown()


async def test_inference_runs_one_at_a_time() -> None:
    active = 0
    peak = 0
    lock = threading.Lock()

    class Slow:
        def embed(self, texts: list[str]) -> list[list[float]]:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with lock:
                active -= 1
            return [[0.0] for _ in texts]

    rt = SimilarityRuntime(lambda: (Slow(), None))
    rt.start_loading()
    assert await rt.wait_ready(10.0)
    await asyncio.gather(*(rt.embed(["a"]) for _ in range(5)))
    assert peak == 1
    rt.shutdown()


async def test_rerank_without_reranker_raises() -> None:
    rt = await make_ready_runtime(with_reranker=False)
    assert rt.has_reranker is False
    with pytest.raises(RuntimeError):
        await rt.rerank("q", ["d"])
    rt.shutdown()


async def test_fake_reranker_ranks_related_higher() -> None:
    rt = await make_ready_runtime()
    assert rt.has_reranker is True
    scores = await rt.rerank(
        "database pool exhausted", ["database pool timeout", "css button color"]
    )
    assert scores[0] > scores[1]
    assert all(0.0 <= s <= 1.0 for s in scores)
    rt.shutdown()


def test_get_set_runtime() -> None:
    assert get_runtime() is None
    rt = SimilarityRuntime(_loader())
    set_runtime(rt)
    assert get_runtime() is rt
    set_runtime(None)
    assert get_runtime() is None
    rt.shutdown()


def _patch_loader(monkeypatch: pytest.MonkeyPatch, verify_ok_after_download: bool) -> list[str]:
    from app.modules.similarity import fastembed_models as fm

    calls: list[str] = []
    downloaded: set[str] = set()

    def fake_download(name: str, cache_dir: str) -> None:
        calls.append("download")
        downloaded.add(name)

    def fake_verify(cache_dir: str, name: str, manifest: dict[str, dict[str, str]]) -> None:
        calls.append("verify")
        if name not in downloaded or not verify_ok_after_download:
            raise fm.ModelVerificationError("bad")

    class Stub:
        def __init__(self, *args: object, **kwargs: object) -> None:
            calls.append("construct")

    monkeypatch.setattr(fm, "download_embedder_files", fake_download)
    monkeypatch.setattr(fm, "download_reranker_files", fake_download)
    monkeypatch.setattr(fm, "verify_model_files", fake_verify)
    monkeypatch.setattr(fm, "load_manifest", lambda: {"e": {"f": "1"}, "r": {"f": "1"}})
    monkeypatch.setattr(fm, "FastembedEmbedder", Stub)
    monkeypatch.setattr(fm, "FastembedReranker", Stub)
    return calls


async def test_missing_files_are_downloaded_verified_then_constructed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import EmbeddingSettings
    from app.modules.similarity.runtime import build_fastembed_runtime

    calls = _patch_loader(monkeypatch, verify_ok_after_download=True)
    rt = build_fastembed_runtime(EmbeddingSettings(embed_model="e", rerank_model="r"))
    rt.start_loading()
    assert await rt.wait_ready(5)
    one_model = ["verify", "download", "verify", "construct"]
    assert calls == one_model + one_model
    rt.shutdown()


async def test_verify_failure_after_download_fails_and_never_constructs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import EmbeddingSettings
    from app.modules.similarity.runtime import RuntimeState, build_fastembed_runtime

    calls = _patch_loader(monkeypatch, verify_ok_after_download=False)
    rt = build_fastembed_runtime(EmbeddingSettings(embed_model="e", rerank_model="r"))
    rt.start_loading()
    assert not await rt.wait_ready(5)
    assert rt.state is RuntimeState.FAILED
    assert calls == ["verify", "download", "verify"]
    rt.shutdown()
