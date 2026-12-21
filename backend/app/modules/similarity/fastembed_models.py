"""fastembed adapters and SHA-256 verification of model files.

fastembed (0.10.0) downloads ONNX models through huggingface_hub into the
HF cache layout under the configured `cache_dir`. The directory is named after
the Hugging Face repo fastembed fetches the model from, which can differ from
the model's own name (Qwen/Qwen3-Embedding-0.6B-Q comes from
Qdrant/Qwen3-Embedding-0.6B-onnx), so the repo is looked up in fastembed's
public model list rather than derived:

    <cache_dir>/models--<repo org>--<repo name>/
        refs/main                      (revision hash, when present)
        blobs/<sha>                    (content-addressed file bodies)
        snapshots/<revision>/<repo path>   (symlinks into blobs/, e.g.
                                            onnx/model.onnx, tokenizer.json)
        files_metadata.json            (fastembed's own size/hash metadata)

`hash_model_files` hashes every file under `snapshots/<revision>/` (following
symlinks), keyed by the repo-relative path with "/" separators. Only one
revision is hashed: the one named in `refs/main`, or the sole snapshot.
`blobs/`, `refs/` and fastembed's metadata file are not part of the model.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

_MANIFEST_PATH = Path(__file__).with_name("model_manifest.json")


class ModelVerificationError(RuntimeError):
    """Model files are absent from the manifest, missing, or differ from it."""


def _supported_models() -> list[dict[str, Any]]:
    from fastembed import TextEmbedding

    return list(TextEmbedding.list_supported_models())


def hf_repo_for(model_name: str) -> str:
    """The Hugging Face repo fastembed downloads `model_name` from. Fails closed."""
    for entry in _supported_models():
        if entry.get("model") == model_name:
            repo = (entry.get("sources") or {}).get("hf")
            if not repo:
                raise ModelVerificationError(
                    f"{model_name} has no Hugging Face source in fastembed"
                )
            return str(repo)
    raise ModelVerificationError(f"{model_name} is not a model fastembed supports")


def _model_dir(cache_dir: str, model_name: str) -> Path:
    return Path(cache_dir) / ("models--" + hf_repo_for(model_name).replace("/", "--"))


def _snapshot_dir(cache_dir: str, model_name: str) -> Path:
    root = _model_dir(cache_dir, model_name)
    snapshots = root / "snapshots"
    if not snapshots.is_dir():
        raise ModelVerificationError(f"no cached snapshot for {model_name}")
    ref = root / "refs" / "main"
    if ref.is_file():
        revision = ref.read_text().strip()
        if revision and (snapshots / revision).is_dir():
            return snapshots / revision
    revisions = [p for p in snapshots.iterdir() if p.is_dir()]
    if len(revisions) != 1:
        raise ModelVerificationError(f"cannot pick a snapshot revision for {model_name}")
    return revisions[0]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def hash_model_files(cache_dir: str, model_name: str) -> dict[str, str]:
    """Relative path to sha256 for every file of the model's cached snapshot."""
    snap = _snapshot_dir(cache_dir, model_name)
    return {
        p.relative_to(snap).as_posix(): _sha256(p) for p in sorted(snap.rglob("*")) if p.is_file()
    }


def verify_model_files(
    cache_dir: str, model_name: str, manifest: dict[str, dict[str, str]]
) -> None:
    """Exact check: the snapshot's file set and hashes must equal the manifest's."""
    expected = manifest.get(model_name)
    if not expected:
        raise ModelVerificationError(f"{model_name} is not in the model manifest")
    actual = hash_model_files(cache_dir, model_name)
    missing = sorted(set(expected) - set(actual))
    if missing:
        raise ModelVerificationError(f"{model_name}: missing file {missing[0]}")
    extra = sorted(set(actual) - set(expected))
    if extra:
        raise ModelVerificationError(f"{model_name}: unexpected file {extra[0]}")
    for rel, want in expected.items():
        if actual[rel] != want:
            raise ModelVerificationError(f"{model_name}: hash mismatch for {rel}")


def load_manifest() -> dict[str, dict[str, str]]:
    data: dict[str, dict[str, str]] = json.loads(_MANIFEST_PATH.read_text())
    return data


def write_manifest(manifest: dict[str, dict[str, str]]) -> None:
    _MANIFEST_PATH.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


def download_embedder_files(model_name: str, cache_dir: str) -> None:
    """Fetch the embedder's files into `cache_dir` without creating an ONNX session."""
    from fastembed import TextEmbedding

    TextEmbedding(model_name=model_name, cache_dir=cache_dir, lazy_load=True)


def ensure_verified(
    cache_dir: str,
    model_name: str,
    manifest: dict[str, dict[str, str]],
    download: Callable[[str, str], None],
) -> None:
    """Verify a model's files, downloading them first when absent or incomplete.

    Raises `ModelVerificationError` if the files still do not match the manifest
    afterwards. Nothing here creates an ONNX session, so unverified files are never loaded.
    """
    if not manifest.get(model_name):
        raise ModelVerificationError(f"{model_name} is not in the model manifest")
    try:
        verify_model_files(cache_dir, model_name, manifest)
        return
    except ModelVerificationError:
        pass
    download(model_name, cache_dir)
    verify_model_files(cache_dir, model_name, manifest)


class FastembedEmbedder:
    def __init__(self, model_name: str, cache_dir: str) -> None:
        from fastembed import TextEmbedding

        # The files were verified against the manifest just before this. local_files_only
        # means fastembed can never fall back to fetching (and loading) unverified ones.
        self._model: Any = TextEmbedding(
            model_name=model_name, cache_dir=cache_dir, local_files_only=True
        )

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[float(x) for x in vec] for vec in self._model.embed(texts)]
