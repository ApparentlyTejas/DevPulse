"""The worker owns the model: it loads at startup and refuses to run without it."""

from __future__ import annotations

from typing import Any

import pytest
import structlog
from structlog.testing import capture_logs

from app.core.config import Settings
from app.modules.similarity.runtime import get_runtime
from app.workers import settings as worker_settings
from tests.similarity_fakes import FakeEngine, FakeRuntime


def _patch(
    monkeypatch: pytest.MonkeyPatch, runtime: FakeRuntime, *, enabled: bool = True
) -> FakeEngine:
    settings = Settings()
    settings.embeddings.enabled = enabled
    engine = FakeEngine()
    monkeypatch.setattr(worker_settings, "get_settings", lambda: settings)
    monkeypatch.setattr(worker_settings, "create_engine", lambda s: engine)
    monkeypatch.setattr(worker_settings, "build_fastembed_runtime", lambda e: runtime)
    monkeypatch.setattr(worker_settings, "start_worker_metrics_server", lambda port: None)
    return engine


async def test_startup_waits_for_the_model_and_keeps_the_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = FakeRuntime(ready=True)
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
    runtime = FakeRuntime(ready=False)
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
    runtime = FakeRuntime(ready=False)
    _patch(monkeypatch, runtime, enabled=False)
    await worker_settings.startup({})
    assert not runtime.started
    assert get_runtime() is None
