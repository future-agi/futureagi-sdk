"""Offline tests for typed pre-send dispatch evidence on gateway connection errors."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fi.gateway import (
    AgentCC,
    APIConnectionError,
    APITimeoutError,
    AsyncAgentCC,
    _base_client,
)

REQUEST = {"model": "example/model", "messages": [{"role": "user", "content": "Hello"}]}
PRE_SEND = [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout]
UNKNOWN_TIMEOUT = [httpx.ReadTimeout, httpx.WriteTimeout]


@pytest.fixture
def sleeps(monkeypatch):
    recorded = []

    async def asleep(delay):
        recorded.append(delay)

    monkeypatch.setattr(
        _base_client,
        "time",
        SimpleNamespace(sleep=recorded.append, monotonic=_base_client.time.monotonic),
    )
    monkeypatch.setattr("anyio.sleep", asleep)
    return recorded


async def invoke(asynchronous: bool, streaming: bool, handler, retries: int):
    options = {
        "api_key": "synthetic-key",
        "base_url": "https://gateway.test",
        "max_retries": retries,
    }
    if asynchronous:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = AsyncAgentCC(http_client=http, **options)
            response = await client.chat.completions.create(**REQUEST, stream=streaming)
            return [chunk async for chunk in response] if streaming else response
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = AgentCC(http_client=http, **options)
        response = client.chat.completions.create(**REQUEST, stream=streaming)
        return list(response) if streaming else response


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("streaming", [False, True], ids=["json", "stream"])
@pytest.mark.parametrize("error_type", PRE_SEND + UNKNOWN_TIMEOUT)
async def test_connection_error_exposes_dispatch_evidence(
    asynchronous, streaming, error_type, sleeps
):
    calls = []

    def handler(request):
        calls.append(request)
        raise error_type("synthetic transport failure", request=request)

    with pytest.raises(APIConnectionError) as caught:
        await invoke(asynchronous, streaming, handler, retries=2)

    expected_attempts = 1 if streaming else 3
    assert len(calls) == expected_attempts
    assert len(sleeps) == expected_attempts - 1
    error = caught.value
    assert isinstance(error, APITimeoutError) == issubclass(
        error_type, httpx.TimeoutException
    )
    assert error.request_not_sent is (error_type in PRE_SEND)


class BrokenBody(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __iter__(self):
        raise httpx.ConnectError("synthetic failure after response headers")
        yield b""  # pragma: no cover

    async def __aiter__(self):
        raise httpx.ConnectError("synthetic failure after response headers")
        yield b""  # pragma: no cover


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_connection_class_after_headers_does_not_prove_pre_dispatch(
    asynchronous, sleeps
):
    calls = []

    async def async_handler(request):
        calls.append(request)
        trace = request.extensions.get("trace")
        if trace is not None:
            await trace("http11.receive_response_headers.started", {})
        return httpx.Response(503, stream=BrokenBody())

    def sync_handler(request):
        calls.append(request)
        trace = request.extensions.get("trace")
        if trace is not None:
            trace("http11.receive_response_headers.started", {})
        return httpx.Response(503, stream=BrokenBody())

    handler = async_handler if asynchronous else sync_handler
    with pytest.raises(APIConnectionError) as caught:
        await invoke(asynchronous, False, handler, retries=2)

    assert caught.value.request_not_sent is False


def success(streaming: bool) -> httpx.Response:
    if streaming:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"data: [DONE]\n\n",
        )
    return httpx.Response(
        200,
        json={
            "id": "synthetic-completion",
            "object": "chat.completion",
            "created": 0,
            "model": "example/model",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "ok"},
                }
            ],
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("streaming", [False, True], ids=["json", "stream"])
async def test_available_second_attempt_does_not_change_stream_policy(
    asynchronous, streaming, sleeps
):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("synthetic pre-dispatch failure", request=request)
        return success(streaming)

    if streaming:
        with pytest.raises(APIConnectionError) as caught:
            await invoke(asynchronous, streaming, handler, retries=2)
        assert len(calls) == 1
        assert sleeps == []
        assert caught.value.request_not_sent is True
    else:
        response = await invoke(asynchronous, streaming, handler, retries=2)
        assert response.choices[0].message.content == "ok"
        assert len(calls) == 2
        assert len(sleeps) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.ReadTimeout])
async def test_caller_retries_once_only_with_negative_dispatch_evidence(
    asynchronous, error_type, sleeps
):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise error_type("synthetic transport failure", request=request)
        return success(streaming=True)

    async def caller():
        try:
            return await invoke(asynchronous, True, handler, retries=0)
        except APIConnectionError as error:
            if error.request_not_sent is not True:
                raise
        return await invoke(asynchronous, True, handler, retries=0)

    if error_type is httpx.ConnectError:
        assert await caller() == []
        assert len(calls) == 2
    else:
        with pytest.raises(APITimeoutError):
            await caller()
        assert len(calls) == 1
    assert sleeps == []


@pytest.mark.parametrize("error_type", [APIConnectionError, APITimeoutError])
def test_constructed_connection_error_without_transport_evidence_is_false(error_type):
    error = error_type("synthetic failure")
    assert error.request_not_sent is False
