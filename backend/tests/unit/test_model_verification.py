import hashlib
from pathlib import Path

import pytest

from app.modules.similarity import fastembed_models as fm
from app.modules.similarity.fastembed_models import (
    ModelVerificationError,
    hash_model_files,
    hf_repo_for,
    verify_model_files,
)
from app.modules.similarity.runtime import (
    Embedder,
    RuntimeState,
    SimilarityRuntime,
)

MODEL = "org/some-model"
FILES = {"onnx/model.onnx": b"weights", "tokenizer.json": b"{}"}


@pytest.fixture(autouse=True)
def _model_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        fm, "_supported_models", lambda: [{"model": MODEL, "sources": {"hf": "org/some-model"}}]
    )


def _layout(tmp_path: Path) -> None:
    snap = tmp_path / "models--org--some-model" / "snapshots" / "abc123"
    for rel, data in FILES.items():
        p = snap / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    (tmp_path / "models--org--some-model" / "files_metadata.json").write_text("{}")


def _manifest() -> dict[str, dict[str, str]]:
    return {MODEL: {rel: hashlib.sha256(d).hexdigest() for rel, d in FILES.items()}}


def test_hash_model_files_lists_snapshot_files(tmp_path: Path) -> None:
    _layout(tmp_path)
    assert hash_model_files(str(tmp_path), MODEL) == _manifest()[MODEL]


def test_verify_passes_on_matching_manifest(tmp_path: Path) -> None:
    _layout(tmp_path)
    verify_model_files(str(tmp_path), MODEL, _manifest())


def test_verify_fails_on_tampered_file(tmp_path: Path) -> None:
    _layout(tmp_path)
    snap = tmp_path / "models--org--some-model" / "snapshots" / "abc123"
    (snap / "onnx" / "model.onnx").write_bytes(b"evil")
    with pytest.raises(ModelVerificationError):
        verify_model_files(str(tmp_path), MODEL, _manifest())


def test_verify_fails_on_missing_file(tmp_path: Path) -> None:
    _layout(tmp_path)
    snap = tmp_path / "models--org--some-model" / "snapshots" / "abc123"
    (snap / "tokenizer.json").unlink()
    with pytest.raises(ModelVerificationError):
        verify_model_files(str(tmp_path), MODEL, _manifest())


def test_verify_fails_on_unexpected_extra_file(tmp_path: Path) -> None:
    _layout(tmp_path)
    snap = tmp_path / "models--org--some-model" / "snapshots" / "abc123"
    (snap / "planted.onnx").write_bytes(b"x")
    with pytest.raises(ModelVerificationError):
        verify_model_files(str(tmp_path), MODEL, _manifest())


def test_verify_fails_when_model_not_in_manifest(tmp_path: Path) -> None:
    _layout(tmp_path)
    with pytest.raises(ModelVerificationError):
        verify_model_files(str(tmp_path), MODEL, {})


async def test_runtime_fails_closed_on_verification_error() -> None:
    def load() -> Embedder:
        raise ModelVerificationError("tampered")

    rt = SimilarityRuntime(load)
    rt.start_loading()
    assert await rt.wait_ready(10.0) is False
    assert rt.state is RuntimeState.FAILED
    rt.shutdown()


def test_cache_dir_follows_the_hf_repo_not_the_model_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        fm,
        "_supported_models",
        lambda: [{"model": "vendor/model-Q", "sources": {"hf": "mirror/model-onnx"}}],
    )
    snap = tmp_path / "models--mirror--model-onnx" / "snapshots" / "rev"
    snap.mkdir(parents=True)
    (snap / "m.onnx").write_bytes(b"w")
    assert hf_repo_for("vendor/model-Q") == "mirror/model-onnx"
    assert set(hash_model_files(str(tmp_path), "vendor/model-Q")) == {"m.onnx"}


def test_unlisted_model_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(ModelVerificationError, match="not a model fastembed supports"):
        hf_repo_for("org/unknown")
    with pytest.raises(ModelVerificationError):
        hash_model_files(str(tmp_path), "org/unknown")


@pytest.mark.parametrize("sources", [{}, {"hf": None}, {"url": "https://x"}])
def test_model_without_hf_source_fails_closed(
    monkeypatch: pytest.MonkeyPatch, sources: dict[str, object]
) -> None:
    monkeypatch.setattr(fm, "_supported_models", lambda: [{"model": MODEL, "sources": sources}])
    with pytest.raises(ModelVerificationError, match="no Hugging Face source"):
        hf_repo_for(MODEL)


def test_the_configured_default_model_is_in_fastembeds_list() -> None:
    from fastembed import TextEmbedding

    from app.core.config import EmbeddingSettings

    listed = {m["model"]: m for m in TextEmbedding.list_supported_models()}
    assert listed[EmbeddingSettings().embed_model]["sources"]["hf"]
