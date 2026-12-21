from app.modules.similarity.text import (
    EMBED_INSTRUCTION,
    MAX_TEXT_CHARS,
    content_hash,
    embedding_text,
)


def test_title_only_when_no_description() -> None:
    assert embedding_text("DB slow", None) == EMBED_INSTRUCTION + "DB slow"


def test_joins_title_and_description() -> None:
    assert embedding_text("DB slow", "pool") == EMBED_INSTRUCTION + "DB slow\n\npool"


def test_starts_with_the_task_instruction() -> None:
    assert EMBED_INSTRUCTION == (
        "Instruct: Given an incident report, retrieve incident reports "
        "caused by the same underlying problem\nQuery: "
    )
    assert embedding_text("t", "d").startswith(EMBED_INSTRUCTION)


def test_truncation_applies_to_the_body_not_the_prefix() -> None:
    text = embedding_text("t", "x" * 5000)
    assert text.startswith(EMBED_INSTRUCTION)
    assert len(text) == len(EMBED_INSTRUCTION) + MAX_TEXT_CHARS


def test_content_hash_varies() -> None:
    assert content_hash("a", "x") != content_hash("b", "x")
    assert content_hash("a", "x") != content_hash("a", "y")
    assert content_hash("a", "x") == content_hash("a", "x")


def test_changing_the_body_changes_the_hash() -> None:
    a = content_hash("m", embedding_text("DB slow", "pool"))
    b = content_hash("m", embedding_text("DB slow", "pool exhausted"))
    assert a != b
