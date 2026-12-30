"""Answers with a success status that are not what the endpoint answers raise an error of this package."""

from __future__ import annotations

import asyncio
import json
import pickle

import httpx
import pytest
from pydantic import ValidationError

from fi.gateway import AgentCCError, APIStatusError, AsyncGateway, Gateway, StreamError

MSG = [{"role": "user", "content": "private question"}]
JSON = {"content-type": "application/json"}
EVENTS = {"content-type": "text/event-stream"}


def _call(mode, scenario, content, headers):
    """What `scenario(client, call)` raises; `call` finishes a request of either client."""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=content, headers=headers))
    options = {"api_key": "test", "base_url": "https://gateway.test"}
    with pytest.raises(AgentCCError) as caught:
        if mode == "sync":
            with httpx.Client(transport=transport) as http_client:
                scenario(Gateway(http_client=http_client, **options), lambda value: value)
        loop = asyncio.new_event_loop()
        try:
            client = AsyncGateway(http_client=httpx.AsyncClient(transport=transport), **options)
            scenario(client, loop.run_until_complete)
        finally:
            loop.close()
    return caught.value


def _chat(client, call):
    return call(client.chat.completions.create(model="m", messages=MSG))


def _models(client, call):
    return call(client.models.list())


def _first_chunk(client, call):
    stream = call(client.chat.completions.create(model="m", messages=MSG, stream=True))
    return next(stream) if hasattr(stream, "__next__") else call(stream.__anext__())


def _final_text(client, call):
    return call(call(client.chat.completions.stream(model="m", messages=MSG)).get_final_text())


def _final_message(client, call):
    return call(call(client.chat.completions.stream(model="m", messages=MSG)).get_final_message())


both = pytest.mark.parametrize("mode", ["sync", "async"])


@both
@pytest.mark.parametrize("scenario", [_chat, _models])
def test_json_of_another_shape_is_a_status_error_with_the_answer(mode, scenario):
    error = _call(mode, scenario, b'["private text"]', {**JSON, "x-agentcc-request-id": "R1"})
    assert isinstance(error, APIStatusError) and isinstance(error, ValueError)
    assert (error.status_code, error.request_id, error.response.json()) == (200, "R1", ["private text"])
    assert "not as expected" in str(error) and "base_url" in str(error)
    assert "private" not in str(error)
    assert isinstance(error.__cause__, ValidationError)


@both
def test_the_error_names_the_field(mode):
    error = _call(mode, _chat, b'{"id": "c1", "object": "chat.completion", "created": 1, "model": "m"}', JSON)
    assert "choices: Field required" in str(error)


@both
@pytest.mark.parametrize(
    ("content", "said", "earlier"),
    [
        (b'{"id": ', "not valid JSON", json.JSONDecodeError),
        (b"[1]", "another structure", ValueError),
        (b'{"choices": [{"index": "x"}]}', "index: ", ValueError),
    ],
)
def test_a_json_answer_to_a_stream_request_that_is_unusable_is_a_stream_error(mode, content, said, earlier):
    error = _call(mode, _first_chunk, content, JSON)
    assert isinstance(error, StreamError) and isinstance(error, earlier)
    assert said in str(error)


@both
@pytest.mark.parametrize("scenario", [_final_text, _final_message])
def test_a_stream_without_a_message_is_a_stream_error(mode, scenario):
    error = _call(mode, scenario, b"data: [DONE]\n\n", EVENTS)
    assert isinstance(error, StreamError) and isinstance(error, IndexError)
    assert str(error) == "The stream ended without a message"


@pytest.mark.parametrize("scenario", [_chat, _final_text, _first_chunk])
def test_the_errors_can_be_pickled(scenario):
    error = _call("sync", scenario, b"[1]" if scenario is not _final_text else b"", JSON if scenario is not _final_text else EVENTS)
    copy = pickle.loads(pickle.dumps(error))
    assert (type(copy), str(copy)) == (type(error), str(error))
