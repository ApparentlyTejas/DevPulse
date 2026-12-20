from __future__ import annotations

from typing import Any

import pytest

from app.core.config import Settings
from app.main import create_app
from app.modules.similarity import runtime as runtime_mod
from app.modules.similarity.runtime import get_runtime, set_runtime


class FakeRuntime:
    def __init__(self) -> None:
        self.started = False
        self.shut_down = False

    def start_loading(self) -> None:
        self.started = True

    def shutdown(self) -> None:
        self.shut_down = True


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


async def test_lifespan_starts_runtime_and_queue_when_enabled(monkeypatch: Any) -> None:
    fake = FakeRuntime()
    pool = FakePool()
    built: list[bool] = []

    def fake_build(settings: Any, *, with_reranker: bool = True) -> FakeRuntime:
        built.append(with_reranker)
        return fake

    async def fake_create_pool(*args: Any, **kwargs: Any) -> FakePool:
        return pool

    monkeypatch.setattr("app.main.build_fastembed_runtime", fake_build)
    monkeypatch.setattr("app.main.create_pool", fake_create_pool)

    app = create_app(_settings(True))
    async with app.router.lifespan_context(app):
        assert get_runtime() is fake
        assert fake.started
        assert app.state.arq_pool is pool
    assert built == [True]
    assert get_runtime() is None
    assert fake.shut_down
    assert pool.closed


async def test_lifespan_survives_pool_failure(monkeypatch: Any) -> None:
    fake = FakeRuntime()

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("redis down")

    monkeypatch.setattr("app.main.build_fastembed_runtime", lambda *a, **k: fake)
    monkeypatch.setattr("app.main.create_pool", boom)

    app = create_app(_settings(True))
    async with app.router.lifespan_context(app):
        assert get_runtime() is fake
        assert getattr(app.state, "arq_pool", None) is None
    assert get_runtime() is None


async def test_lifespan_skips_everything_when_disabled(monkeypatch: Any) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("must not be called when disabled")

    monkeypatch.setattr("app.main.build_fastembed_runtime", fail)
    monkeypatch.setattr("app.main.create_pool", fail)

    app = create_app(_settings(False))
    async with app.router.lifespan_context(app):
        assert get_runtime() is None
        assert getattr(app.state, "arq_pool", None) is None
    assert runtime_mod.get_runtime() is None
