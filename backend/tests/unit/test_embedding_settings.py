"""Unit tests for EmbeddingSettings."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import EmbeddingSettings, Settings


def test_embedding_defaults() -> None:
    s = EmbeddingSettings()
    assert s.enabled is False
    assert (s.embed_model, s.rerank_model) == (
        "mixedbread-ai/mxbai-embed-large-v1",
        "BAAI/bge-reranker-base",
    )
    assert (s.candidate_k, s.fused_k, s.top_k, s.similar_rate_limit_per_minute) == (
        20,
        30,
        3,
        60,
    )


def test_prompt_threshold_must_not_be_below_panel_threshold() -> None:
    with pytest.raises(ValidationError):
        EmbeddingSettings(min_rerank_score=0.5, prompt_min_rerank_score=0.4)


def test_env_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDINGS_ENABLED", "true")
    assert EmbeddingSettings().enabled is True


def test_wired_into_settings() -> None:
    assert isinstance(Settings().embeddings, EmbeddingSettings)
