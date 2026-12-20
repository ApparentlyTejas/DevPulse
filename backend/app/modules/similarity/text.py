"""Text helpers shared by indexing and retrieval."""

from __future__ import annotations

import hashlib

MAX_TEXT_CHARS = 2000


def embedding_text(title: str, description: str | None) -> str:
    """Title plus description, truncated to MAX_TEXT_CHARS."""
    text = f"{title}\n\n{description}" if description else title
    return text[:MAX_TEXT_CHARS]


def rerank_text(title: str, description: str | None, service_name: str | None) -> str:
    """Embedding text plus the current service name (not part of the embedding)."""
    base = embedding_text(title, description)
    return f"{base}\n\nService: {service_name}" if service_name else base


def content_hash(model: str, text: str) -> str:
    return hashlib.sha256(f"{model}\n{text}".encode()).hexdigest()
