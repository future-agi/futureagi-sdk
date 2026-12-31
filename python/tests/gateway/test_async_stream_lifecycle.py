"""Callback order and session accounting for gateway streams."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx
from pydantic import ValidationError

from fi.gateway import APIConnectionError, AsyncGateway, Gateway
from fi.gateway._base_client import AsyncBaseClient, SyncBaseClient
from fi.gateway._exceptions import StreamError
from fi.gateway.callbacks.base import CallbackHandler
from fi.gateway.types.completion import Completion
from fi.gateway.types.responses import ResponseStreamEvent

BASE = "https://gw.test"
CHAT = f"{BASE}/v1/chat/completions"
MSG = [{"role": "user", "content": "q"}]
SSE_HEADERS = {"content-type": "text/event-stream", "x-agentcc-cost": "0.5"}


def _sse(*events: dict, done: bool = True) -> bytes:
    lines = [f"data: {json.dumps(e)}\n\n" for e in events]
    if done:
        lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


def _chunk(text: str, finish_reason: str | None = None) -> dict:
    return {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish_reason}],
    }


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
        self.events.append(f"stream_end:{stream.chunk_count}" + (":early" if stream.stopped_early else ""))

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

    assert seen.events == ["request_start", "error:StreamNotJSONError"]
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


@respx.mock
def test_async_responses_json_body_that_cannot_be_decoded_is_reported_as_an_error():
    respx.post(f"{BASE}/v1/responses").mock(
        return_value=httpx.Response(200, content=b"{not json", headers={"content-type": "application/json"})
    )

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.responses.create(model="m", input="q", stream=True)
                with pytest.raises(json.JSONDecodeError):
                    await stream.__anext__()
                await stream.aclose()  # already closed by the failure: no second report
        assert sess.request_count == 0
        assert seen.events == ["request_start", "stream_start", "error:StreamNotJSONError"]

    asyncio.run(scenario())


# A stream that the program stops before its end (a loop that stops, an early close, cancellation) is
# a request, not an error: it counts in the session, and `on_stream_end` says that it was stopped early.


@respx.mock
def test_sync_stream_loop_stopped_early_counts_once():
    respx.post(CHAT).mock(return_value=httpx.Response(200, content=_sse(_chunk("a"), _chunk("b", "stop")), headers=SSE_HEADERS))
    seen = _StreamSeen()
    with Gateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
        with gw.session(name="s") as sess:
            stream = gw.chat.completions.create(model="m", messages=MSG, stream=True)
            for _ in stream:
                break
            stream.close()
            stream.close()  # idempotent

    assert (sess.request_count, sess.total_cost) == (1, 0.5)
    assert seen.events == ["request_start", "stream_start", "chunk", "stream_end:1:early", "request_end:200:0.5"]


@respx.mock
def test_a_redacting_client_also_says_that_a_stream_was_stopped_early():
    respx.post(CHAT).mock(return_value=httpx.Response(200, content=_sse(_chunk("a"), _chunk("b", "stop")), headers=SSE_HEADERS))
    seen = _StreamSeen()
    with Gateway(api_key="k", base_url=BASE, callbacks=[seen], redact_messages=True) as gw:
        stream = gw.chat.completions.create(model="m", messages=MSG, stream=True)
        next(iter(stream))
        stream.close()
    assert "stream_end:1:early" in seen.events


@respx.mock
def test_sync_chat_stream_stopped_after_finish_reason_is_stopped_early():
    # Chat streams have no terminal event: a usage chunk may follow the finish_reason chunk, so
    # stopping there, before `[DONE]`, is stopping early.
    respx.post(CHAT).mock(return_value=httpx.Response(200, content=_sse(_chunk("a"), _chunk("b", "stop")), headers=SSE_HEADERS))
    seen = _StreamSeen()
    with Gateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
        with gw.session(name="s") as sess:
            stream = gw.chat.completions.create(model="m", messages=MSG, stream=True)
            for chunk in stream:
                if chunk.choices and chunk.choices[0].finish_reason:
                    break
            stream.close()

    assert (sess.request_count, sess.total_cost) == (1, 0.5)
    assert seen.events == ["request_start", "stream_start", "chunk", "chunk", "stream_end:2:early", "request_end:200:0.5"]


@respx.mock
def test_async_stream_loop_stopped_early_counts_once():
    respx.post(CHAT).mock(return_value=httpx.Response(200, content=_sse(_chunk("a"), _chunk("b", "stop")), headers=SSE_HEADERS))

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.chat.completions.create(model="m", messages=MSG, stream=True)
                async for _ in stream:
                    break
                await stream.aclose()
                await stream.aclose()  # idempotent
                assert (sess.request_count, sess.total_cost) == (1, 0.5)
                assert seen.events == ["request_start", "stream_start", "chunk", "stream_end:1:early", "request_end:200:0.5"]

    asyncio.run(scenario())


@respx.mock
def test_async_stream_aclose_before_consumption_counts_once():
    respx.post(CHAT).mock(return_value=httpx.Response(200, content=_sse(_chunk("a", "stop")), headers=SSE_HEADERS))

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.chat.completions.create(model="m", messages=MSG, stream=True)
                await stream.aclose()
                await stream.aclose()  # idempotent
                assert (sess.request_count, sess.total_cost) == (1, 0.5)
                assert seen.events == ["request_start", "stream_start", "stream_end:0:early", "request_end:200:0.5"]

    asyncio.run(scenario())


@respx.mock
def test_async_stream_aclose_after_full_consumption_counts_once():
    respx.post(CHAT).mock(return_value=httpx.Response(200, content=_sse(_chunk("a"), _chunk("b", "stop")), headers=SSE_HEADERS))

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.chat.completions.create(model="m", messages=MSG, stream=True)
                assert [c.choices[0].delta.content async for c in stream] == ["a", "b"]
                await stream.aclose()
                await stream.aclose()  # a double close does not count or report the request again
                assert (sess.request_count, sess.total_cost) == (1, 0.5)
                assert seen.events == ["request_start", "stream_start", "chunk", "chunk", "stream_end:2", "request_end:200:0.5"]

    asyncio.run(scenario())


@respx.mock
def test_async_cache_hit_read_then_closed_counts_once():
    # A cache hit is one chunk holding the whole response: taking it finishes the request.
    body = {"id": "c1", "object": "chat.completion", "created": 1, "model": "m", "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}]}
    respx.post(CHAT).mock(return_value=httpx.Response(200, json=body, headers={"x-agentcc-cost": "0.5"}))

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.chat.completions.create(model="m", messages=MSG, stream=True)
                chunk = await stream.__anext__()
                assert chunk.choices[0].delta.content == "hi"
                await stream.aclose()
                await stream.aclose()
                assert (sess.request_count, sess.total_cost) == (1, 0.5)
                assert seen.events == ["request_start", "stream_start", "chunk", "stream_end:1", "request_end:200:0.5"]

    asyncio.run(scenario())


_RESPONSES_EVENTS = (
    {"type": "response.output_text.delta", "delta": "hi"},
    {"type": "response.completed", "response": {"id": "r1", "status": "completed"}},
)
RESPONSES_HEADERS = {"content-type": "text/event-stream", "x-agentcc-cost": "0.1"}


@respx.mock
def test_sync_responses_stream_stopped_after_completed_event_counts_once():
    # `response.completed` finishes the request: stopping before `[DONE]` is not an early close.
    respx.post(f"{BASE}/v1/responses").mock(return_value=httpx.Response(200, content=_sse(*_RESPONSES_EVENTS), headers=RESPONSES_HEADERS))
    seen = _StreamSeen()
    with Gateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
        with gw.session(name="s") as sess:
            stream = gw.responses.create(model="m", input="q", stream=True)
            for event in stream:
                if event.type == "response.completed":
                    break
            stream.close()
            stream.close()

    assert sess.request_count == 1
    assert seen.events == ["request_start", "stream_start", "chunk", "chunk", "stream_end:2", "request_end:200:0.1"]


@respx.mock
def test_async_responses_stream_stopped_after_completed_event_counts_once():
    respx.post(f"{BASE}/v1/responses").mock(return_value=httpx.Response(200, content=_sse(*_RESPONSES_EVENTS), headers=RESPONSES_HEADERS))

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.responses.create(model="m", input="q", stream=True)
                async for event in stream:
                    if event.type == "response.completed":
                        break
                await stream.aclose()
                await stream.aclose()
                assert sess.request_count == 1
                assert seen.events == ["request_start", "stream_start", "chunk", "chunk", "stream_end:2", "request_end:200:0.1"]

    asyncio.run(scenario())


class _BlockingBody(httpx.AsyncByteStream):
    """Sends its first bytes, then waits forever: the reader is cancelled with the stream open."""

    def __init__(self, first: bytes) -> None:
        self._first = first
        self.closed = False

    async def __aiter__(self):
        yield self._first
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


def test_async_stream_cancelled_during_iteration_is_stopped_early(monkeypatch):
    body = _BlockingBody(_sse(_chunk("a"), done=False))
    response = httpx.Response(200, headers=SSE_HEADERS, stream=body)

    async def stream_request(self, options, agentcc_params=None):
        return response

    monkeypatch.setattr(AsyncBaseClient, "_stream_request", stream_request)

    async def scenario():
        seen = _StreamSeen()
        got: list = []
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.chat.completions.create(model="m", messages=MSG, stream=True)

                async def consume():
                    async for chunk in stream:
                        got.append(chunk)

                task = asyncio.create_task(consume())
                while not got and not task.done():
                    await asyncio.sleep(0)
                assert got, task  # the reader failed before its first chunk: fail, do not hang
                task.cancel()  # lands while the stream waits for its next event
                with pytest.raises(asyncio.CancelledError):  # propagated, not swallowed
                    await task
                await stream.aclose()  # already closed by the cancellation: no second report
                assert len(got) == 1
                assert (sess.request_count, sess.total_cost) == (1, 0.5)
                assert seen.events == ["request_start", "stream_start", "chunk", "stream_end:1:early", "request_end:200:0.5"]
                assert body.closed and response.is_closed

    asyncio.run(scenario())


@respx.mock
def test_async_stream_invalid_json_is_one_error_and_counts_zero():
    respx.post(CHAT).mock(return_value=httpx.Response(200, content=b"data: not json\n\n", headers=SSE_HEADERS))

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.chat.completions.create(model="m", messages=MSG, stream=True)
                with pytest.raises(StreamError, match="Invalid JSON"):
                    [c async for c in stream]
                await stream.aclose()
                assert sess.request_count == 0
                assert seen.events == ["request_start", "stream_start", "error:StreamError"]

    asyncio.run(scenario())


@respx.mock
def test_async_stream_error_event_mid_stream_is_one_error_and_counts_zero():
    content = _sse(_chunk("a"), {"error": {"message": "boom", "type": "server_error"}})
    respx.post(CHAT).mock(return_value=httpx.Response(200, content=content, headers=SSE_HEADERS))

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.chat.completions.create(model="m", messages=MSG, stream=True)
                with pytest.raises(StreamError, match="Stream error"):
                    [c async for c in stream]
                await stream.aclose()
                assert sess.request_count == 0
                assert seen.events == ["request_start", "stream_start", "chunk", "error:StreamError"]

    asyncio.run(scenario())


class _FailingBody(httpx.SyncByteStream):
    """Sends its first bytes (if any), then raises `error` while the stream is open."""

    def __init__(self, first: bytes, error: BaseException) -> None:
        self._first = first
        self._error = error
        self.closed = False

    def __iter__(self):
        if self._first:
            yield self._first
        raise self._error

    def close(self) -> None:
        self.closed = True


class _AsyncFailingBody(httpx.AsyncByteStream):
    """Async `_FailingBody`."""

    def __init__(self, first: bytes, error: BaseException) -> None:
        self._first = first
        self._error = error
        self.closed = False

    async def __aiter__(self):
        if self._first:
            yield self._first
        raise self._error

    async def aclose(self) -> None:
        self.closed = True


def _serve_sync(monkeypatch, response: httpx.Response) -> None:
    def stream_request(self, options, agentcc_params=None):
        return response

    monkeypatch.setattr(SyncBaseClient, "_stream_request", stream_request)


def _serve_async(monkeypatch, response: httpx.Response) -> None:
    async def stream_request(self, options, agentcc_params=None):
        return response

    monkeypatch.setattr(AsyncBaseClient, "_stream_request", stream_request)


def test_sync_stream_interrupted_during_iteration_is_stopped_early(monkeypatch):
    body = _FailingBody(_sse(_chunk("a"), done=False), KeyboardInterrupt())
    response = httpx.Response(200, headers=SSE_HEADERS, stream=body)
    _serve_sync(monkeypatch, response)
    seen = _StreamSeen()
    got: list = []
    with Gateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
        with gw.session(name="s") as sess:
            stream = gw.chat.completions.create(model="m", messages=MSG, stream=True)
            with pytest.raises(KeyboardInterrupt):  # propagated, not swallowed
                for chunk in stream:
                    got.append(chunk)
            stream.close()  # already closed by the interrupt: no second report

    assert len(got) == 1
    assert (sess.request_count, sess.total_cost) == (1, 0.5)
    assert seen.events == ["request_start", "stream_start", "chunk", "stream_end:1:early", "request_end:200:0.5"]
    assert body.closed and response.is_closed


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_a_stream_that_the_network_cuts_is_still_an_error(monkeypatch, mode):
    first, cut = _sse(_chunk("a"), done=False), httpx.ReadError("connection reset")
    seen = _StreamSeen()
    if mode == "sync":
        _serve_sync(monkeypatch, httpx.Response(200, headers=SSE_HEADERS, stream=_FailingBody(first, cut)))
        with Gateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw, gw.session(name="s") as sess:
            stream = gw.chat.completions.create(model="m", messages=MSG, stream=True)
            with pytest.raises(StreamError, match="Stream interrupted"):
                list(stream)
            stream.close()
    else:
        _serve_async(monkeypatch, httpx.Response(200, headers=SSE_HEADERS, stream=_AsyncFailingBody(first, cut)))

        async def scenario():
            async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw, gw.session(name="s") as sess:
                stream = await gw.chat.completions.create(model="m", messages=MSG, stream=True)
                with pytest.raises(StreamError, match="Stream interrupted"):
                    [chunk async for chunk in stream]
                await stream.aclose()
                return sess

        sess = asyncio.run(scenario())
    assert (sess.request_count, sess.total_cost) == (0, 0)
    assert seen.events == ["request_start", "stream_start", "chunk", "error:StreamError"]


def test_sync_cache_hit_interrupted_during_read_is_an_error_and_counts_zero(monkeypatch):
    body = _FailingBody(b"", KeyboardInterrupt())
    response = httpx.Response(200, headers={"content-type": "application/json", "x-agentcc-cost": "0.5"}, stream=body)
    _serve_sync(monkeypatch, response)
    seen = _StreamSeen()
    with Gateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
        with gw.session(name="s") as sess:
            with pytest.raises(KeyboardInterrupt):  # propagated, not swallowed
                gw.chat.completions.create(model="m", messages=MSG, stream=True)

    assert (sess.request_count, sess.total_cost) == (0, 0)
    assert seen.events == ["request_start", "error:StreamError"]
    assert body.closed and response.is_closed


# An error in the body after `response.completed` has been handed out is still raised to the
# caller, but the request is finished: it is counted and `on_error` does not fire.


def test_sync_responses_transport_error_after_completed_event_counts_once(monkeypatch):
    body = _FailingBody(_sse(*_RESPONSES_EVENTS, done=False), httpx.ReadError("connection reset"))
    response = httpx.Response(200, headers=RESPONSES_HEADERS, stream=body)
    _serve_sync(monkeypatch, response)
    seen = _StreamSeen()
    types: list = []
    with Gateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
        with gw.session(name="s") as sess:
            stream = gw.responses.create(model="m", input="q", stream=True)
            with pytest.raises(StreamError, match="Stream interrupted"):
                for event in stream:
                    types.append(event.type)
            stream.close()

    assert types == ["response.output_text.delta", "response.completed"]
    assert sess.request_count == 1
    assert seen.events == ["request_start", "stream_start", "chunk", "chunk", "stream_end:2", "request_end:200:0.1"]
    assert body.closed and response.is_closed


def test_async_responses_transport_error_after_completed_event_counts_once(monkeypatch):
    body = _AsyncFailingBody(_sse(*_RESPONSES_EVENTS, done=False), httpx.ReadError("connection reset"))
    response = httpx.Response(200, headers=RESPONSES_HEADERS, stream=body)
    _serve_async(monkeypatch, response)

    async def scenario():
        seen = _StreamSeen()
        types: list = []
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.responses.create(model="m", input="q", stream=True)
                with pytest.raises(StreamError, match="Stream interrupted"):
                    async for event in stream:
                        types.append(event.type)
                await stream.aclose()
                assert types == ["response.output_text.delta", "response.completed"]
                assert sess.request_count == 1
                assert seen.events == ["request_start", "stream_start", "chunk", "chunk", "stream_end:2", "request_end:200:0.1"]
                assert body.closed and response.is_closed

    asyncio.run(scenario())


_ERROR_AFTER_COMPLETED = _sse(*_RESPONSES_EVENTS, {"error": {"message": "boom", "type": "server_error"}}, done=False)


@respx.mock
def test_sync_responses_error_event_after_completed_event_counts_once():
    respx.post(f"{BASE}/v1/responses").mock(return_value=httpx.Response(200, content=_ERROR_AFTER_COMPLETED, headers=RESPONSES_HEADERS))
    seen = _StreamSeen()
    with Gateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
        with gw.session(name="s") as sess:
            stream = gw.responses.create(model="m", input="q", stream=True)
            with pytest.raises(StreamError, match="Stream error"):
                for _ in stream:
                    pass
            stream.close()

    assert sess.request_count == 1
    assert seen.events == ["request_start", "stream_start", "chunk", "chunk", "stream_end:2", "request_end:200:0.1"]


@respx.mock
def test_async_responses_error_event_after_completed_event_counts_once():
    respx.post(f"{BASE}/v1/responses").mock(return_value=httpx.Response(200, content=_ERROR_AFTER_COMPLETED, headers=RESPONSES_HEADERS))

    async def scenario():
        seen = _StreamSeen()
        async with AsyncGateway(api_key="k", base_url=BASE, callbacks=[seen]) as gw:
            async with gw.session(name="s") as sess:
                stream = await gw.responses.create(model="m", input="q", stream=True)
                with pytest.raises(StreamError, match="Stream error"):
                    async for _ in stream:
                        pass
                await stream.aclose()
                assert sess.request_count == 1
                assert seen.events == ["request_start", "stream_start", "chunk", "chunk", "stream_end:2", "request_end:200:0.1"]

    asyncio.run(scenario())
