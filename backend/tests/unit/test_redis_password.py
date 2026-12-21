"""The Redis password is optional, kept out of the URL, and passed to both clients."""

from __future__ import annotations

import pytest

from app.core.config import RedisSettings, Settings
from app.db.redis import create_redis
from app.workers.queue import arq_redis_settings


def test_password_defaults_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_PASSWORD", raising=False)
    assert RedisSettings().password is None


def test_empty_password_counts_as_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REDIS_PASSWORD", "")
    assert RedisSettings().password is None


def test_password_is_secret_and_not_in_url_or_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REDIS_PASSWORD", "s3cret-value")
    redis = RedisSettings()
    assert redis.password is not None
    assert redis.password.get_secret_value() == "s3cret-value"
    assert "s3cret-value" not in redis.url
    assert "s3cret-value" not in repr(redis)
    assert "s3cret-value" not in redis.model_dump_json()


def test_arq_settings_carry_the_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REDIS_PASSWORD", "s3cret-value")
    arq = arq_redis_settings(Settings(), conn_retries=0)
    assert arq.password == "s3cret-value"


def test_arq_settings_without_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_PASSWORD", raising=False)
    assert arq_redis_settings(Settings(), conn_retries=0).password is None


def test_client_uses_the_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REDIS_PASSWORD", "s3cret-value")
    client = create_redis(Settings())
    assert client.connection_pool.connection_kwargs["password"] == "s3cret-value"
