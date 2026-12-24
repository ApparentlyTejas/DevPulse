from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.modules.similarity import cli
from app.modules.similarity import fastembed_models as fm
from app.modules.similarity.indexing import ReconcileResult
from tests.similarity_fakes import FakeEngine, FakeRuntime, make_snapshot

EMBED = "org/embed"
_ENTRY = {"model": EMBED, "sources": {"hf": EMBED}}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: Any) -> Path:
    cache = tmp_path / "cache"
    make_snapshot(cache, EMBED, {"model.onnx": b"embed-bytes"})
    manifest = tmp_path / "model_manifest.json"
    manifest.write_text("{}")
    monkeypatch.setattr(fm, "_MANIFEST_PATH", manifest)
    monkeypatch.setattr(fm, "_supported_models", lambda: [_ENTRY])
    monkeypatch.setenv("EMBEDDINGS_CACHE_DIR", str(cache))
    monkeypatch.setenv("EMBEDDINGS_EMBED_MODEL", EMBED)

    monkeypatch.setattr(cli, "download_embedder_files", lambda *a: None)
    return manifest


def test_download_with_manifest_flag_writes_hashes(env: Path) -> None:
    assert cli.download_models_main(["--write-manifest"]) == 0
    written = json.loads(env.read_text())
    assert set(written) == {EMBED}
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


def _patch_reindex(monkeypatch: Any, rt: FakeRuntime, results: list[ReconcileResult]) -> list[int]:
    calls: list[int] = []
    queue = list(results)

    async def fake_reconcile(*args: Any, **kwargs: Any) -> ReconcileResult:
        calls.append(1)
        return queue.pop(0)

    monkeypatch.setattr(cli, "build_fastembed_runtime", lambda *a, **k: rt)
    monkeypatch.setattr(cli, "reconcile", fake_reconcile)
    monkeypatch.setattr(cli, "create_engine", lambda s: FakeEngine())
    return calls


def test_reindex_loops_until_nothing_found(monkeypatch: Any, capsys: Any) -> None:
    rt = FakeRuntime()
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
    rt = FakeRuntime(ready=False)
    calls = _patch_reindex(monkeypatch, rt, [])
    assert cli.reindex_main([]) == 1
    assert calls == []
    assert "not ready" in capsys.readouterr().err
    assert rt.down


def test_reindex_stops_when_pass_writes_nothing(monkeypatch: Any, capsys: Any) -> None:
    rt = FakeRuntime()
    calls = _patch_reindex(monkeypatch, rt, [ReconcileResult(3, 1), ReconcileResult(2, 0)])
    assert cli.reindex_main([]) == 1
    assert len(calls) == 2
    assert "2" in capsys.readouterr().err
