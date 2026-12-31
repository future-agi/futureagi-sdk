"""Gateway cost and usage accounting for completed streams."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from fi.gateway import AsyncGateway, Gateway

BASE = "https://gateway.test"


def _mock_stream(path, *events, header_cost=None):
    headers = {"content-type": "text/event-stream"}
    if header_cost is not None:
        headers["x-agentcc-cost"] = str(header_cost)
    data = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
    return respx.post(f"{BASE}/v1/{path}").mock(return_value=httpx.Response(200, headers=headers, content=data.encode()))


@pytest.mark.parametrize(
    ("event_cost", "header_cost", "expected"),
    [(0.25, None, 0.25), (0.0, 0.5, 0.0), (None, 0.5, 0.5)],
)
@respx.mock
def test_chat_stream_credits_final_cost_once(event_cost, header_cost, expected):
    final = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": []}
    chunk = {**final, "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}]}
    if event_cost is not None:
        final["agentcc_metadata"] = {"cost": event_cost}
    route = _mock_stream("chat/completions", chunk, chunk, final, header_cost=header_cost)
    with Gateway(api_key="test", base_url=BASE) as gw, gw.session() as session:
        stream = gw.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}], stream=True)
        assert route.calls.last.request.headers["x-agentcc-include-metadata"] == "true"
        next(stream)
        next(stream)
        assert (gw.current_cost, session.request_count) == (0.0, 0)
        list(stream)
        stream.close()
        assert (gw.current_cost, session.total_cost, session.request_count) == (expected, expected, 1)


@respx.mock
def test_async_legacy_stream_credits_final_cost_once():
    event = {"id": "c1", "created": 1, "model": "m", "choices": [{"index": 0, "text": "hi", "finish_reason": "stop"}]}
    route = _mock_stream("completions", event, {**event, "choices": [], "agentcc_metadata": {"cost": 0.125}})

    async def scenario():
        async with AsyncGateway(api_key="test", base_url=BASE) as gw, gw.session() as session:
            stream = await gw.completions.create(model="m", prompt="hi", stream=True)
            assert [chunk.id async for chunk in stream] == ["c1"]
            await stream.aclose()
            assert (gw.current_cost, session.total_cost, session.request_count) == (0.125, 0.125, 1)

    asyncio.run(scenario())
    assert route.calls.last.request.headers["x-agentcc-include-metadata"] == "true"


@respx.mock
def test_responses_completed_usage_counts_in_session():
    usage = {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8}
    route = _mock_stream(
        "responses",
        {"type": "response.output_text.delta", "delta": "hi"},
        {"type": "response.completed", "response": {"id": "r1", "usage": usage}, "agentcc_metadata": {"cost": 0.25}},
    )

    async def scenario():
        async with AsyncGateway(api_key="test", base_url=BASE) as gw, gw.session() as session:
            stream = await gw.responses.create(model="m", input="hi", stream=True)
            assert [event.type async for event in stream] == ["response.output_text.delta", "response.completed"]
            assert (stream.usage.prompt_tokens, stream.usage.completion_tokens) == (5, 3)
            assert (session.request_count, session.total_tokens) == (1, 8)
            assert (gw.current_cost, session.total_cost) == (0.25, 0.25)

    asyncio.run(scenario())
    assert route.calls.last.request.headers["x-agentcc-include-metadata"] == "true"
