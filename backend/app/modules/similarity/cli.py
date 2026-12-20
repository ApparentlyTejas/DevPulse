"""Operator commands: fetch and verify model files, and reindex embeddings."""

from __future__ import annotations

import argparse
import asyncio
import sys

from app.core.config import EmbeddingSettings, get_settings
from app.db.engine import create_engine
from app.db.session import build_sessionmaker
from app.modules.similarity.fastembed_models import (
    ModelVerificationError,
    download_embedder_files,
    download_reranker_files,
    hash_model_files,
    load_manifest,
    verify_model_files,
    write_manifest,
)
from app.modules.similarity.indexing import reconcile
from app.modules.similarity.runtime import build_fastembed_runtime


def download_models_main(argv: list[str] | None = None) -> int:
    """Download both models into `cache_dir`, then write or verify the manifest."""
    parser = argparse.ArgumentParser(prog="devpulse-download-models")
    parser.add_argument(
        "--write-manifest",
        action="store_true",
        help="record the downloaded files' SHA-256 hashes in model_manifest.json",
    )
    args = parser.parse_args(argv)

    settings = EmbeddingSettings()
    names = (settings.embed_model, settings.rerank_model)
    download_embedder_files(settings.embed_model, settings.cache_dir)
    download_reranker_files(settings.rerank_model, settings.cache_dir)

    try:
        if args.write_manifest:
            manifest = {name: hash_model_files(settings.cache_dir, name) for name in names}
            write_manifest(manifest)
            for name in names:
                print(f"wrote {len(manifest[name])} files for {name}")
            return 0
        manifest = load_manifest()
        for name in names:
            verify_model_files(settings.cache_dir, name, manifest)
            print(f"verified {name}")
    except ModelVerificationError as exc:
        print(f"model verification failed: {exc}", file=sys.stderr)
        return 1
    return 0


async def _reindex() -> int:
    settings = get_settings()
    emb = settings.embeddings
    engine = create_engine(settings)
    session_factory = build_sessionmaker(engine)
    runtime = build_fastembed_runtime(emb, with_reranker=False)
    try:
        runtime.start_loading()
        if not await runtime.wait_ready(emb.ready_wait_seconds):
            print("similarity models are not ready; run devpulse-download-models", file=sys.stderr)
            return 1
        found_total = 0
        written_total = 0
        while True:
            result = await reconcile(session_factory, emb, runtime=runtime)
            if result.found == 0:
                break
            found_total += result.found
            written_total += result.written
            if result.written == 0:
                print(
                    f"stopped: {result.found} incidents could not be indexed "
                    f"({written_total} indexed before that)",
                    file=sys.stderr,
                )
                return 1
        print(f"indexed {written_total} of {found_total} stale incidents")
        return 0
    finally:
        runtime.shutdown()
        await engine.dispose()


def reindex_main(argv: list[str] | None = None) -> int:
    """Index every incident whose embedding is missing or stale."""
    argparse.ArgumentParser(prog="devpulse-reindex-embeddings").parse_args(argv)
    return asyncio.run(_reindex())
