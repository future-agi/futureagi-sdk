"""The specific callback events: cache hit, fallback, guardrail warning and block, session start and end."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import pickle
from typing import Any

import httpx
import pytest
import respx

from fi.gateway import AsyncGateway, Gateway
from fi.gateway._exceptions import APIStatusError, GuardrailWarning, StreamError
from fi.gateway._header_contract import reset_warnings
from fi.gateway.callbacks import JSONLoggingCallbackHandler, LoggingCallback
from fi.gateway.callbacks.base import CallbackHandler
from fi.gateway.testing import RequestRecorder

BASE = "https://gw.test"
TEXT = "the answer"
CHAT = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "gpt-4o",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": TEXT}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
}
CHUNK = {
    "id": "c1",
    "object": "chat.completion.chunk",
    "created": 1,
    "model": "gpt-4o",
    "choices": [{"index": 0, "delta": {"role": "assistant", "content": TEXT}, "finish_reason": "stop"}],
}
BLOCKED = {"error": {"message": "Request blocked", "type": "guardrail_error", "code": "content_blocked"}}


class _Events(CallbackHandler):
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def __getattribute__(self, name: str) -> Any:
        if not name.startswith("on_"):
            return super().__getattribute__(name)
        return lambda *args: self.calls.append((name, args))

    def of(self, name: str) -> list[tuple[Any, ...]]:
        return [args for called, args in self.calls if called == name]


def _ask(gw: Any, how: str) -> Any:
    if how == "speech":  # an answer that is not JSON takes another path through the client
        return gw.audio.speech.create(model="gpt-4o-mini", input="hi", voice="alloy")
    if how == "completions":
        return gw.completions.create(model="gpt-4o-mini", prompt="hi", stream=True)
    if how == "responses":
        return gw.responses.create(model="gpt-4o-mini", input="hi", stream=True)
    return gw.chat.completions.create(
        model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}], stream=how == "stream"
    )


def _run(how: str, use_async: bool, response: httpx.Response, *callbacks: Any, **options: Any) -> _Events:
    seen = _Events()
    options = {"api_key": "k", "base_url": BASE, "max_retries": 0, "callbacks": [seen, *callbacks], **options}

    async def ask() -> None:
        async with AsyncGateway(**options) as gw:
            result = await _ask(gw, how)
            if how in ("stream", "completions", "responses"):
                [chunk async for chunk in result]

    with respx.mock:
        respx.route(host="gw.test").mock(return_value=response)
        try:
            if use_async:
                asyncio.run(ask())
            else:
                with Gateway(**options) as gw:
                    list(_ask(gw, how))
        except (APIStatusError, StreamError):
            pass
    return seen


def _answer(how: str, **headers: str) -> httpx.Response:
    if how == "stream":
        text = f"data: {json.dumps(CHUNK)}\n\ndata: [DONE]\n\n"
        return httpx.Response(200, text=text, headers={"content-type": "text/event-stream", **headers})
    return httpx.Response(200, json=CHAT, headers=headers)


every_path = pytest.mark.parametrize("how", ["plain", "stream", "speech"])
both_clients = pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])


@every_path
@both_clients
def test_cache_hit_and_fallback(how: str, use_async: bool) -> None:
    hit = _run(how, use_async, _answer(how, **{"x-agentcc-cache": "hit_exact"}))
    ((request, response, cache_type),) = hit.of("on_cache_hit")
    assert (request.body["model"], response.status_code, cache_type) == ("gpt-4o-mini", 200, "hit_exact")
    assert hit.of("on_fallback") == []
    names = [name for name, _ in hit.calls]
    assert names.index("on_cache_hit") > names.index("on_request_end")

    headers = {"x-agentcc-cache": "miss", "x-agentcc-fallback-used": "true", "x-agentcc-model-used": "gpt-4o"}
    fell_back = _run(how, use_async, _answer(how, **headers))
    ((_, original, used, reason),) = fell_back.of("on_fallback")
    assert (original, used, reason) == ("gpt-4o-mini", "gpt-4o", "")
    assert fell_back.of("on_cache_hit") == []


@every_path
@both_clients
@pytest.mark.parametrize("redact", [False, True])
def test_guardrail_results(how: str, use_async: bool, redact: bool) -> None:
    headers = {"x-agentcc-guardrail-triggered": "true", "x-agentcc-guardrail-action": "warn", "x-agentcc-guardrails-triggered": "pii-detection"}
    warned = _run(how, use_async, _answer(how, **headers), redact_messages=redact)
    ((_, warning),) = warned.of("on_guardrail_warning")
    assert isinstance(warning, GuardrailWarning)
    assert (warning.guardrail_name, warning.guardrail_action, warning.status_code) == ("pii-detection", "warn", 200)
    assert warned.of("on_error") == []
    if how == "plain":
        assert (warning.completion["choices"][0]["message"]["content"] == TEXT) is not redact

    only_logged = _run(how, use_async, _answer(how, **{**headers, "x-agentcc-guardrail-action": "log"}))
    assert only_logged.of("on_guardrail_warning") == []

    for status, body in ((403, BLOCKED), (446, {"error": {"message": "Request blocked"}})):
        blocked = _run(how, use_async, httpx.Response(status, json=body), redact_messages=redact)
        ((_, error),) = blocked.of("on_guardrail_block")
        assert error.status_code == status and ("Request blocked" in str(error)) is not redact
        assert len(blocked.of("on_error")) == 1
    forbidden = _run(how, use_async, httpx.Response(403, json={"error": {"message": "no", "type": "permission_error"}}))
    assert forbidden.of("on_guardrail_block") == [] and len(forbidden.of("on_error")) == 1

    raised = httpx.Response(246, json=CHAT, headers={"x-agentcc-guardrail-name": "pii"})
    ((_, warning),) = _run(how, use_async, raised, redact_messages=redact).of("on_guardrail_warning")
    assert warning.guardrail_name == "pii"


@pytest.mark.parametrize("how", ["stream", "completions", "responses"])
@both_clients
@pytest.mark.parametrize("redact", [False, True])
def test_block_of_a_streamed_answer(how: str, use_async: bool, redact: bool) -> None:
    def stream_of(event: dict[str, Any]) -> httpx.Response:
        headers = {"content-type": "text/event-stream", "x-agentcc-request-id": "r1"}
        return httpx.Response(200, text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n", headers=headers)

    # The Responses API's event has a type of its own beside the error.
    event = {**BLOCKED, "type": "error"} if how == "responses" else BLOCKED
    blocked = _run(how, use_async, stream_of(event), redact_messages=redact)
    ((_, streamed),) = blocked.of("on_error")
    assert isinstance(streamed, StreamError)
    ((_, error),) = blocked.of("on_guardrail_block")
    ((_, plain),) = _run("plain", use_async, httpx.Response(403, json=BLOCKED), redact_messages=redact).of(
        "on_guardrail_block"
    )
    assert type(error) is type(plain) and str(error) == str(plain)
    assert (error.status_code, error.type, error.code) == (403, "guardrail_error", "content_blocked")
    assert (error.request_id, error.response) == ("r1", None)
    assert ("Request blocked" in str(streamed)) is ("Request blocked" in str(error)) is not redact
    assert [name for name, _ in blocked.calls][-2:] == ["on_error", "on_guardrail_block"]

    failed = _run(how, use_async, stream_of({"error": {"message": "overloaded", "type": "server_error"}}))
    assert failed.of("on_guardrail_block") == [] and len(failed.of("on_error")) == 1
    assert _run(how, use_async, stream_of({"error": "text"})).of("on_guardrail_block") == []


@pytest.mark.parametrize("redact", [False, True])
def test_the_error_of_a_blocked_stream_can_leave_the_process(redact: bool) -> None:
    """A process pool pickles the exception of a job; one that cannot be read back stops the whole pool."""
    seen = _Events()
    options: dict[str, Any] = {"api_key": "k", "base_url": BASE, "callbacks": [seen], "redact_messages": redact}
    with respx.mock, Gateway(**options) as gw:
        text = f"data: {json.dumps(BLOCKED)}\n\n"
        answer = httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})
        respx.route(host="gw.test").mock(return_value=answer)
        with pytest.raises(StreamError, match="Request blocked") as caught:
            list(_ask(gw, "stream"))
    caught.value.job = 7  # type: ignore[attr-defined]
    ((_, reported),) = seen.of("on_error")
    for error in (caught.value, reported):
        for copied in (pickle.loads(pickle.dumps(error)), copy.deepcopy(error)):
            assert type(copied) is StreamError
            assert (str(copied), copied.message, copied.args) == (str(error), error.message, error.args)
            assert getattr(copied, "job", None) == getattr(error, "job", None)
    assert len(seen.of("on_guardrail_block")) == 1


@both_clients
def test_session_start_and_end(use_async: bool) -> None:
    seen = _Events()
    options: dict[str, Any] = {"api_key": "k", "base_url": BASE, "callbacks": [seen]}

    async def in_session() -> Any:
        async with AsyncGateway(**options) as gw, gw.session(session_id="s1", name="research") as session:
            await _ask(gw, "plain")
            return session

    with respx.mock:
        respx.route(host="gw.test").mock(return_value=_answer("plain", **{"x-agentcc-cost": "0.25"}))
        if use_async:
            session = asyncio.run(in_session())
        else:
            with Gateway(**options) as gw, gw.session(session_id="s1", name="research") as session:
                _ask(gw, "plain")
    names = [name for name, _ in seen.calls]
    assert (names[0], names[1], names[-1]) == ("on_session_start", "on_request_start", "on_session_end")
    assert seen.of("on_session_start") == [(session,)]
    assert seen.of("on_session_end") == [(session, 0.25, 1, 7)]


def test_a_failing_handler_does_not_reach_the_caller() -> None:
    class Failing(CallbackHandler):
        def on_cache_hit(self, *args: Any) -> None:
            raise RuntimeError("handler")

        on_session_start = on_session_end = on_cache_hit  # type: ignore[assignment]

    with respx.mock:
        respx.route(host="gw.test").mock(return_value=_answer("plain", **{"x-agentcc-cache": "hit_exact"}))
        with Gateway(api_key="k", base_url=BASE, callbacks=[Failing()]) as gw, gw.session():
            assert _ask(gw, "plain").choices[0].message.content == TEXT


@pytest.mark.parametrize("level", ["INFO", "info"])
def test_builtin_loggers(level: str, tmp_path: Any, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    reset_warnings()
    unwritable = str(tmp_path / "missing" / "log.jsonl")
    handlers = [LoggingCallback(level=level), JSONLoggingCallbackHandler(log_level=level), JSONLoggingCallbackHandler(unwritable)]
    for _ in range(2):
        _run("plain", False, _answer("plain", **{"x-agentcc-cache": "hit_exact"}), *handlers)
    lines = [record.getMessage() for record in caplog.records]
    assert lines.count("Cache hit (hit_exact): POST /v1/chat/completions") == 2
    assert sum('"event": "request_complete"' in line for line in lines) == 2
    assert sum("the JSON log cannot be written" in line and unwritable in line for line in lines) == 1


@both_clients
def test_recorder_keeps_the_answer_of_a_chat_stream(use_async: bool, tmp_path: Any) -> None:
    for redact, content in ((False, TEXT), (True, "[REDACTED]")):
        recorder = RequestRecorder(str(tmp_path / "rec.json"))
        _run("stream", use_async, _answer("stream"), recorder, redact_messages=redact)
        (entry,) = recorder.recordings
        assert entry["response"]["body"]["choices"][0]["message"]["content"] == content
        recorder.save()
