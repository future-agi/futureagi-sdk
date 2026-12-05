"""`current_cost` adds up the `x-agentcc-cost` of the client's finished requests."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from fi.gateway import AsyncGateway, Gateway

BASE = "https://gw.test"
MSG = [{"role": "user", "content": "hi"}]
COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": "gpt-4o-mini",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
}


def _sse(*events: dict, done: bool = True) -> bytes:
    lines = [f"data: {json.dumps(e)}\n\n" for e in events]
    if done:
        lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


def _chunk(text: str, finish: str | None = None) -> dict:
    return {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish}]}


def _priced(cost: str) -> httpx.Response:
    return httpx.Response(200, json=COMPLETION, headers={"x-agentcc-cost": cost})


def _gw(max_retries: int = 0) -> Gateway:
    return Gateway(api_key="sk-agentcc-x", base_url=BASE, max_retries=max_retries)


@respx.mock
def test_current_cost_adds_up_priced_calls_and_resets() -> None:
    respx.post(f"{BASE}/v1/chat/completions").mock(side_effect=[_priced("0.01"), _priced("0.02"), _priced("0.01")])
    gw = _gw()
    assert gw.current_cost == 0.0
    gw.chat.completions.create(model="m", messages=MSG)
    gw.chat.completions.create(model="m", messages=MSG)
    assert gw.current_cost == pytest.approx(0.03)

    gw.reset_cost()
    assert gw.current_cost == 0.0
    gw.chat.completions.create(model="m", messages=MSG)
    assert gw.current_cost == pytest.approx(0.01)


@respx.mock
def test_async_current_cost_adds_up_priced_calls_and_resets() -> None:
    respx.post(f"{BASE}/v1/chat/completions").mock(side_effect=[_priced("0.01"), _priced("0.02"), _priced("0.01")])

    async def scenario():
        gw = AsyncGateway(api_key="sk-agentcc-x", base_url=BASE, max_retries=0)
        await gw.chat.completions.create(model="m", messages=MSG)
        await gw.chat.completions.create(model="m", messages=MSG)
        assert gw.current_cost == pytest.approx(0.03)

        gw.reset_cost()
        assert gw.current_cost == 0.0
        await gw.chat.completions.create(model="m", messages=MSG)
        assert gw.current_cost == pytest.approx(0.01)

    asyncio.run(scenario())


def _priced_speech() -> httpx.Response:
    return httpx.Response(200, content=b"audio", headers={"content-type": "audio/mpeg", "x-agentcc-cost": "0.03"})


@respx.mock
def test_speech_counts_only_the_successful_response_cost() -> None:
    route = respx.post(f"{BASE}/v1/audio/speech").mock(side_effect=[
        httpx.Response(500, json={"error": {"message": "down"}}, headers={"x-agentcc-cost": "0.5", "retry-after": "0"}),
        _priced_speech(),
    ])
    with _gw(max_retries=1) as gw:
        assert gw.audio.speech.create(model="tts-1", input="hi", voice="alloy") == b"audio"
        assert route.call_count == 2
        assert gw.current_cost == pytest.approx(0.03)


@respx.mock
def test_async_speech_counts_response_cost() -> None:
    respx.post(f"{BASE}/v1/audio/speech").mock(return_value=_priced_speech())

    async def scenario():
        async with AsyncGateway(api_key="k", base_url=BASE, max_retries=0) as gw:
            audio = await gw.audio.speech.create(model="tts-1", input="hi", voice="alloy")
            assert audio == b"audio"
            assert gw.current_cost == pytest.approx(0.03)

    asyncio.run(scenario())


@pytest.mark.parametrize("cost", [None, "not-a-number", "nan", "inf", "-1"])
@respx.mock
def test_a_missing_or_unusable_cost_adds_nothing(cost: str | None) -> None:
    headers = {} if cost is None else {"x-agentcc-cost": cost}
    respx.post(f"{BASE}/v1/chat/completions").mock(return_value=httpx.Response(200, json=COMPLETION, headers=headers))
    gw = _gw()
    gw.chat.completions.create(model="m", messages=MSG)
    assert gw.current_cost == 0.0


@respx.mock
def test_a_call_in_a_session_counts_in_the_session_and_the_client() -> None:
    respx.post(f"{BASE}/v1/chat/completions").mock(return_value=_priced("0.01"))
    gw = _gw()
    with gw.session(name="s") as sess:
        gw.chat.completions.create(model="m", messages=MSG)
    assert sess.total_cost == pytest.approx(0.01)
    assert gw.current_cost == pytest.approx(0.01)


@respx.mock
def test_a_retried_call_counts_only_the_response_that_succeeded() -> None:
    route = respx.post(f"{BASE}/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(500, json={"error": {"message": "down"}}, headers={"x-agentcc-cost": "0.5", "retry-after": "0"}),
            _priced("0.01"),
        ]
    )
    gw = _gw(max_retries=1)
    gw.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 2
    assert gw.current_cost == pytest.approx(0.01)


@respx.mock
def test_a_stream_header_cost_is_counted_once_when_present() -> None:
    headers = {"content-type": "text/event-stream", "x-agentcc-cost": "0.5"}
    respx.post(f"{BASE}/v1/chat/completions").mock(return_value=httpx.Response(200, content=_sse(_chunk("a"), _chunk("b", "stop")), headers=headers))
    gw = _gw()
    stream = gw.chat.completions.create(model="m", messages=MSG, stream=True)
    assert gw.current_cost == 0.0  # counted when the stream finishes, not when it opens
    assert [c.choices[0].delta.content for c in stream] == ["a", "b"]
    assert gw.current_cost == 0.5
    stream.close()  # already closed by the end of the stream: not counted again
    assert gw.current_cost == 0.5


@respx.mock
def test_async_stream_cost_is_counted_once_on_finish() -> None:
    headers = {"content-type": "text/event-stream", "x-agentcc-cost": "0.25"}
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(200, content=_sse(_chunk("a"), _chunk("b", "stop")), headers=headers)
    )

    async def scenario():
        async with AsyncGateway(api_key="k", base_url=BASE, max_retries=0) as gw:
            stream = await gw.chat.completions.create(model="m", messages=MSG, stream=True)
            assert gw.current_cost == 0.0
            assert [c.choices[0].delta.content async for c in stream] == ["a", "b"]
            assert gw.current_cost == 0.25
            await stream.aclose()
            assert gw.current_cost == 0.25

    asyncio.run(scenario())
