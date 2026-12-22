"""Unit tests for optional OTel prompt-version trace context propagation."""

from __future__ import annotations

import asyncio
import json
import sys
import types
import uuid

import pytest

from fi.prompt import Prompt, PromptTemplate, PromptTraceContext
from fi.prompt._tracing import (
    GEN_AI_PROMPT_TEMPLATE_LABEL,
    GEN_AI_PROMPT_TEMPLATE_NAME,
    GEN_AI_PROMPT_TEMPLATE_VARIABLES,
    GEN_AI_PROMPT_TEMPLATE_VERSION,
)


class _FakeOtelContextModule(types.ModuleType):
    def __init__(self) -> None:
        super().__init__("opentelemetry.context")
        self._stack: list[dict[str, str]] = [{}]

    def get_current(self) -> dict[str, str]:
        return dict(self._stack[-1])

    def set_value(
        self, key: str, value: str, context: dict[str, str] | None = None
    ) -> dict[str, str]:
        base = dict(self._stack[-1] if context is None else context)
        base[key] = value
        return base

    def attach(self, context: dict[str, str]) -> int:
        token = len(self._stack)
        self._stack.append(dict(context))
        return token

    def detach(self, token: int) -> None:
        if 0 < token < len(self._stack):
            del self._stack[token:]

    def get_value(self, key: str) -> str | None:
        return self._stack[-1].get(key)


class _FakeSpan:
    def __init__(self, *, recording: bool = True) -> None:
        self._recording = recording
        self.attributes: dict[str, str] = {}

    def is_recording(self) -> bool:
        return self._recording

    def set_attribute(self, key: str, value: str) -> None:
        self.attributes[key] = value


class _FakeOtelTraceModule(types.ModuleType):
    def __init__(self, span: _FakeSpan | None) -> None:
        super().__init__("opentelemetry.trace")
        self._span = span

    def get_current_span(self) -> _FakeSpan | None:
        return self._span


def _make_prompt(*, version: str = "v3", label: str | None = "production") -> Prompt:
    tpl = PromptTemplate(
        id=uuid.uuid4(),
        name="support-reply",
        version=version,
        messages=[{"role": "user", "content": "Hello {{name}}"}],
    )
    prompt = Prompt(
        template=tpl,
        fi_api_key="test-key",
        fi_secret_key="test-secret",
    )
    prompt._resolved_label = label
    return prompt


def test_trace_context_propagates_and_cleans_up_without_leak(monkeypatch):
    fake_ctx = _FakeOtelContextModule()
    monkeypatch.setitem(sys.modules, "opentelemetry.context", fake_ctx)
    prompt = _make_prompt(version="v7", label="staging")

    with prompt.trace_context(variables={"name": "Ada"}) as yielded:
        assert yielded is prompt
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_NAME) == "support-reply"
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION) == "v7"
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_LABEL) == "staging"
        assert json.loads(
            fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VARIABLES) or "{}"
        ) == {"name": "Ada"}

    assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_NAME) is None
    assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION) is None
    assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_LABEL) is None
    assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VARIABLES) is None


def test_trace_context_detaches_on_exception_and_nested_scopes(monkeypatch):
    fake_ctx = _FakeOtelContextModule()
    monkeypatch.setitem(sys.modules, "opentelemetry.context", fake_ctx)
    outer = _make_prompt(version="v1", label="production")
    inner = _make_prompt(version="v2", label="canary")

    with outer.trace_context():
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION) == "v1"
        with pytest.raises(RuntimeError, match="boom"):
            with inner.trace_context(variables={"step": 2}):
                assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION) == "v2"
                assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_LABEL) == "canary"
                raise RuntimeError("boom")
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION) == "v1"
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_LABEL) == "production"
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VARIABLES) is None

    assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION) is None


def test_trace_context_async_and_decorator_paths(monkeypatch):
    fake_ctx = _FakeOtelContextModule()
    monkeypatch.setitem(sys.modules, "opentelemetry.context", fake_ctx)
    prompt = _make_prompt(version="v9", label="prod")

    @prompt.trace_context(variables={"mode": "sync"})
    def _sync_call() -> str | None:
        return fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION)

    assert _sync_call() == "v9"
    assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION) is None

    @PromptTraceContext(prompt, variables={"mode": "async"})
    async def _async_call() -> str | None:
        return fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION)

    async def _run() -> None:
        assert await _async_call() == "v9"
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION) is None
        async with prompt.trace_context(label="override"):
            assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_LABEL) == "override"
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_LABEL) is None

    asyncio.run(_run())


