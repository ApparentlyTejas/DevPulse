"""Metric recording points. The registry is process-global, so tests assert deltas."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import anthropic
import httpx
import pytest
from prometheus_client import REGISTRY

from app.core.config import Settings
from app.modules.ai import service as ai_service
from app.modules.incidents.models import IncidentSeverity, IncidentStatus
from app.observability import metrics
from app.workers import settings as worker_settings
from tests.ai_fakes import FakeMessage, FakeTextBlock, FakeToolBlock, patch_claude
from tests.similarity_fakes import FakeEngine, FakeRuntime

_REQ = httpx.Request("POST", "http://test")


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


class _Incident:
    title = "t"
    description = "d"
    severity = IncidentSeverity.SEV2
    incident_status = IncidentStatus.OPEN


async def _triage() -> object:
    return await ai_service._call_claude(Settings(), _Incident(), None, [])  # type: ignore[arg-type]


async def _postmortem() -> object:
    return await ai_service._call_claude_text(Settings(), "prompt")


_OK_TRIAGE = FakeMessage([FakeToolBlock({"severity": "sev1"})])
_OK_TEXT = FakeMessage([FakeTextBlock("body")])


@pytest.mark.parametrize(
    ("kind", "call", "ok_response"),
    [("triage", _triage, _OK_TRIAGE), ("postmortem", _postmortem, _OK_TEXT)],
)
@pytest.mark.parametrize(
    ("failure", "outcome"),
    [
        (None, "ok"),
        (anthropic.APITimeoutError(request=_REQ), "timeout"),
        (
            anthropic.RateLimitError(
                "slow down", response=httpx.Response(429, request=_REQ), body=None
            ),
            "rate_limited",
        ),
        (anthropic.APIConnectionError(request=_REQ), "error"),
    ],
    ids=["ok", "timeout", "rate_limited", "error"],
)
async def test_ai_outcome_counted_once(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    call: Callable[[], Any],
    ok_response: FakeMessage,
    failure: Exception | None,
    outcome: str,
) -> None:
    patch_claude(monkeypatch, failure or ok_response)
    before = _sample("devpulse_ai_requests_total", kind=kind, outcome=outcome)
    before_n = _sample("devpulse_ai_request_duration_seconds_count", kind=kind)
    if failure is None:
        await call()
    else:
        with pytest.raises(ai_service.AITriageError):
            await call()
    after = _sample("devpulse_ai_requests_total", kind=kind, outcome=outcome)
    assert after - before == 1
    assert _sample("devpulse_ai_request_duration_seconds_count", kind=kind) - before_n == 1


@pytest.mark.parametrize(
    ("kind", "call", "empty"),
    [("triage", _triage, FakeMessage([])), ("postmortem", _postmortem, FakeMessage([]))],
)
async def test_ai_empty_response_counts_as_error(
    monkeypatch: pytest.MonkeyPatch, kind: str, call: Callable[[], Any], empty: FakeMessage
) -> None:
    patch_claude(monkeypatch, empty)
    before = _sample("devpulse_ai_requests_total", kind=kind, outcome="error")
    with pytest.raises(ai_service.AITriageError):
        await call()
    assert _sample("devpulse_ai_requests_total", kind=kind, outcome="error") - before == 1


# --- worker ------------------------------------------------------------------


@pytest.fixture
def clean_gauge() -> Iterator[None]:
    metrics.MODEL_READY.discard()
    yield
    metrics.MODEL_READY.discard()


def _patch_worker(
    monkeypatch: pytest.MonkeyPatch, runtime: FakeRuntime, *, enabled: bool
) -> list[str]:
    settings = Settings()
    settings.embeddings.enabled = enabled
    calls: list[str] = []
    monkeypatch.setattr(worker_settings, "get_settings", lambda: settings)
    monkeypatch.setattr(worker_settings, "create_engine", lambda s: FakeEngine())
    monkeypatch.setattr(worker_settings, "build_fastembed_runtime", lambda e: runtime)
    monkeypatch.setattr(
        worker_settings, "start_worker_metrics_server", lambda port: calls.append(f"server:{port}")
    )
    return calls


async def test_startup_starts_metrics_server_before_waiting_for_the_model(
    monkeypatch: pytest.MonkeyPatch, clean_gauge: None
) -> None:
    runtime = FakeRuntime(ready=True)
    calls = _patch_worker(monkeypatch, runtime, enabled=True)
    original = runtime.wait_ready

    async def wait_ready(timeout: float) -> bool:  # noqa: ASYNC109
        calls.append("wait_ready")
        return await original(timeout)

    monkeypatch.setattr(runtime, "wait_ready", wait_ready)
    await worker_settings.startup({})
    assert calls == [f"server:{Settings().observability.worker_metrics_port}", "wait_ready"]


async def test_model_ready_is_0_during_the_wait_and_1_after(
    monkeypatch: pytest.MonkeyPatch, clean_gauge: None
) -> None:
    runtime = FakeRuntime(ready=True)
    _patch_worker(monkeypatch, runtime, enabled=True)
    seen: list[float | None] = []
    original = runtime.wait_ready

    async def wait_ready(timeout: float) -> bool:  # noqa: ASYNC109
        seen.append(REGISTRY.get_sample_value("devpulse_worker_model_ready"))
        return await original(timeout)

    monkeypatch.setattr(runtime, "wait_ready", wait_ready)
    await worker_settings.startup({})
    assert seen == [0.0]
    assert REGISTRY.get_sample_value("devpulse_worker_model_ready") == 1.0


async def test_model_ready_has_no_sample_when_embeddings_are_disabled(
    monkeypatch: pytest.MonkeyPatch, clean_gauge: None
) -> None:
    _patch_worker(monkeypatch, FakeRuntime(ready=True), enabled=False)
    await worker_settings.startup({})
    assert REGISTRY.get_sample_value("devpulse_worker_model_ready") is None


async def test_model_ready_stays_0_when_the_model_fails(
    monkeypatch: pytest.MonkeyPatch, clean_gauge: None
) -> None:
    _patch_worker(monkeypatch, FakeRuntime(ready=False), enabled=True)
    with pytest.raises(RuntimeError):
        await worker_settings.startup({})
    assert REGISTRY.get_sample_value("devpulse_worker_model_ready") == 0.0


async def test_metrics_server_skipped_when_metrics_disabled(
    monkeypatch: pytest.MonkeyPatch, clean_gauge: None
) -> None:
    runtime = FakeRuntime(ready=True)
    calls = _patch_worker(monkeypatch, runtime, enabled=False)
    worker_settings.get_settings().observability.metrics_enabled = False  # type: ignore[attr-defined]
    await worker_settings.startup({})
    assert calls == []


def test_gauge_set_twice_does_not_raise_a_duplicate_registration(clean_gauge: None) -> None:
    metrics.MODEL_READY.set(0)
    metrics.MODEL_READY.set(1)
    assert REGISTRY.get_sample_value("devpulse_worker_model_ready") == 1.0
