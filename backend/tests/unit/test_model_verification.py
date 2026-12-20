import hashlib
from pathlib import Path

import pytest

from app.modules.similarity.fastembed_models import (
    ModelVerificationError,
    hash_model_files,
    verify_model_files,
)
from app.modules.similarity.runtime import (
    Embedder,
    Reranker,
    RuntimeState,
    SimilarityRuntime,
)

MODEL = "org/some-model"
FILES = {"onnx/model.onnx": b"weights", "tokenizer.json": b"{}"}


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
    def load() -> tuple[Embedder, Reranker | None]:
        raise ModelVerificationError("tampered")

    rt = SimilarityRuntime(load)
    rt.start_loading()
    assert await rt.wait_ready(10.0) is False
    assert rt.state is RuntimeState.FAILED
    rt.shutdown()
