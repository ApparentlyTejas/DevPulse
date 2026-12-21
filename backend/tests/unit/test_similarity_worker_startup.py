"""The worker owns the model: it loads at startup and refuses to run without it."""

from __future__ import annotations

from typing import Any

import pytest
import structlog
from structlog.testing import capture_logs

from app.core.config import Settings
from app.modules.similarity.runtime import RuntimeState, get_runtime, set_runtime
from app.workers import settings as worker_settings


class _Runtime:
    def __init__(self, ready: bool) -> None:
        self.ready = ready
        self.started = False
        self.down = False
        self.state = RuntimeState.READY if ready else RuntimeState.FAILED

    def start_loading(self) -> None:
        self.started = True

    async def wait_ready(self, timeout: float) -> bool:  # noqa: ASYNC109
        self.timeout = timeout
        return self.ready

    def shutdown(self) -> None:
        self.down = True


class _Engine:
    def __init__(self) -> None:
        self.disposed = False

    async def dispose(self) -> None:
        self.disposed = True


@pytest.fixture(autouse=True)
def _reset_runtime() -> Any:
    set_runtime(None)
    yield
    set_runtime(None)


def _patch(monkeypatch: pytest.MonkeyPatch, runtime: _Runtime, *, enabled: bool = True) -> _Engine:
    settings = Settings()
    settings.embeddings.enabled = enabled
    engine = _Engine()
    monkeypatch.setattr(worker_settings, "get_settings", lambda: settings)
    monkeypatch.setattr(worker_settings, "create_engine", lambda s: engine)
    monkeypatch.setattr(worker_settings, "build_fastembed_runtime", lambda e: runtime)
    return engine


async def test_startup_waits_for_the_model_and_keeps_the_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _Runtime(ready=True)
    _patch(monkeypatch, runtime)
    ctx: dict[str, Any] = {}
    await worker_settings.startup(ctx)
    assert runtime.started
    assert get_runtime() is runtime
    assert runtime.timeout == Settings().embeddings.ready_wait_seconds


async def test_startup_raises_when_the_model_fails_so_the_process_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_settings, "logger", structlog.get_logger("test"))
    runtime = _Runtime(ready=False)
    engine = _patch(monkeypatch, runtime)
    with capture_logs() as logs, pytest.raises(RuntimeError, match="refusing to start"):
        await worker_settings.startup({})
    assert runtime.down
    assert engine.disposed
    assert get_runtime() is None
    (event,) = (e for e in logs if e["event"] == "similarity.model_failed")
    assert event["log_level"] == "error"
    assert "password" not in repr(event).lower()


async def test_startup_does_not_touch_the_model_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _Runtime(ready=False)
    _patch(monkeypatch, runtime, enabled=False)
    await worker_settings.startup({})
    assert not runtime.started
    assert get_runtime() is None
