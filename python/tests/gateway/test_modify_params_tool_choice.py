"""modify_params must not rewrite tool_choice or tools.

The gateway reads the OpenAI chat schema and translates tool_choice for Anthropic and Bedrock itself;
an Anthropic-native {"type": "any"} is dropped there, which made a required tool call optional.
The requests go through respx, so nothing reaches a network.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from fi.gateway import AsyncGateway, Gateway

BASE = "https://gw.test"
URL = f"{BASE}/v1/chat/completions"
MODEL = "claude-sonnet-4-20250514"
TOOLS = [{"type": "function", "function": {"name": "lookup_order", "parameters": {"type": "object"}}}]
MSG = [{"role": "user", "content": "Look up order 42"}]
HISTORY = [
    {"role": "user", "content": "Look up order 42"},
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "lookup_order", "arguments": "{}"}}],
    },
    {"role": "tool", "tool_call_id": "call_1", "content": "shipped"},
    {"role": "user", "content": "Thanks, just summarise it."},
]
COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": MODEL,
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
}
FUNCTION_CHOICE = {"type": "function", "function": {"name": "lookup_order"}}


def _sse() -> bytes:
    chunk = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": MODEL,
        "choices": [{"index": 0, "delta": {"content": "a"}, "finish_reason": "stop"}],
    }
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


def _sent(route) -> dict:
    return json.loads(route.calls[0].request.content)


def _mock(stream: bool):
    if stream:
        return respx.post(URL).mock(
            return_value=httpx.Response(200, content=_sse(), headers={"content-type": "text/event-stream"})
        )
    return respx.post(URL).mock(return_value=httpx.Response(200, json=COMPLETION))


def _call_sync(stream: bool, **kwargs):
    gw = Gateway(api_key="k", base_url=BASE, modify_params=True)
    result = gw.chat.completions.create(model=MODEL, stream=stream, **kwargs)
    if stream:
        list(result)


def _call_async(stream: bool, **kwargs):
    async def scenario():
        gw = AsyncGateway(api_key="k", base_url=BASE, modify_params=True)
        result = await gw.chat.completions.create(model=MODEL, stream=stream, **kwargs)
        if stream:
            async for _ in result:
                pass

    asyncio.run(scenario())


@pytest.mark.parametrize("call", [_call_sync, _call_async], ids=["sync", "async"])
@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
class TestToolChoiceReachesTheGatewayUnchanged:
    @respx.mock
    def test_required_stays_a_string(self, call, stream) -> None:
        route = _mock(stream)
        call(stream, messages=MSG, tools=TOOLS, tool_choice="required")
        body = _sent(route)
        assert body["tool_choice"] == "required"
        assert body["tools"] == TOOLS

    @respx.mock
    def test_none_keeps_the_tools_the_history_uses(self, call, stream) -> None:
        route = _mock(stream)
        call(stream, messages=HISTORY, tools=TOOLS, tool_choice="none")
        body = _sent(route)
        assert body["tool_choice"] == "none"
        assert body["tools"] == TOOLS
        assert body["messages"][1]["tool_calls"][0]["function"]["name"] == "lookup_order"

    @respx.mock
    def test_auto_stays_a_string(self, call, stream) -> None:
        route = _mock(stream)
        call(stream, messages=MSG, tools=TOOLS, tool_choice="auto")
        body = _sent(route)
        assert body["tool_choice"] == "auto"
        assert body["tools"] == TOOLS

    @respx.mock
    def test_function_choice_passes_through(self, call, stream) -> None:
        route = _mock(stream)
        call(stream, messages=MSG, tools=TOOLS, tool_choice=FUNCTION_CHOICE)
        body = _sent(route)
        assert body["tool_choice"] == FUNCTION_CHOICE
        assert body["tools"] == TOOLS
