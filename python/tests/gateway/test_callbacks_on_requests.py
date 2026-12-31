"""The built-in callbacks, attached to a client that sends requests."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fi.gateway import AgentCC, AsyncAgentCC, InternalServerError
from fi.gateway.callbacks.base import CallbackRequest
from fi.gateway.callbacks.custom_logger import AgentCCLogger
from fi.gateway.callbacks.json_logger import JSONLoggingCallbackHandler
from fi.gateway.callbacks.logging import MetricsCallback

BASE = "https://gateway.example.invalid"
MESSAGES = [{"role": "user", "content": "Hello"}]
USAGE = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
CHAT = {"id": "c", "object": "chat.completion", "created": 1, "model": "m-1", "choices": []}
CHUNK = {**CHAT, "object": "chat.completion.chunk"}


def _answer(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    if body["model"] == "broken":
        return httpx.Response(500, json={"error": {"message": "synthetic failure"}})
    if body.get("stream"):
        delta = {"index": 0, "delta": {"role": "assistant", "content": "Hi"}, "finish_reason": "stop"}
        events = [{**CHUNK, "choices": [delta]}, {**CHUNK, "usage": USAGE}]
        text = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=text)
    return httpx.Response(200, json=CHAT if body["model"] == "no-usage" else {**CHAT, "usage": USAGE})


def _sync(callback, **body) -> None:
    http = httpx.Client(transport=httpx.MockTransport(_answer))
    client = AgentCC(api_key="synthetic", base_url=BASE, http_client=http, callbacks=[callback], max_retries=0)
    result = client.chat.completions.create(messages=MESSAGES, **body)
    if body.get("stream"):
        list(result)


def _async(callback, **body) -> None:
    async def run() -> None:
        http = httpx.AsyncClient(transport=httpx.MockTransport(_answer))
        client = AsyncAgentCC(api_key="synthetic", base_url=BASE, http_client=http, callbacks=[callback], max_retries=0)
        result = await client.chat.completions.create(messages=MESSAGES, **body)
        if body.get("stream"):
            async for _ in result:
                pass

    asyncio.run(run())


BOTH = pytest.mark.parametrize("send", [_sync, _async], ids=["sync", "async"])


@BOTH
def test_metrics_add_up_the_tokens_of_answers_and_streams(send) -> None:
    metrics = MetricsCallback()
    send(metrics, model="m")
    send(metrics, model="m", stream=True)
    send(metrics, model="no-usage")
    assert (metrics.total_requests, metrics.total_tokens) == (3, 14)


def _responses(request: httpx.Request) -> httpx.Response:
    usage = {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}
    stored = {"id": "resp-1", "object": "response", "model": "m-1", "output": [], "usage": usage}
    if request.method == "GET":
        return httpx.Response(200, json=stored)
    events = [{"type": "response.created"}, {"type": "response.completed", "response": stored}]
    text = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=text)


@pytest.mark.parametrize("redact", [False, True], ids=["plain", "redacted"])
def test_metrics_count_a_responses_stream_once(redact) -> None:
    metrics, async_metrics = MetricsCallback(), MetricsCallback()
    make = {"api_key": "synthetic", "base_url": BASE, "max_retries": 0, "redact_messages": redact}

    http = httpx.Client(transport=httpx.MockTransport(_responses))
    client = AgentCC(**make, http_client=http, callbacks=[metrics])
    list(client.responses.create(model="m", input="Hello", stream=True))
    assert metrics.total_tokens == 7
    client.responses.retrieve("resp-1")  # its tokens are counted already

    async def run() -> None:
        http = httpx.AsyncClient(transport=httpx.MockTransport(_responses))
        client = AsyncAgentCC(**make, http_client=http, callbacks=[async_metrics])
        async for _ in await client.responses.create(model="m", input="Hello", stream=True):
            pass
        assert async_metrics.total_tokens == 7
        await client.responses.retrieve("resp-1")

    asyncio.run(run())
    for each in (metrics, async_metrics):
        assert (each.total_requests, each.total_tokens) == (2, 7)


def test_a_custom_logger_forgets_calls_that_never_end() -> None:
    logger = AgentCCLogger()
    requests = [CallbackRequest("POST", BASE, {}, None) for _ in range(10_050)]
    for request in requests:
        logger.on_request_start(request)
    assert len(logger._open_requests) == 10_000


@BOTH
def test_a_json_line_is_written_for_an_answer_without_usage(send, tmp_path) -> None:
    log = tmp_path / "requests.jsonl"
    send(JSONLoggingCallbackHandler(file_path=str(log)), model="no-usage")
    entry = json.loads(log.read_text())
    assert (entry["event"], entry["model"]) == ("request_complete", "m-1")
    assert entry["tokens"] == {"prompt": None, "completion": None}


class _Logger(AgentCCLogger):
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def log_pre_call(self, model, messages, kwargs) -> None:
        self.calls.append(("pre", model, messages, kwargs["model"]))

    def log_success(self, model, messages, response, start_time, end_time) -> None:
        text = response["choices"][0]["message"]["content"] if response["choices"] else None
        self.calls.append(("success", model, messages, text, 0 <= end_time - start_time < 60))

    def log_failure(self, model, messages, error, start_time, end_time) -> None:
        self.calls.append(("failure", model, messages, type(error), 0 <= end_time - start_time < 60))


@BOTH
def test_a_custom_logger_is_called_for_every_request(send) -> None:
    logger = _Logger()
    send(logger, model="m")
    send(logger, model="m", stream=True)
    with pytest.raises(InternalServerError):
        send(logger, model="broken")
    assert logger.calls == [
        ("pre", "m", MESSAGES, "m"),
        ("success", "m", MESSAGES, None, True),
        ("pre", "m", MESSAGES, "m"),
        ("success", "m", MESSAGES, "Hi", True),
        ("pre", "broken", MESSAGES, "broken"),
        ("failure", "broken", MESSAGES, InternalServerError, True),
    ]
    assert logger._open_requests == {}
