from app.modules.similarity.text import (
    MAX_TEXT_CHARS,
    content_hash,
    embedding_text,
    rerank_text,
)


def test_title_only_when_no_description() -> None:
    assert embedding_text("DB slow", None) == "DB slow"


def test_joins_title_and_description() -> None:
    assert embedding_text("DB slow", "pool") == "DB slow\n\npool"


def test_truncates_to_max_chars() -> None:
    assert len(embedding_text("t", "x" * 5000)) == MAX_TEXT_CHARS


def test_rerank_text_includes_service() -> None:
    assert "Service: payments" in rerank_text("DB slow", None, "payments")


def test_rerank_text_without_service() -> None:
    assert "Service" not in rerank_text("DB slow", "pool", None)
    assert len(rerank_text("t", "x" * 5000, "svc")) <= MAX_TEXT_CHARS + 100


def test_content_hash_varies() -> None:
    assert content_hash("a", "x") != content_hash("b", "x")
    assert content_hash("a", "x") != content_hash("a", "y")
    assert content_hash("a", "x") == content_hash("a", "x")
