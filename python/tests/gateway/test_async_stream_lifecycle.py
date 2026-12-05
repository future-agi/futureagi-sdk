"""Callback order and session accounting for gateway streams."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx
from pydantic import ValidationError

from fi.gateway import APIConnectionError, AsyncGateway, Gateway
from fi.gateway.callbacks.base import CallbackHandler
from fi.gateway.types.completion import Completion
from fi.gateway.types.responses import ResponseStreamEvent

BASE = "https://gw.test"


def _sse(*events: dict, done: bool = True) -> bytes:
    lines = [f"data: {json.dumps(e)}\n\n" for e in events]
    if done:
        lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


class _StreamSeen(CallbackHandler):
    def __init__(self) -> None:
        self.events: list[str] = []

    def on_request_start(self, request) -> None:
        self.events.append("request_start")

    def on_stream_start(self, request, stream) -> None:
        self.events.append("stream_start")

    def on_stream_chunk(self, request, chunk) -> None:
        self.events.append("chunk")

    def on_stream_end(self, request, stream, completion) -> None:
        self.events.append(f"stream_end:{stream.chunk_count}")

    def on_request_end(self, request, response) -> None:
        self.events.append(f"request_end:{response.status_code}:{response.agentcc.cost}")

    def on_error(self, request, error) -> None:
        self.events.append(f"error:{type(error).__name__}")


@respx.mock
def test_async_responses_stream_reports_callbacks_and_counts_once():
    content = _sse(
        {"type": "response.output_text.delta", "delta": "hi"},
        {"type": "response.completed", "response": {"id": "r1", "status": "completed"}},
    )
    headers = {"content-type": "text/event-stream", "x-agentcc-cost": "0.1"}
    respx.post(f"{BASE}/v1/responses").mock(return_value=httpx.Response(200, content=content, headers=headers))

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.responses.create(model="m", input="q", stream=True)
                events = [event async for event in stream]
        assert all(isinstance(event, ResponseStreamEvent) for event in events)
        assert [event.type for event in events] == ["response.output_text.delta", "response.completed"]
        assert sess.request_count == 1
        assert seen.events == ["request_start", "stream_start", "chunk", "chunk", "stream_end:2", "request_end:200:0.1"]

    asyncio.run(scenario())


@respx.mock
def test_async_legacy_completions_stream_reports_callbacks_and_counts_once():
    content = _sse({"id": "c1", "model": "m", "created": 1, "choices": [{"index": 0, "text": "hi"}]})
    headers = {"content-type": "text/event-stream", "x-agentcc-cost": "0.2"}
    respx.post(f"{BASE}/v1/completions").mock(return_value=httpx.Response(200, content=content, headers=headers))

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.completions.create(model="m", prompt="q", stream=True)
                chunks = [chunk async for chunk in stream]
        assert len(chunks) == 1 and isinstance(chunks[0], Completion)
        assert chunks[0].choices[0].text == "hi"
        assert sess.request_count == 1
        assert seen.events == ["request_start", "stream_start", "chunk", "stream_end:1", "request_end:200:0.2"]

    asyncio.run(scenario())


@pytest.mark.parametrize("endpoint", ["responses", "completions"])
@respx.mock
def test_async_stream_connect_failure_reports_one_error_and_counts_zero(endpoint):
    route = respx.post(f"{BASE}/v1/{endpoint}").mock(side_effect=httpx.ConnectError("connection refused"))

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen], max_retries=0) as gw:
            async with gw.session(name="s") as sess:
                with pytest.raises(APIConnectionError):
                    if endpoint == "responses":
                        await gw.responses.create(model="m", input="q", stream=True)
                    else:
                        await gw.completions.create(model="m", prompt="q", stream=True)
        assert route.call_count == 1
        assert sess.request_count == 0
        assert seen.events == ["request_start", "error:APIConnectionError"]

    asyncio.run(scenario())


@respx.mock
def test_sync_responses_invalid_json_raises_before_stream_start():
    respx.post(f"{BASE}/v1/responses").mock(
        return_value=httpx.Response(200, content=b"{not json", headers={"content-type": "application/json"})
    )
    seen = _StreamSeen()
    with Gateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
        with gw.session(name="s") as sess:
            with pytest.raises(json.JSONDecodeError):
                gw.responses.create(model="m", input="q", stream=True)

    assert seen.events == ["request_start", "error:JSONDecodeError"]
    assert sess.request_count == 0


@respx.mock
def test_sync_responses_json_validation_error_during_iteration():
    respx.post(f"{BASE}/v1/responses").mock(return_value=httpx.Response(200, json={"id": "r1"}))
    seen = _StreamSeen()
    with Gateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
        with gw.session(name="s") as sess:
            stream = gw.responses.create(model="m", input="q", stream=True)
            assert seen.events == ["request_start", "stream_start"]
            with pytest.raises(ValidationError):
                next(stream)

    assert seen.events == ["request_start", "stream_start", "error:ValidationError"]
    assert sess.request_count == 0


@respx.mock
def test_async_responses_json_body_failure_is_reported_as_an_error():
    # A JSON response with no event type cannot validate as a ResponseStreamEvent.
    respx.post(f"{BASE}/v1/responses").mock(return_value=httpx.Response(200, json={"id": "r1"}))

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.responses.create(model="m", input="q", stream=True)
                with pytest.raises(ValidationError):
                    await stream.__anext__()
        assert sess.request_count == 0
        assert seen.events == ["request_start", "stream_start", "error:ValidationError"]

    asyncio.run(scenario())
