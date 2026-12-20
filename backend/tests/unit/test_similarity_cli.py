from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.modules.similarity import cli
from app.modules.similarity import fastembed_models as fm
from app.modules.similarity.indexing import ReconcileResult

EMBED = "org/embed"
RERANK = "org/rerank"


def _make_snapshot(cache: Path, name: str, content: bytes) -> None:
    root = cache / ("models--" + name.replace("/", "--"))
    snap = root / "snapshots" / "rev1"
    snap.mkdir(parents=True)
    (snap / "model.onnx").write_bytes(content)
    (root / "refs").mkdir()
    (root / "refs" / "main").write_text("rev1")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: Any) -> Path:
    cache = tmp_path / "cache"
    _make_snapshot(cache, EMBED, b"embed-bytes")
    _make_snapshot(cache, RERANK, b"rerank-bytes")
    manifest = tmp_path / "model_manifest.json"
    manifest.write_text("{}")
    monkeypatch.setattr(fm, "_MANIFEST_PATH", manifest)
    monkeypatch.setenv("EMBEDDINGS_CACHE_DIR", str(cache))
    monkeypatch.setenv("EMBEDDINGS_EMBED_MODEL", EMBED)
    monkeypatch.setenv("EMBEDDINGS_RERANK_MODEL", RERANK)

    monkeypatch.setattr(cli, "download_embedder_files", lambda *a: None)
    monkeypatch.setattr(cli, "download_reranker_files", lambda *a: None)
    return manifest


def test_download_with_manifest_flag_writes_hashes(env: Path) -> None:
    assert cli.download_models_main(["--write-manifest"]) == 0
    written = json.loads(env.read_text())
    assert set(written) == {EMBED, RERANK}
    assert list(written[EMBED]) == ["model.onnx"]
    assert len(written[EMBED]["model.onnx"]) == 64


def test_download_without_flag_verifies_ok_after_write(env: Path) -> None:
    cli.download_models_main(["--write-manifest"])
    assert cli.download_models_main([]) == 0


def test_download_without_manifest_flag_fails_on_mismatch(env: Path, capsys: Any) -> None:
    cli.download_models_main(["--write-manifest"])
    data = json.loads(env.read_text())
    data[EMBED]["model.onnx"] = "0" * 64
    env.write_text(json.dumps(data))
    assert cli.download_models_main([]) == 1
    assert "mismatch" in capsys.readouterr().err


def test_download_without_flag_fails_on_empty_manifest(env: Path) -> None:
    assert cli.download_models_main([]) == 1


class _Rt:
    def __init__(self, ready: bool = True) -> None:
        self.ready = ready
        self.started = False
        self.down = False

    def start_loading(self) -> None:
        self.started = True

    async def wait_ready(self, timeout: float) -> bool:  # noqa: ASYNC109
        return self.ready

    def shutdown(self) -> None:
        self.down = True


class _Engine:
    async def dispose(self) -> None:
        pass


def _patch_reindex(monkeypatch: Any, rt: _Rt, results: list[ReconcileResult]) -> list[int]:
    calls: list[int] = []
    queue = list(results)

    async def fake_reconcile(*args: Any, **kwargs: Any) -> ReconcileResult:
        calls.append(1)
        return queue.pop(0)

    monkeypatch.setattr(cli, "build_fastembed_runtime", lambda *a, **k: rt)
    monkeypatch.setattr(cli, "reconcile", fake_reconcile)
    monkeypatch.setattr(cli, "create_engine", lambda s: _Engine())
    return calls


def test_reindex_loops_until_nothing_found(monkeypatch: Any, capsys: Any) -> None:
    rt = _Rt()
    calls = _patch_reindex(
        monkeypatch,
        rt,
        [ReconcileResult(5, 5), ReconcileResult(2, 2), ReconcileResult(0, 0)],
    )
    assert cli.reindex_main([]) == 0
    assert len(calls) == 3
    assert rt.started and rt.down
    assert "7" in capsys.readouterr().out


def test_reindex_not_ready_exits_1(monkeypatch: Any, capsys: Any) -> None:
    rt = _Rt(ready=False)
    calls = _patch_reindex(monkeypatch, rt, [])
    assert cli.reindex_main([]) == 1
    assert calls == []
    assert "not ready" in capsys.readouterr().err
    assert rt.down


def test_reindex_stops_when_pass_writes_nothing(monkeypatch: Any, capsys: Any) -> None:
    rt = _Rt()
    calls = _patch_reindex(monkeypatch, rt, [ReconcileResult(3, 1), ReconcileResult(2, 0)])
    assert cli.reindex_main([]) == 1
    assert len(calls) == 2
    assert "2" in capsys.readouterr().err
