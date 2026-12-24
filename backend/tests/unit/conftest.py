"""Fixtures and helpers shared by the unit tests."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr

from app.core.config import PostgresSettings, RedisSettings, SecuritySettings, Settings
from app.modules.similarity.runtime import set_runtime

STRONG_SECRET = "q7Zk2mXv9LpR4tWb8NcY"  # noqa: S105  (20 chars, enough for the datastore passwords)
STRONG_JWT_SECRET = "j" * 40


def prod_settings(**overrides: Any) -> Settings:
    """`Settings` for app_env=prod with every secret strong, minus whatever `overrides` replace."""
    fields: dict[str, Any] = {
        "app_env": "prod",
        "security": SecuritySettings(jwt_secret=SecretStr(STRONG_JWT_SECRET)),
        "postgres": PostgresSettings(password=SecretStr(STRONG_SECRET)),
        "redis": RedisSettings(password=SecretStr(STRONG_SECRET)),
    }
    return Settings(**{**fields, **overrides})


@pytest.fixture(autouse=True)
def _reset_runtime() -> Iterator[None]:
    """The process-wide runtime must not leak between tests."""
    set_runtime(None)
    yield
    set_runtime(None)
