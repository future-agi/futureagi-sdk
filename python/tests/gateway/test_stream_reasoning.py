"""The reasoning of a model in a stream: on the chunks, in the final completion, and hidden by redact_messages."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from fi.gateway import AsyncGateway, Gateway
from fi.gateway._streaming import stream_chunk_builder
from fi.gateway.callbacks.base import CallbackHandler
from fi.gateway.types.chat.chat_completion_chunk import ChatCompletionChunk

MSG = [{"role": "user", "content": "q"}]


def _chunk(delta, finish=None):
    choice = {"index": 0, "delta": delta, "finish_reason": finish}
    return {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": [choice]}


def _deltas(name):
    return [{"role": "assistant", name: "let me "}, {name: "think"}, {"content": "42"}]


def _answer(name, cached=False):
    def answer(request):
        if cached or not json.loads(request.content).get("stream"):
            message = {"role": "assistant", "content": "42", name: "let me think"}
            choice = {"index": 0, "message": message, "finish_reason": "stop"}
            body = {"id": "c1", "object": "chat.completion", "created": 1, "model": "m", "choices": [choice]}
            return httpx.Response(200, json=body)
        events = [*(_chunk(delta) for delta in _deltas(name)), _chunk({}, "stop")]
        content = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content.encode())

    return httpx.MockTransport(answer)


def _stream(mode, transport, **options):
    """The chunks of one stream and the completion they add up to."""
    options = {"api_key": "test", "base_url": "https://gateway.test", **options}
    if mode == "sync":
        with httpx.Client(transport=transport) as http_client:
            client = Gateway(http_client=http_client, **options)
            stream = client.chat.completions.create(model="m", messages=MSG, stream=True)
            return list(stream), stream.completion

    async def scenario():
        async with httpx.AsyncClient(transport=transport) as http_client:
            client = AsyncGateway(http_client=http_client, **options)
            stream = await client.chat.completions.create(model="m", messages=MSG, stream=True)
            return [chunk async for chunk in stream], stream.completion

    return asyncio.run(scenario())


@pytest.mark.parametrize("name", ["reasoning_content", "reasoning"])
@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_reasoning_is_on_the_chunks_and_in_the_completion(mode, cached, name):
    chunks, completion = _stream(mode, _answer(name, cached))
    parts = [getattr(chunk.choices[0].delta, name, None) for chunk in chunks]
    assert parts == (["let me think"] if cached else ["let me ", "think", None, None])
    for built in (completion, stream_chunk_builder(chunks)):
        assert (getattr(built.choices[0].message, name), built.choices[0].message.content) == ("let me think", "42")


def test_the_final_message_of_a_stream_has_the_reasoning():
    with httpx.Client(transport=_answer("reasoning_content")) as http_client:
        client = Gateway(api_key="test", base_url="https://gateway.test", http_client=http_client)
        plain = client.chat.completions.create(model="m", messages=MSG).choices[0].message
        with client.chat.completions.stream(model="m", messages=MSG) as stream:
            assert stream.get_final_message() == plain


def test_a_completion_without_reasoning_has_no_such_field():
    completion = stream_chunk_builder([ChatCompletionChunk.model_validate(_chunk({"content": "42"}, "stop"))])
    assert "reasoning_content" not in completion.choices[0].message.model_dump()


def test_other_parts_of_a_delta_are_kept():
    delta = {"audio": {"data": "AA=="}, "reasoning_details": [{"type": "reasoning.text", "text": "t"}]}
    chunk = ChatCompletionChunk.model_validate(_chunk(delta))
    assert chunk.choices[0].delta.model_dump(exclude_none=True) == delta


def test_redact_messages_hides_the_reasoning_from_callbacks():
    seen = []

    class Seen(CallbackHandler):
        def on_stream_chunk(self, request, chunk):
            seen.append(chunk.model_dump_json())

        def on_stream_end(self, request, stream, completion):
            seen.append(completion.model_dump_json())

    for name in ("reasoning_content", "reasoning"):
        chunks, _ = _stream("sync", _answer(name), callbacks=[Seen()], redact_messages=True)
        assert getattr(chunks[1].choices[0].delta, name) == "think"
    assert len(seen) == 10
    assert not [text for text in seen if "think" in text or "let me" in text]
