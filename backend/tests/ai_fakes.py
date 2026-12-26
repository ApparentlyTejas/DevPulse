"""Fakes for the Claude client, patched in at `app.modules.ai.service.get_claude_client`."""

from __future__ import annotations

from typing import Any

import pytest

from app.modules.ai import service as ai_service


class FakeToolBlock:
    def __init__(self, input_: dict[str, Any]) -> None:
        self.type = "tool_use"
        self.name = "submit_triage"
        self.input = input_


class FakeTextBlock:
    def __init__(self, text: str) -> None:
        self.type = "text"
        self.text = text


class FakeMessage:
    def __init__(self, content: list[Any]) -> None:
        self.content = content


class FakeMessages:
    """Returns (or raises) the canned response, optionally recording each prompt in `sink`."""

    def __init__(self, response: FakeMessage | Exception, sink: list[str] | None = None) -> None:
        self._response = response
        self._sink = sink

    async def create(self, **kwargs: Any) -> FakeMessage:
        if self._sink is not None:
            self._sink.append(kwargs["messages"][0]["content"])
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


class FakeClient:
    def __init__(self, response: FakeMessage | Exception, sink: list[str] | None = None) -> None:
        self.messages = FakeMessages(response, sink)


def patch_claude(
    monkeypatch: pytest.MonkeyPatch,
    response: FakeMessage | Exception,
    sink: list[str] | None = None,
) -> None:
    monkeypatch.setattr(
        ai_service, "get_claude_client", lambda _settings: FakeClient(response, sink)
    )
