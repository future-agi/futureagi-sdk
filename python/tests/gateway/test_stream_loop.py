"""The usual loops over a stream, against answers built as the gateway builds them."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import respx

from fi.gateway import AsyncGateway, Gateway, StreamError
from fi.gateway.callbacks.base import CallbackHandler

BASE = "https://gateway.test"
MSG = [{"role": "user", "content": "hi"}]
USAGE = {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}
README = Path(__file__).parents[2] / "README.md"


def _chunk(content=None, finish=None, index=0, **extra):
    choice = {"index": index, "delta": {} if content is None else {"content": content}, "finish_reason": finish}
    return {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": [choice], **extra}


def _text_chunk(text="", finish=None):
    choice = {"index": 0, "text": text, "finish_reason": finish}
    return {"id": "t1", "object": "text_completion", "created": 1, "model": "m", "choices": [choice]}


def _gateway(*events, tail="data: [DONE]\n\n"):
    """The gateway sends the usage on the last chunk with a choice. Asked for usage or for metadata, it sends one more
    chunk instead, without a choice."""

    def answer(request):
        body = json.loads(request.content)
        metadata = request.headers.get("x-agentcc-include-metadata") == "true"
        sent = [json.loads(json.dumps(event)) for event in events]
        if metadata or (body.get("stream_options") or {}).get("include_usage"):
            final = {**sent[0], "choices": [], "usage": USAGE}
            if metadata:
                final["agentcc_metadata"] = {"cost": 0.25, "latency_ms": 3}
            sent.append(final)
        else:
            sent[-1]["usage"] = USAGE
        content = "".join(f"data: {json.dumps(event)}\n\n" for event in sent) + tail
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content.encode())

    respx.post(url__startswith=BASE).mock(side_effect=answer)


def _read(mode, resource="chat.completions", callbacks=None, **params):
    """Every chunk of one stream, the stream, and the client's cost."""
    params = {"model": "m", "stream": True, **({"messages": MSG} if resource == "chat.completions" else {"prompt": "hi"}), **params}
    if mode == "sync":
        with Gateway(api_key="test", base_url=BASE, callbacks=callbacks) as client:
            create = (client.chat.completions if resource == "chat.completions" else client.completions).create
            with create(**params) as stream:
                return list(stream), stream, client.current_cost

    async def scenario():
        async with AsyncGateway(api_key="test", base_url=BASE, callbacks=callbacks) as client:
            create = (client.chat.completions if resource == "chat.completions" else client.completions).create
            async with await create(**params) as stream:
                return [chunk async for chunk in stream], stream, client.current_cost

    return asyncio.run(scenario())


both = pytest.mark.parametrize("mode", ["sync", "async"])


@both
@respx.mock
def test_every_chunk_has_a_choice_and_the_last_one_has_usage_and_cost(mode):
    _gateway(_chunk("a"), _chunk("b"), _chunk(finish="stop"))
    seen = []

    class Seen(CallbackHandler):
        def on_stream_chunk(self, request, chunk):
            seen.append(len(chunk.choices))

        def on_stream_end(self, request, stream, completion):
            seen.append((stream.chunk_count, completion.usage.total_tokens))

    chunks, stream, cost = _read(mode, callbacks=[Seen()])
    assert [chunk.choices[0].delta.content or "" for chunk in chunks] == ["a", "b", ""]
    assert [chunk.usage and chunk.usage.total_tokens for chunk in chunks] == [None, None, 9]
    assert chunks[-1].choices[0].finish_reason == "stop"
    assert chunks[-1].agentcc_metadata == {"cost": 0.25, "latency_ms": 3}
    assert (stream.usage.total_tokens, stream.agentcc.cost, cost) == (9, 0.25, 0.25)
    assert seen == [1, 1, 1, (3, 9)]


