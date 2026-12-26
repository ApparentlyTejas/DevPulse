"""Unit tests for EmbeddingSettings."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import EmbeddingSettings, Settings


def test_embedding_defaults() -> None:
    s = EmbeddingSettings()
    assert s.enabled is False
    assert s.embed_model == "Qwen/Qwen3-Embedding-0.6B-Q"
    assert (s.top_k, s.similar_rate_limit_per_minute) == (3, 60)
    assert (s.min_score, s.prompt_min_score) == (0.55, 0.65)
    assert s.reconcile_time_budget_seconds == 240


def test_prompt_threshold_must_not_be_below_panel_threshold() -> None:
    with pytest.raises(ValidationError):
        EmbeddingSettings(min_score=0.5, prompt_min_score=0.4)


@pytest.mark.parametrize("field", ["min_score", "prompt_min_score"])
@pytest.mark.parametrize("value", [-1.01, 1.01])
def test_scores_must_be_cosine_values(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        EmbeddingSettings(**{field: value})


@pytest.mark.parametrize("value", [0, -5])
def test_time_budget_must_be_positive(value: int) -> None:
    with pytest.raises(ValidationError):
        EmbeddingSettings(reconcile_time_budget_seconds=value)


def test_env_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDINGS_ENABLED", "true")
    assert EmbeddingSettings().enabled is True


def test_wired_into_settings() -> None:
    assert isinstance(Settings().embeddings, EmbeddingSettings)
