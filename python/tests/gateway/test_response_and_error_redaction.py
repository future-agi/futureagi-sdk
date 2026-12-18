"""Regression tests for Gateway response, stream, metadata, and error redaction."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx
import pytest
import respx

from fi.gateway import AsyncGateway, Gateway
from fi.gateway._exceptions import BadRequestError
from fi.gateway.callbacks import JSONLoggingCallbackHandler, LoggingCallback
from fi.gateway.callbacks.base import (
    CallbackHandler,
    CallbackRequest,
    CallbackResponse,
    StreamInfo,
)
from fi.gateway.testing import RequestRecorder

BASE = "https://gw.test"
CHAT = f"{BASE}/v1/chat/completions"
KEY = "synthetic-gw-key"


class _CaptureCallback(CallbackHandler):
    def __init__(self) -> None:
        self.responses: list[CallbackResponse] = []
        self.stream_starts: list[StreamInfo] = []
        self.stream_chunks: list[Any] = []
        self.stream_ends: list[tuple[StreamInfo, Any]] = []
        self.errors: list[Exception] = []
        self.retries: list[tuple[Exception, int, float]] = []

    def on_request_end(self, request: CallbackRequest, response: CallbackResponse) -> None:
        self.responses.append(response)

    def on_stream_start(self, request: CallbackRequest, stream: StreamInfo) -> None:
        self.stream_starts.append(stream)

    def on_stream_chunk(self, request: CallbackRequest, chunk: Any) -> None:
        self.stream_chunks.append(chunk)

    def on_stream_end(self, request: CallbackRequest, stream: StreamInfo, completion: Any) -> None:
        self.stream_ends.append((stream, completion))

    def on_error(self, request: CallbackRequest, error: Exception) -> None:
        self.errors.append(error)

    def on_retry(self, request: CallbackRequest, error: Exception, attempt: int, delay: float) -> None:
        self.retries.append((error, attempt, delay))


def _chat_payload(reply_marker: str, tool_arg_marker: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "gpt-4o-mini",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": f"Echo: {reply_marker}",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "lookup",
                                "arguments": json.dumps({"query": tool_arg_marker}),
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 9, "total_tokens": 21},
    }


def _sse_stream(reply_marker: str, arg_part_a: str, arg_part_b: str) -> bytes:
    chunks = [
        {
            "id": "chatcmpl-s1",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": "gpt-4o-mini",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "content": f"Part1 {reply_marker}",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_s1",
                                "type": "function",
                                "function": {"name": "lookup", "arguments": f'{{"q":"{arg_part_a}'},
                            }
                        ],
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "chatcmpl-s1",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": "gpt-4o-mini",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": f'{arg_part_b}"}}'},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 7, "total_tokens": 17},
        },
    ]
    lines = [f"data: {json.dumps(c)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


@respx.mock
def test_redacted_sync_and_async_chat_responses_strip_assistant_text_and_http_response(tmp_path) -> None:
    reply_marker = "SYNTH-REPLY-17"
    tool_marker = "SYNTH-TOOL-ARG-17"
    payload = _chat_payload(reply_marker, tool_marker)
    respx.post(CHAT).mock(return_value=httpx.Response(200, json=payload))

    # Sync with redact_messages=True
    rec_path = tmp_path / "sync_rec.json"
    cb = _CaptureCallback()
    recorder = RequestRecorder(str(rec_path))
    gw = Gateway(api_key=KEY, base_url=BASE, redact_messages=True, callbacks=[cb, recorder])
    result = gw.chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}])
    recorder.save()

    # Caller receives original reply and tool arguments untouched
    assert reply_marker in (result.choices[0].message.content or "")
    assert tool_marker in result.choices[0].message.tool_calls[0].function.arguments

    # Callback and saved recording redact assistant content & tool args, preserve status/model/usage,
    # and detach http_response from metadata
    assert len(cb.responses) == 1
    resp = cb.responses[0]
    assert resp.status_code == 200
    assert resp.body["model"] == "gpt-4o-mini"
    assert resp.body["usage"]["total_tokens"] == 21
    assert resp.agentcc is not None and resp.agentcc.http_response is None
    saved = rec_path.read_text()
    for serialized in (json.dumps(resp.body), saved):
        assert reply_marker not in serialized
        assert tool_marker not in serialized

    # Async with redact_messages=True
    async_rec_path = tmp_path / "async_rec.json"
    async_cb = _CaptureCallback()
    async_recorder = RequestRecorder(str(async_rec_path))

    async def _run_async() -> Any:
        agw = AsyncGateway(api_key=KEY, base_url=BASE, redact_messages=True, callbacks=[async_cb, async_recorder])
        return await agw.chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}])

    async_result = asyncio.run(_run_async())
    async_recorder.save()
    assert reply_marker in (async_result.choices[0].message.content or "")
    assert async_cb.responses[0].agentcc is not None and async_cb.responses[0].agentcc.http_response is None
    for serialized in (json.dumps(async_cb.responses[0].body), async_rec_path.read_text()):
        assert reply_marker not in serialized
        assert tool_marker not in serialized

    # Control: redact_messages=False preserves original payload in callbacks
    ctrl_cb = _CaptureCallback()
    ctrl_gw = Gateway(api_key=KEY, base_url=BASE, redact_messages=False, callbacks=[ctrl_cb])
    ctrl_gw.chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}])
    assert reply_marker in json.dumps(ctrl_cb.responses[0].body)
    assert tool_marker in json.dumps(ctrl_cb.responses[0].body)


@respx.mock
def test_redacted_sync_and_async_streams_strip_chunks_and_assembled_completion() -> None:
    reply_marker = "SYNTH-STREAM-17"
    arg_a, arg_b = "SYNTH-SPLIT-A", "SYNTH-SPLIT-B"
    body = _sse_stream(reply_marker, arg_a, arg_b)
    respx.post(CHAT).mock(
        return_value=httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
    )

    # Sync stream
    cb = _CaptureCallback()
    gw = Gateway(api_key=KEY, base_url=BASE, redact_messages=True, callbacks=[cb])
    stream = gw.chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}], stream=True)
    caller_chunks = list(stream)

    # Caller reconstructs full text and split tool arguments
    assert any(reply_marker in (c.choices[0].delta.content or "") for c in caller_chunks if c.choices)
    caller_args = "".join(
        tc.function.arguments or ""
        for c in caller_chunks
        if c.choices and c.choices[0].delta.tool_calls
        for tc in c.choices[0].delta.tool_calls
        if tc.function
    )
    assert arg_a in caller_args and arg_b in caller_args

    # Callbacks never see markers or raw http_response
    assert len(cb.stream_chunks) == 2
    for chunk in cb.stream_chunks:
        dumped = json.dumps(chunk.model_dump())
        assert reply_marker not in dumped
        assert arg_a not in dumped
        assert arg_b not in dumped
    assert len(cb.stream_ends) == 1
    info, completion = cb.stream_ends[0]
    assert info.agentcc is None or info.agentcc.http_response is None
    assert cb.stream_starts[0].agentcc is None or cb.stream_starts[0].agentcc.http_response is None
    comp_dump = json.dumps(completion.model_dump())
    assert reply_marker not in comp_dump
    assert arg_a not in comp_dump
    assert arg_b not in comp_dump

    # Async stream
    async_cb = _CaptureCallback()

    async def _run_async() -> list[Any]:
        agw = AsyncGateway(api_key=KEY, base_url=BASE, redact_messages=True, callbacks=[async_cb])
        astream = await agw.chat.completions.create(
            model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}], stream=True
        )
        return [c async for c in astream]

    async_caller_chunks = asyncio.run(_run_async())
    assert any(reply_marker in (c.choices[0].delta.content or "") for c in async_caller_chunks if c.choices)
    for chunk in async_cb.stream_chunks:
        dumped = json.dumps(chunk.model_dump())
        assert reply_marker not in dumped and arg_a not in dumped and arg_b not in dumped
    _, async_comp = async_cb.stream_ends[0]
    async_comp_dump = json.dumps(async_comp.model_dump())
    assert reply_marker not in async_comp_dump and arg_a not in async_comp_dump and arg_b not in async_comp_dump


@respx.mock
def test_redacted_errors_and_retries_omit_provider_text_from_logs(tmp_path, caplog: pytest.LogCaptureFixture) -> None:
    marker = "SYNTH-ERR-17"
    log_file = tmp_path / "errors.jsonl"
    json_cb = JSONLoggingCallbackHandler(file_path=str(log_file))
    plain_cb = LoggingCallback(level="INFO", logger_name="agentcc.test_redact_err")
    cap = _CaptureCallback()

    # Terminal 400 quoting the prompt marker
    respx.post(CHAT).mock(
        return_value=httpx.Response(400, json={"error": {"message": f"Invalid input: {marker}", "code": "bad_input"}})
    )
    gw = Gateway(api_key=KEY, base_url=BASE, max_retries=0, redact_messages=True, callbacks=[json_cb, plain_cb, cap])
    with caplog.at_level(logging.WARNING, logger="agentcc.test_redact_err"):
        with pytest.raises(BadRequestError) as exc_info:
            gw.chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": marker}])

    # Application still receives the original detailed exception
    assert marker in str(exc_info.value)
    assert exc_info.value.status_code == 400

    # JSON log file and Python logger retain status & error class without leaking provider text
    json_lines = [json.loads(line) for line in log_file.read_text().splitlines() if line.strip()]
    assert len(json_lines) == 1
    assert json_lines[0]["event"] == "request_error"
    assert json_lines[0]["error_type"] == "BadRequestError"
    assert "400" in json_lines[0]["error_message"]
    assert marker not in log_file.read_text()
    assert any("400" in rec.getMessage() for rec in caplog.records)
    assert all(marker not in rec.getMessage() for rec in caplog.records)
    assert cap.errors[0].status_code == 400
    assert marker not in str(cap.errors[0])

    # Retryable 503 followed by 200 (sync + async): retry logs stay visible and omit marker
    caplog.clear()
    retry_cap = _CaptureCallback()
    route = respx.post(CHAT).mock(
        side_effect=[
            httpx.Response(503, json={"error": {"message": f"Upstream busy for {marker}"}}, headers={"retry-after": "0"}),
            httpx.Response(200, json=_chat_payload("ok", "ok")),
        ]
    )
    calls_before = route.call_count
    gw_retry = Gateway(
        api_key=KEY, base_url=BASE, max_retries=1, redact_messages=True, callbacks=[plain_cb, retry_cap]
    )
    with caplog.at_level(logging.WARNING, logger="agentcc.test_redact_err"):
        gw_retry.chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": marker}])
    assert route.call_count - calls_before == 2
    assert len(retry_cap.retries) == 1
    assert marker not in str(retry_cap.retries[0][0])
    assert any("Retry 1" in rec.getMessage() and "503" in rec.getMessage() for rec in caplog.records)
    assert all(marker not in rec.getMessage() for rec in caplog.records)

    # Async terminal 400
    async_cap = _CaptureCallback()
    respx.post(CHAT).mock(
        return_value=httpx.Response(400, json={"error": {"message": f"Async invalid: {marker}"}})
    )

    async def _run_async_err() -> None:
        agw = AsyncGateway(api_key=KEY, base_url=BASE, max_retries=0, redact_messages=True, callbacks=[async_cap])
        await agw.chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": marker}])

    with pytest.raises(BadRequestError) as async_exc:
        asyncio.run(_run_async_err())
    assert marker in str(async_exc.value)
    assert async_cap.errors[0].status_code == 400
    assert marker not in str(async_cap.errors[0])


def test_redacted_raw_responses_do_not_hand_response_bytes_to_callbacks(tmp_path) -> None:
    marker = "RAW-REPLY-MARKER-7"
    file_bytes = json.dumps(
        {"response": {"body": {"choices": [{"message": {"role": "assistant", "content": marker}}]}}}
    ).encode() + b"\n"
    headers = {"x-agentcc-request-id": "req-raw-redact", "x-agentcc-provider": "openai"}

    def _check(cap: _CaptureCallback, recorder: RequestRecorder) -> None:
        assert [r.status_code for r in cap.responses] == [200, 200]
        for resp in cap.responses:
            assert resp.body is None
            assert resp.agentcc is not None and resp.agentcc.http_response is None
            assert resp.agentcc.request_id == "req-raw-redact"
        recorder.save()
        saved = (tmp_path / "rec.json").read_text()
        assert marker not in saved
        assert "AUDIO-BYTES" not in saved

    with respx.mock:
        respx.get(f"{BASE}/v1/files/file-1/content").mock(
            return_value=httpx.Response(200, content=file_bytes, headers=headers)
        )
        respx.post(f"{BASE}/v1/audio/speech").mock(
            return_value=httpx.Response(200, content=b"AUDIO-BYTES", headers=headers)
        )

        cap = _CaptureCallback()
        recorder = RequestRecorder(str(tmp_path / "rec.json"))
        gw = Gateway(api_key=KEY, base_url=BASE, max_retries=0, redact_messages=True, callbacks=[cap, recorder])
        assert gw.files.content("file-1") == file_bytes
        assert gw.audio.speech.create(model="tts-1", input="hello", voice="alloy") == b"AUDIO-BYTES"
        _check(cap, recorder)

        async_cap = _CaptureCallback()
        async_recorder = RequestRecorder(str(tmp_path / "rec.json"))

        async def _run() -> None:
            agw = AsyncGateway(
                api_key=KEY, base_url=BASE, max_retries=0, redact_messages=True, callbacks=[async_cap, async_recorder]
            )
            assert await agw.files.content("file-1") == file_bytes
            assert await agw.audio.speech.create(model="tts-1", input="hello", voice="alloy") == b"AUDIO-BYTES"

        asyncio.run(_run())
        _check(async_cap, async_recorder)

    # Without redaction the raw bytes are still delivered as the callback body.
    with respx.mock:
        respx.get(f"{BASE}/v1/files/file-1/content").mock(
            return_value=httpx.Response(200, content=file_bytes, headers=headers)
        )
        plain = _CaptureCallback()
        Gateway(api_key=KEY, base_url=BASE, max_retries=0, callbacks=[plain]).files.content("file-1")
        assert plain.responses[0].body == file_bytes
