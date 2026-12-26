"""Text helpers shared by indexing and retrieval."""

from __future__ import annotations

import hashlib

MAX_TEXT_CHARS = 2000
EMBED_INSTRUCTION = (
    "Instruct: Given an incident report, retrieve incident reports "
    "caused by the same underlying problem\nQuery: "
)


def embedding_text(title: str, description: str | None) -> str:
    """The task instruction followed by title and description (body capped at MAX_TEXT_CHARS)."""
    body = f"{title}\n\n{description}" if description else title
    return EMBED_INSTRUCTION + body[:MAX_TEXT_CHARS]


def content_hash(model: str, text: str) -> str:
    return hashlib.sha256(f"{model}\n{text}".encode()).hexdigest()
