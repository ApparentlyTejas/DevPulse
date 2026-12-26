"""In production the Redis and Postgres passwords must be real, and errors must not echo them."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import PostgresSettings, RedisSettings, Settings
from tests.unit.conftest import STRONG_SECRET as STRONG
from tests.unit.conftest import prod_settings


def _prod(*, redis: str | None = None, pg: str = STRONG) -> Settings:
    return prod_settings(
        postgres=PostgresSettings(password=pg),  # type: ignore[arg-type]
        redis=RedisSettings(password=redis or None),  # type: ignore[arg-type]
    )


def test_prod_with_strong_values_passes() -> None:
    _prod(redis=STRONG)


@pytest.mark.parametrize("bad", [None, "", "devpulse", "change-me", "short-16", "x" * 15])
def test_prod_rejects_bad_redis_password(bad: str | None) -> None:
    with pytest.raises(ValidationError, match="REDIS_PASSWORD") as info:
        _prod(redis=bad)
    if bad:
        assert bad not in str(info.value)


@pytest.mark.parametrize("bad", ["", "devpulse", "change-me", "x" * 15])
def test_prod_rejects_bad_postgres_password(bad: str) -> None:
    with pytest.raises(ValidationError, match="POSTGRES_PASSWORD") as info:
        _prod(redis=STRONG, pg=bad)
    assert bad not in str(info.value) or bad == ""


def test_dev_allows_no_redis_password_and_default_postgres_password() -> None:
    settings = Settings(app_env="dev", redis=RedisSettings(password=None))
    assert settings.redis.password is None
    Settings(app_env="local")
