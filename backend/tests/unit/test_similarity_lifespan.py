from __future__ import annotations

from typing import Any

import pytest

from app.core.config import Settings
from app.main import create_app
from app.modules.similarity.runtime import get_runtime, set_runtime


class FakePool:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_runtime() -> Any:
    set_runtime(None)
    yield
    set_runtime(None)


def _settings(enabled: bool) -> Settings:
    s = Settings()
    s.embeddings.enabled = enabled
    return s


async def test_lifespan_creates_the_queue_pool_but_never_a_runtime(monkeypatch: Any) -> None:
    pool = FakePool()

    async def fake_create_pool(*args: Any, **kwargs: Any) -> FakePool:
        return pool

    def no_runtime(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the API must not build a similarity runtime")

    monkeypatch.setattr("app.main.create_pool", fake_create_pool)
    # Guards against the plumbing coming back: the API module must not even import it.
    monkeypatch.setattr(
        "app.modules.similarity.runtime.build_fastembed_runtime", no_runtime, raising=True
    )

    app = create_app(_settings(True))
    async with app.router.lifespan_context(app):
        assert app.state.arq_pool is pool
        assert get_runtime() is None
    assert pool.closed
    assert not hasattr(__import__("app.main", fromlist=["x"]), "build_fastembed_runtime")


async def test_lifespan_survives_pool_failure(monkeypatch: Any) -> None:
    async def boom(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("redis down")

    monkeypatch.setattr("app.main.create_pool", boom)

    app = create_app(_settings(True))
    async with app.router.lifespan_context(app):
        assert get_runtime() is None
        assert getattr(app.state, "arq_pool", None) is None


async def test_lifespan_skips_the_pool_when_disabled(monkeypatch: Any) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("must not be called when disabled")

    monkeypatch.setattr("app.main.create_pool", fail)

    app = create_app(_settings(False))
    async with app.router.lifespan_context(app):
        assert get_runtime() is None
        assert getattr(app.state, "arq_pool", None) is None
