"""Answers to a stream request that cannot be read, or hold no message, raise a ``StreamError`` that is also the error
earlier releases raised. JSON of another shape still raises pydantic's ``ValidationError``."""

from __future__ import annotations

import asyncio
import json
import pickle

import httpx
import pytest
from pydantic import ValidationError

from fi.gateway import AsyncGateway, Gateway, StreamError
from fi.gateway.callbacks.base import CallbackHandler

MSG = [{"role": "user", "content": "private question"}]
JSON = {"content-type": "application/json"}
EVENTS = {"content-type": "text/event-stream"}
DETAILS = {
    json.JSONDecodeError: ("msg", "doc", "pos", "lineno", "colno"),
    UnicodeDecodeError: ("encoding", "object", "start", "end", "reason"),
}


def _call(mode, scenario, content, headers, **options):
    """What `scenario(client, call)` raises; `call` finishes a request of either client."""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=content, headers=headers))
    options = {"api_key": "test", "base_url": "https://gateway.test", **options}
    with pytest.raises(Exception) as caught:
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
@pytest.mark.parametrize(
    "content", [b'{"id": ', b"", '{"id": "\u00e9"}'.encode("latin-1")], ids=["cut off", "empty", "not UTF-8"]
)
def test_a_json_answer_to_a_stream_request_that_cannot_be_read_is_a_stream_error(mode, content):
    with pytest.raises(ValueError) as before:
        json.loads(content)

    class Seen(CallbackHandler):
        def __init__(self):
            self.errors = []

        def on_error(self, request, error):
            self.errors.append(error)

    seen = Seen()
    caught = _call(mode, _first_chunk, content, JSON, callbacks=[seen])
    assert seen.errors == [caught]
    for error in (caught, pickle.loads(pickle.dumps(caught))):
        assert isinstance(error, StreamError) and isinstance(error, before.type)
        assert [getattr(error, name) for name in DETAILS[before.type]] == [
            getattr(before.value, name) for name in DETAILS[before.type]
        ]
        assert str(error) == f"The answer is not valid JSON: {before.value}"
    _call(mode, _first_chunk, content, JSON, callbacks=[seen], redact_messages=True)
    assert type(seen.errors[1]) is type(caught)
    assert getattr(seen.errors[1], "doc", "") == "" and getattr(seen.errors[1], "object", b"") == b""


@both
@pytest.mark.parametrize("scenario", [_final_text, _final_message])
def test_a_stream_without_a_message_is_a_stream_error(mode, scenario):
    caught = _call(mode, scenario, b"data: [DONE]\n\n", EVENTS)
    for error in (caught, pickle.loads(pickle.dumps(caught))):
        assert isinstance(error, StreamError) and isinstance(error, IndexError)
        assert str(error) == "The stream ended without a message"


@both
@pytest.mark.parametrize(
    ("scenario", "content"),
    [(_chat, b"[1]"), (_models, b"[1]"), (_first_chunk, b'{"choices": [{"index": "x"}]}')],
    ids=["chat", "models", "stream"],
)
def test_json_of_another_shape_raises_the_error_of_pydantic(mode, scenario, content):
    assert type(_call(mode, scenario, content, JSON)) is ValidationError
