"""Unit tests for `app/db/engine.py`'s async engine factory.

`create_async_engine` is lazy — building the engine never opens a real
connection — so these can run as pure unit tests without testcontainers,
asserting the pool/echo configuration that `create_engine` is responsible
for wiring up correctly.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.db.engine import create_engine
from tests.unit.conftest import prod_settings


def _settings(**overrides: object) -> Settings:
    return Settings(**overrides)  # type: ignore[arg-type]


def test_create_engine_returns_async_engine() -> None:
    engine = create_engine(_settings())
    assert isinstance(engine, AsyncEngine)


def test_create_engine_pool_settings() -> None:
    engine = create_engine(_settings())

    assert engine.sync_engine.pool.size() == 5
    assert engine.sync_engine.pool._max_overflow == 10
    assert engine.sync_engine.pool._pre_ping is True
    assert engine.sync_engine.pool._recycle == 1800


def test_create_engine_echo_disabled_when_not_debug() -> None:
    engine = create_engine(prod_settings(app_debug=True))
    # echo only turns on when BOTH app_env == "local" AND app_debug.
    assert engine.sync_engine.echo is False


def test_create_engine_echo_enabled_in_local_debug() -> None:
    engine = create_engine(_settings(app_env="local", app_debug=True))
    assert engine.sync_engine.echo is True


def test_create_engine_uses_postgres_settings_dsn() -> None:
    settings = _settings()
    settings.postgres.host = "custom-host"
    settings.postgres.port = 6543
    settings.postgres.db = "custom_db"

    engine = create_engine(settings)

    assert engine.url.host == "custom-host"
    assert engine.url.port == 6543
    assert engine.url.database == "custom_db"


def test_create_engine_hides_sql_parameters_unless_debug() -> None:
    assert create_engine(_settings()).sync_engine.hide_parameters is True
    assert create_engine(_settings(app_debug=True)).sync_engine.hide_parameters is False


def test_db_error_text_has_no_parameter_values() -> None:
    from sqlalchemy.exc import DBAPIError

    engine = create_engine(_settings())
    err = DBAPIError.instance(
        "INSERT INTO users (email, password_hash) VALUES ($1, $2)",
        ("victim@example.com", "$argon2id$secret"),
        Exception("duplicate key"),
        Exception,
        hide_parameters=engine.sync_engine.hide_parameters,
    )
    assert "victim@example.com" not in str(err)
    assert "argon2id" not in str(err)
