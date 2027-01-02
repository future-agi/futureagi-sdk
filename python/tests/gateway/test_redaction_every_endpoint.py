"""`redact_messages=True`: no callback event of any endpoint holds a text of the request or the answer."""

from __future__ import annotations

import asyncio
import inspect
import io
import json
from typing import Any

import httpx
import pytest
import respx

from fi.gateway import AsyncGateway, Gateway
from fi.gateway.callbacks.base import CallbackHandler, redact_body, redact_response_body
from fi.gateway.testing import RecordingAgentCC, RequestRecorder

BASE = "https://gw.test"
MARK = "PRIVATE-TEXT"
TOKEN = 987654321  # a token id stands for a text too
USAGE = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
TOOL_CALL = {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": f'{{"q": "{MARK}"}}'}}
ASKED = [
    {"role": "user", "content": [{"type": "text", "text": MARK}], "name": "caller"},
    {"role": "assistant", "content": None, "reasoning_content": MARK, "refusal": MARK, "tool_calls": [TOOL_CALL]},
    {"role": "tool", "tool_call_id": "call_1", "content": MARK},
]
LOGPROBS = {"content": [{"token": MARK, "logprob": -0.1, "bytes": [TOKEN], "top_logprobs": []}]}
MESSAGE = {
    "role": "assistant",
    "content": MARK,
    "reasoning_content": MARK,
    "tool_calls": [TOOL_CALL],
    "annotations": [{"type": "url_citation", "url_citation": {"title": MARK}}],
    "audio": {"id": "audio_1", "data": MARK, "transcript": MARK, "expires_at": 1},
}
CHAT = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "m",
    "choices": [{"index": 0, "message": MESSAGE, "finish_reason": "stop", "logprobs": LOGPROBS}],
    "usage": USAGE,
}
CHUNK = {
    "id": "c1",
    "object": "chat.completion.chunk",
    "created": 1,
    "model": "m",
    "choices": [
        {
            "index": 0,
            "delta": {
                "role": "assistant",
                "content": MARK,
                "refusal": MARK,
                "reasoning_content": MARK,
                "tool_calls": [{"index": 0, **TOOL_CALL}],
            },
            "finish_reason": "stop",
            "logprobs": LOGPROBS,
        }
    ],
    "usage": USAGE,
}
LEGACY = {
    "id": "t1",
    "created": 1,
    "model": "m",
    "choices": [{"text": MARK, "index": 0, "finish_reason": "stop", "logprobs": {"top_logprobs": [{MARK: -0.1}]}}],
}
RESPONSE = {
    "id": "resp_1",
    "model": "m",
    "status": "completed",
    "instructions": MARK,
    "output": [
        {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": MARK}]},
        {"type": "message", "id": "msg_1", "role": "assistant", "content": [{"type": "output_text", "text": MARK}]},
        {"type": "function_call", "call_id": "call_1", "name": "lookup", "arguments": MARK},
        {"type": "code_interpreter_call", "id": "ci_1", "code": MARK, "outputs": [{"type": "logs", "logs": MARK}]},
        {"type": "file_search_call", "id": "fs_1", "queries": [MARK], "results": [{"file_id": "f1", "text": MARK, "attributes": {"name": MARK}}]},
    ],
    "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7},
}
FILE = {"id": "file_1", "object": "file", "bytes": 12, "filename": f"{MARK}.jsonl", "purpose": "batch", "status": "processed"}
TRANSCRIPTION = {
    "text": MARK,
    "language": "en",
    "duration": 1.5,
    "segments": [{"id": 0, "text": MARK, "tokens": [TOKEN]}],
    "words": [{"word": MARK, "start": 0.0, "end": 0.4}],
}
BATCH = {
    "batch_id": "b1",
    "status": "completed",
    "total": 1,
    "results": [{"index": 0, "status": "success", "response": CHAT}],
    "summary": {"completed": 1, "total_cost": 0.5},
}


def _sse(*events: dict[str, Any]) -> httpx.Response:
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream", "x-agentcc-cost": "0.25"})


def _json(answer: Any) -> httpx.Response:
    return httpx.Response(200, json=answer, headers={"x-agentcc-cost": "0.25"})


def _raw() -> httpx.Response:
    return httpx.Response(200, content=MARK.encode(), headers={"x-agentcc-cost": "0.25"})


def _audio() -> tuple[str, io.BytesIO]:
    return f"{MARK}.wav", io.BytesIO(MARK.encode())


# name: (the call, the answer, what a callback still gets of the answer)
CALLS: dict[str, tuple[Any, Any, dict[str, Any]]] = {
    "chat": (
        lambda c: c.chat.completions.create(
            model="m", messages=ASKED, temperature=0.5, extra_body={"prediction": {"content": MARK}, "own": [MARK]}
        ),
        lambda: _json(CHAT),
        {"id": "c1", "model": "m"},
    ),
    "chat stream": (
        lambda c: c.chat.completions.create(model="m", messages=ASKED, stream=True),
        lambda: _sse(CHUNK),
        {},
    ),
    "completions": (
        lambda c: c.completions.create(model="m", prompt=MARK, suffix=MARK),
        lambda: _json(LEGACY),
        {"id": "t1", "model": "m"},
    ),
    "completions stream": (
        lambda c: c.completions.create(model="m", prompt=[MARK], stream=True),
        lambda: _sse(LEGACY),
        {},
    ),
    "embeddings": (
        lambda c: c.embeddings.create(model="m", input=[MARK]),
        lambda: _json({"data": [{"embedding": [0.5], "index": 0}], "model": "m", "usage": USAGE}),
        {"model": "m"},
    ),
    "images": (
        lambda c: c.images.generate(model="m", prompt=MARK, size="256x256"),
        lambda: _json({"created": 1, "data": [{"revised_prompt": MARK, "b64_json": MARK}, {"url": f"https://i/{MARK}"}]}),
        {"created": 1},
    ),
    "moderations": (
        lambda c: c.moderations.create(input=MARK),
        lambda: _json({"id": "mod_1", "model": "m", "results": [{"flagged": True, "categories": {"hate": True}, "category_scores": {"hate": 0.9}}]}),
        {"id": "mod_1", "model": "m"},
    ),
    "rerank": (
        lambda c: c.rerank.create(model="m", query=MARK, documents=[MARK, "b"], top_n=1),
        lambda: _json({"id": "r1", "model": "m", "results": [{"index": 0, "relevance_score": 0.9, "document": MARK}]}),
        {"id": "r1", "model": "m"},
    ),
    "responses": (
        lambda c: c.responses.create(model="m", input=[{"role": "user", "content": MARK}], instructions=MARK),
        lambda: _json(RESPONSE),
        {"id": "resp_1", "status": "completed"},
    ),
    "responses stream": (
        lambda c: c.responses.create(model="m", input=MARK, stream=True),
        lambda: _sse(
            {"type": "response.output_text.delta", "delta": MARK, "item_id": "msg_1", "logprobs": [{"token": MARK}]},
            {"type": "response.output_text.done", "text": MARK, "item_id": "msg_1"},
            {"type": "response.output_item.done", "item": RESPONSE["output"][1]},
            {"type": "response.completed", "response": RESPONSE},
        ),
        {},
    ),
    "responses retrieve": (lambda c: c.responses.retrieve("resp_1"), lambda: _json(RESPONSE), {"id": "resp_1"}),
    "transcriptions": (
        lambda c: c.audio.transcriptions.create(model="m", file=_audio(), prompt=MARK),
        lambda: _json(TRANSCRIPTION),
        {"language": "en", "duration": 1.5},
    ),
    "translations": (
        lambda c: c.audio.translations.create(model="m", file=_audio(), prompt=MARK),
        lambda: _json(TRANSCRIPTION),
        {"language": "en"},
    ),
    "speech": (
        lambda c: c.audio.speech.create(model="m", input=MARK, voice="alloy", extra_body={"instructions": MARK}),
        _raw,
        {},
    ),
    "files create": (lambda c: c.files.create(file=_audio(), purpose="batch"), lambda: _json(FILE), {"id": "file_1", "bytes": 12}),
    "files list": (lambda c: c.files.list(), lambda: _json({"object": "list", "data": [FILE]}), {"object": "list"}),
    "files content": (lambda c: c.files.content("file_1"), _raw, {}),
    "batches create": (
        lambda c: c.batches.create(requests=[{"model": "m", "messages": ASKED}, {"model": "m", "query": MARK}]),
        lambda: _json(BATCH),
        {"batch_id": "b1", "status": "completed", "summary": BATCH["summary"]},
    ),
}


class _Everything(CallbackHandler):
    """Keeps every argument of every event, as text."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []
        self.answers: list[Any] = []

    def __getattribute__(self, name: str) -> Any:
        if not name.startswith("on_"):
            return super().__getattribute__(name)

        def event(*args: Any) -> None:
            self.events.append((name, " ".join(_text(a) for a in args)))
            if name == "on_request_end":
                self.answers.append(args[1].body)

        return event


def _text(value: Any) -> str:
    def inner(part: Any) -> Any:
        if hasattr(part, "model_dump"):
            extra = {"http_response": repr(part.http_response.content)} if getattr(part, "http_response", None) else {}
            return {**part.model_dump(), **extra}
        return vars(part) if hasattr(part, "__dict__") else repr(part)

    return json.dumps(value, default=inner)


def _call(name: str, tmp_path: Any, use_async: bool, redact: bool) -> tuple[_Everything, str, Any]:
    """Make the call of `name`; what the callbacks got, what the recorder saved and what the caller got."""
    call, answer, _ = CALLS[name]
    seen, recorder = _Everything(), RequestRecorder(str(tmp_path / f"{redact}.json"))
    options: dict[str, Any] = {"api_key": "k", "base_url": BASE, "redact_messages": redact, "callbacks": [seen, recorder]}

    async def ask() -> Any:
        async with AsyncGateway(**options) as gw:
            result = await call(gw)
            return [e async for e in result] if name.endswith("stream") else result

    with respx.mock:
        respx.route(host="gw.test").mock(side_effect=lambda request: answer())
        if use_async:
            got = asyncio.run(ask())
        else:
            with Gateway(**options) as gw:
                got = call(gw)
                got = list(got) if name.endswith("stream") else got
    recorder.save()
    return seen, (tmp_path / f"{redact}.json").read_text(), got


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("name", CALLS)
def test_no_event_holds_a_text(name: str, use_async: bool, tmp_path: Any) -> None:
    seen, saved, got = _call(name, tmp_path, use_async, redact=True)
    shown = [event for event, text in seen.events if MARK in text or str(TOKEN) in text]
    assert shown == []
    assert MARK not in saved and str(TOKEN) not in saved
    names = [event for event, _ in seen.events]
    assert {"on_request_start", "on_cost_update", "on_request_end"} <= set(names)
    assert not name.endswith("stream") or "on_stream_chunk" in names
    kept = CALLS[name][2]
    assert {key: seen.answers[0][key] for key in kept} == kept

    # The caller gets the whole answer, and without the setting the callbacks do too.
    plain, _, plain_got = _call(name, tmp_path, use_async, redact=False)
    assert _text(got) == _text(plain_got)
    assert any(MARK in text for _, text in plain.events)


def test_every_call_that_carries_text_is_in_the_table() -> None:
    """A new resource method must be added to CALLS, or named here as one without a text."""
    without_text = {
        "models.list", "models.retrieve", "batches.retrieve", "batches.cancel", "batches.wait",
        "batches.create_and_wait", "files.retrieve", "files.delete", "responses.delete", "chat.completions.stream",
        "chat.completions.run_tools",
    }  # retrieve, wait and create_and_wait answer with the types of the calls above; stream and run_tools call create
    gw = Gateway(api_key="k", base_url=BASE)
    paths = [
        "chat.completions", "completions", "embeddings", "images", "moderations", "rerank", "responses",
        "audio.transcriptions", "audio.translations", "audio.speech", "files", "batches", "models",
    ]
    found = set()
    for path in paths:
        resource: Any = gw
        for part in path.split("."):
            resource = getattr(resource, part)
        found |= {f"{path}.{n}" for n, _ in inspect.getmembers(resource, inspect.ismethod) if not n.startswith("_")}
    covered = {
        "chat.completions.create", "completions.create", "embeddings.create", "images.generate", "moderations.create",
        "rerank.create", "responses.create", "responses.retrieve", "audio.transcriptions.create",
        "audio.translations.create", "audio.speech.create", "files.create", "files.list", "files.content",
        "batches.create",
    }
    assert found - without_text == covered


def test_settings_and_identifiers_are_kept() -> None:
    body = {
        "model": "m",
        "temperature": 0.5,
        "stop": ["END"],
        "tools": [{"type": "function", "function": {"name": "lookup", "description": "Finds an order"}}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "order", "schema": {"type": "object"}}},
        "thinking": {"type": "enabled", "budget_tokens": 100},
        "metadata": {"team": "a"},
        "user": "u1",
        "reasoning_effort": "low",
        "voice": "alloy",
    }
    assert redact_body(body) == body
    assert redact_body({**body, "messages": ASKED})["messages"] == [
        {"role": "user", "content": "[REDACTED]", "name": "caller"},
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "[REDACTED]",
            "refusal": "[REDACTED]",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "[REDACTED]"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "[REDACTED]"},
    ]
    answer = redact_response_body({"error": {"type": "server_error", "code": "overloaded", "message": MARK}})
    assert answer == {"error": {"type": "server_error", "code": "overloaded", "message": "[REDACTED]"}}


@respx.mock
def test_recording_client_follows_the_setting() -> None:
    respx.post(f"{BASE}/v1/chat/completions").mock(return_value=_json(CHAT))
    for redact in (True, False):
        recorder = RecordingAgentCC(Gateway(api_key="k", base_url=BASE, redact_messages=redact))
        recorder.chat.completions.create(model="m", messages=ASKED, session_id="s1")
        (kept,) = recorder.interactions
        assert (MARK in _text(kept)) is not redact
        assert kept.request["session_id"] == "s1" and kept.response["usage"]["total_tokens"] == 7