@both
@respx.mock
def test_every_chunk_of_a_text_completion_has_a_choice(mode):
    _gateway(_text_chunk("a"), _text_chunk(finish="stop"))
    chunks, stream, cost = _read(mode, "completions")
    assert [chunk.choices[0].text for chunk in chunks] == ["a", ""]
    assert (chunks[-1].usage.total_tokens, stream.agentcc.cost, cost) == (9, 0.25, 0.25)


@both
@pytest.mark.parametrize(
    "asked",
    [
        {"stream_options": {"include_usage": True}},
        {"extra_body": {"stream_options": {"include_usage": True}}},
        {"extra_headers": {"X-AgentCC-Include-Metadata": "true"}},
    ],
)
@respx.mock
def test_a_caller_who_asks_for_the_final_chunk_gets_it(mode, asked):
    _gateway(_chunk("a"), _chunk(finish="stop"))
    chunks, _, cost = _read(mode, **asked)
    assert [len(chunk.choices) for chunk in chunks] == [1, 1, 0]
    assert (chunks[-1].usage.total_tokens, chunks[1].usage, cost) == (9, None, 0.25)


@both
@respx.mock
def test_chunks_keep_their_order_and_usage_comes_last(mode):
    _gateway(_chunk("a"), _chunk(finish="stop"), _chunk("b", index=1), _chunk(finish="length", index=1))
    chunks, _, _ = _read(mode, n=2)
    assert [(c.choices[0].index, c.choices[0].finish_reason) for c in chunks] == [(0, None), (1, None), (0, "stop"), (1, "length")]
    assert [c.usage is not None for c in chunks] == [False, False, False, True]


@both
@respx.mock
def test_usage_and_cost_are_kept_when_no_chunk_has_a_finish_reason(mode):
    _gateway(_chunk("a"))
    chunks, stream, cost = _read(mode)
    assert [chunk.choices[0].delta.content for chunk in chunks] == ["a"]
    assert (stream.usage.total_tokens, stream.completion.usage.total_tokens, cost) == (9, 9, 0.25)


@both
@pytest.mark.parametrize("tail", ['data: {"error": {"message": "boom"}}\n\n', "data: {bad\n\n", 'data: {"x": 1}\n\n'])
@respx.mock
def test_the_finish_chunk_is_handed_out_before_an_error(mode, tail):
    content = "".join(f"data: {json.dumps(event)}\n\n" for event in (_chunk("a"), _chunk(finish="stop"))) + tail
    answer = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content.encode())
    respx.post(url__startswith=BASE).mock(return_value=answer)
    seen = []

    async def scenario():
        async with AsyncGateway(api_key="test", base_url=BASE) as client:
            async for chunk in await client.chat.completions.create(model="m", messages=MSG, stream=True):
                seen.append(chunk.choices[0].finish_reason)

    with pytest.raises(StreamError):
        if mode == "async":
            asyncio.run(scenario())
        with Gateway(api_key="test", base_url=BASE) as client:
            for chunk in client.chat.completions.create(model="m", messages=MSG, stream=True):
                seen.append(chunk.choices[0].finish_reason)
    assert seen == [None, "stop"]


@respx.mock
def test_leaving_the_block_early_closes_the_response():
    _gateway(_chunk("a"), _chunk("b"), _chunk(finish="stop"))
    with Gateway(api_key="test", base_url=BASE) as client:
        with client.chat.completions.create(model="m", messages=MSG, stream=True) as stream:
            for _ in stream:
                break
        assert stream.response.is_closed


@respx.mock
def test_the_stream_example_of_the_readme(monkeypatch, capsys):
    monkeypatch.setenv("FI_GATEWAY_API_KEY", "test")
    monkeypatch.setenv("FI_GATEWAY_URL", BASE)
    _gateway(_chunk("a"), _chunk("b"), _chunk(finish="stop"))
    blocks = README.read_text(encoding="utf-8").split("```python\n")[1:]
    example = next(block for block in blocks if "def open_stream" in block).split("```")[0]
    exec(compile(example, "README.md", "exec"), {})
    assert capsys.readouterr().out == "ab"
