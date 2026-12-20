"""Reciprocal Rank Fusion."""

from __future__ import annotations

from uuid import uuid4

from app.modules.similarity.retrieval import fuse_rrf


def test_rrf_rewards_items_in_both_lists() -> None:
    a, b, c = uuid4(), uuid4(), uuid4()
    # b is 2nd in both lists; a and c are each 1st in only one.
    fused = fuse_rrf([[a, b], [c, b]], limit=3)
    assert fused[0] == b


def test_rrf_respects_limit_and_dedupes() -> None:
    ids = [uuid4() for _ in range(5)]
    fused = fuse_rrf([ids, list(reversed(ids))], limit=3)
    assert len(fused) == 3
    assert len(set(fused)) == 3
    assert len(fuse_rrf([ids, ids], limit=10)) == 5


def test_rrf_handles_empty_lists() -> None:
    assert fuse_rrf([[], []], limit=5) == []