def test_compile_stamps_active_recording_span_and_skips_non_recording(monkeypatch):
    recording_span = _FakeSpan(recording=True)
    monkeypatch.setitem(
        sys.modules, "opentelemetry.trace", _FakeOtelTraceModule(recording_span)
    )
    prompt = _make_prompt(version="v4", label="production")

    messages = prompt.compile(name="Grace")
    assert messages == [{"role": "user", "content": "Hello Grace"}]
    assert recording_span.attributes[GEN_AI_PROMPT_TEMPLATE_NAME] == "support-reply"
    assert recording_span.attributes[GEN_AI_PROMPT_TEMPLATE_VERSION] == "v4"
    assert recording_span.attributes[GEN_AI_PROMPT_TEMPLATE_LABEL] == "production"
    assert GEN_AI_PROMPT_TEMPLATE_VARIABLES not in recording_span.attributes

    idle_span = _FakeSpan(recording=False)
    monkeypatch.setitem(
        sys.modules, "opentelemetry.trace", _FakeOtelTraceModule(idle_span)
    )
    prompt.compile(name="Alan")
    assert idle_span.attributes == {}


def test_uninstrumented_paths_are_clean_no_ops(monkeypatch):
    monkeypatch.setitem(sys.modules, "opentelemetry", None)
    monkeypatch.setitem(sys.modules, "opentelemetry.context", None)
    monkeypatch.setitem(sys.modules, "opentelemetry.trace", None)
    prompt = _make_prompt(version="v5", label="production")

    with prompt.trace_context(variables={"name": "Lin"}) as yielded:
        assert yielded is prompt
        messages = prompt.compile(name="Lin")

    assert messages == [{"role": "user", "content": "Hello Lin"}]


def test_compile_does_not_stamp_variables_on_plain_span(monkeypatch):
    plain_span = _FakeSpan(recording=True)
    monkeypatch.setitem(
        sys.modules, "opentelemetry.trace", _FakeOtelTraceModule(plain_span)
    )
    prompt = _make_prompt(version="v3", label="production")

    messages = prompt.compile(name="alice@example.com")
    assert messages == [{"role": "user", "content": "Hello alice@example.com"}]
    assert plain_span.attributes == {
        GEN_AI_PROMPT_TEMPLATE_NAME: "support-reply",
        GEN_AI_PROMPT_TEMPLATE_VERSION: "v3",
        GEN_AI_PROMPT_TEMPLATE_LABEL: "production",
    }
    assert GEN_AI_PROMPT_TEMPLATE_VARIABLES not in plain_span.attributes


def test_compile_and_trace_context_never_raise_on_unserializable_variables(monkeypatch):
    from fi.prompt._tracing import stamp_current_span

    recording_span = _FakeSpan(recording=True)
    monkeypatch.setitem(
        sys.modules, "opentelemetry.trace", _FakeOtelTraceModule(recording_span)
    )
    fake_ctx = _FakeOtelContextModule()
    monkeypatch.setitem(sys.modules, "opentelemetry.context", fake_ctx)
    prompt = _make_prompt(version="v6", label="production")

    mixed_keys = {1: "a", "b": 2}
    messages = prompt.compile(name=mixed_keys)
    assert messages == [{"role": "user", "content": f"Hello {mixed_keys}"}]
    assert GEN_AI_PROMPT_TEMPLATE_VARIABLES not in recording_span.attributes

    circular: dict[str, object] = {}
    circular["self"] = circular

    assert stamp_current_span(prompt.template, label="production", variables=mixed_keys)
    assert stamp_current_span(prompt.template, label="production", variables=circular)

    idle_span = _FakeSpan(recording=False)
    monkeypatch.setitem(
        sys.modules, "opentelemetry.trace", _FakeOtelTraceModule(idle_span)
    )
    assert not stamp_current_span(prompt.template, label="production", variables=circular)
    assert idle_span.attributes == {}

    with prompt.trace_context(variables=mixed_keys):
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION) == "v6"
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VARIABLES) is not None
    assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION) is None

    with prompt.trace_context(variables=circular):
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION) == "v6"
        assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VARIABLES) is None
    assert fake_ctx.get_value(GEN_AI_PROMPT_TEMPLATE_VERSION) is None
