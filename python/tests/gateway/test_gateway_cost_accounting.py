"""Tests for gateway cost accounting, on_cost_update callbacks, and BudgetManager cap checks."""

from __future__ import annotations

import math

import pytest
import respx
from fi.gateway._budget import BudgetManager
from fi.gateway._client import AgentCC, AsyncAgentCC
from fi.gateway._exceptions import AgentCCError
from fi.gateway._session import Session
from fi.gateway.callbacks.base import CallbackHandler, CallbackRequest

CHAT_RESPONSE = {
    "id": "chatcmpl-cost-1",
    "object": "chat.completion",
    "created": 1709000000,
    "model": "gpt-4o",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
}

SSE_CHUNKS = (
    'data: {"id":"chatcmpl-s1","object":"chat.completion.chunk","created":1709000000,'
    '"model":"gpt-4o","choices":[{"index":0,"delta":{"role":"assistant","content":"hi"},"finish_reason":null}]}\n\n'
    'data: {"id":"chatcmpl-s1","object":"chat.completion.chunk","created":1709000000,'
    '"model":"gpt-4o","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
    '"usage":{"prompt_tokens":6,"completion_tokens":4,"total_tokens":10}}\n\n'
    "data: [DONE]\n\n"
)


class _CostRecorder(CallbackHandler):
    def __init__(self) -> None:
        self.updates: list[tuple[CallbackRequest, float, float]] = []

    def on_cost_update(self, request: CallbackRequest, cost: float, cumulative_cost: float) -> None:
        self.updates.append((request, cost, cumulative_cost))


class TestNonFiniteAndNegativeCostGuards:
    @pytest.mark.parametrize("bad_cost", ["nan", "inf", "-inf", "-0.25"])
    @respx.mock
    def test_sync_session_and_client_ignore_invalid_cost_header(self, bad_cost: str) -> None:
        respx.post("https://gateway.test/v1/chat/completions").respond(
            200,
            json=CHAT_RESPONSE,
            headers={"x-agentcc-cost": bad_cost},
        )
        recorder = _CostRecorder()
        client = AgentCC(api_key="sk-test", base_url="https://gateway.test", callbacks=[recorder])

        with client.session() as sess:
            client.chat.completions.create(
                model="gpt-4o",
                messages=[{"role": "user", "content": "hello"}],
            )

        assert sess.request_count == 1
        assert sess.total_tokens == 15
        assert sess.total_cost == 0.0
        assert math.isfinite(sess.total_cost)
        assert client.current_cost == 0.0
        assert recorder.updates == []

    @pytest.mark.parametrize("bad_cost", ["nan", "inf", "-inf", "-0.25"])
    @respx.mock
    @pytest.mark.asyncio
    async def test_async_session_and_client_ignore_invalid_cost_header(self, bad_cost: str) -> None:
        respx.post("https://gateway.test/v1/chat/completions").respond(
            200,
            json=CHAT_RESPONSE,
            headers={"x-agentcc-cost": bad_cost},
        )
        recorder = _CostRecorder()
        client = AsyncAgentCC(api_key="sk-test", base_url="https://gateway.test", callbacks=[recorder])

        async with client.session() as sess:
            await client.chat.completions.create(
                model="gpt-4o",
                messages=[{"role": "user", "content": "hello"}],
            )

        assert sess.request_count == 1
        assert sess.total_tokens == 15
        assert sess.total_cost == 0.0
        assert math.isfinite(sess.total_cost)
        assert client.current_cost == 0.0
        assert recorder.updates == []

    @pytest.mark.parametrize("bad_cost", ["nan", "inf", "-inf", "-1.0"])
    @respx.mock
    def test_sync_stream_ignores_invalid_cost_header(self, bad_cost: str) -> None:
        respx.post("https://gateway.test/v1/chat/completions").respond(
            200,
            content=SSE_CHUNKS.encode(),
            headers={"content-type": "text/event-stream", "x-agentcc-cost": bad_cost},
        )
        recorder = _CostRecorder()
        client = AgentCC(api_key="sk-test", base_url="https://gateway.test", callbacks=[recorder])

        with client.session() as sess:
            stream = client.chat.completions.create(
                model="gpt-4o",
                messages=[{"role": "user", "content": "hi"}],
                stream=True,
            )
            list(stream)

        assert sess.request_count == 1
        assert sess.total_cost == 0.0
        assert client.current_cost == 0.0
        assert recorder.updates == []

    @pytest.mark.parametrize("bad_cost", ["nan", "inf", "-inf", "-1.0"])
    @respx.mock
    @pytest.mark.asyncio
    async def test_async_stream_ignores_invalid_cost_header(self, bad_cost: str) -> None:
        respx.post("https://gateway.test/v1/chat/completions").respond(
            200,
            content=SSE_CHUNKS.encode(),
            headers={"content-type": "text/event-stream", "x-agentcc-cost": bad_cost},
        )
        recorder = _CostRecorder()
        client = AsyncAgentCC(api_key="sk-test", base_url="https://gateway.test", callbacks=[recorder])

        async with client.session() as sess:
            stream = await client.chat.completions.create(
                model="gpt-4o",
                messages=[{"role": "user", "content": "hi"}],
                stream=True,
            )
            async for _ in stream:
                pass

        assert sess.request_count == 1
        assert sess.total_cost == 0.0
        assert client.current_cost == 0.0
        assert recorder.updates == []

    def test_direct_track_cost_and_session_track_request_reject_invalid_values(self) -> None:
        client = AgentCC(api_key="sk-test", base_url="https://gateway.test")
        async_client = AsyncAgentCC(api_key="sk-test", base_url="https://gateway.test")
        sess = Session()

        for bad in (float("nan"), float("inf"), float("-inf"), -0.5, True):
            assert client._track_cost(bad) is None
            assert async_client._track_cost(bad) is None
            sess.track_request(cost=bad, tokens=5)

        assert client.current_cost == 0.0
        assert async_client.current_cost == 0.0
        assert sess.total_cost == 0.0
        assert sess.request_count == 5


class TestOnCostUpdateCallback:
    @respx.mock
    def test_sync_request_dispatches_on_cost_update_with_cumulative_cost(self) -> None:
        route = respx.post("https://gateway.test/v1/chat/completions")
        route.side_effect = [
            respx.MockResponse(200, json=CHAT_RESPONSE, headers={"x-agentcc-cost": "0.01"}),
            respx.MockResponse(200, json=CHAT_RESPONSE, headers={"x-agentcc-cost": "0.025"}),
            respx.MockResponse(200, json=CHAT_RESPONSE, headers={"x-agentcc-cost": "0.0"}),
            respx.MockResponse(200, json=CHAT_RESPONSE),
        ]
        recorder = _CostRecorder()
        client = AgentCC(
            api_key="sk-test",
            base_url="https://gateway.test",
            callbacks=[recorder],
            redact_messages=True,
        )

        for _ in range(4):
            client.chat.completions.create(
                model="gpt-4o",
                messages=[{"role": "user", "content": "secret text"}],
            )

        assert client.current_cost == pytest.approx(0.035)
        assert len(recorder.updates) == 2
        req1, cost1, cum1 = recorder.updates[0]
        req2, cost2, cum2 = recorder.updates[1]
        assert cost1 == pytest.approx(0.01)
        assert cum1 == pytest.approx(0.01)
        assert cost2 == pytest.approx(0.025)
        assert cum2 == pytest.approx(0.035)
        assert req1.body is not None
        assert req1.body["messages"][0]["content"] == "[REDACTED]"

    @respx.mock
    @pytest.mark.asyncio
    async def test_async_request_dispatches_on_cost_update(self) -> None:
        route = respx.post("https://gateway.test/v1/chat/completions")
        route.side_effect = [
            respx.MockResponse(200, json=CHAT_RESPONSE, headers={"x-agentcc-cost": "0.02"}),
            respx.MockResponse(200, json=CHAT_RESPONSE, headers={"x-agentcc-cost": "0.03"}),
        ]
        recorder = _CostRecorder()
        client = AsyncAgentCC(api_key="sk-test", base_url="https://gateway.test", callbacks=[recorder])

        await client.chat.completions.create(model="gpt-4o", messages=[{"role": "user", "content": "a"}])
        await client.chat.completions.create(model="gpt-4o", messages=[{"role": "user", "content": "b"}])

        assert client.current_cost == pytest.approx(0.05)
        assert len(recorder.updates) == 2
        assert recorder.updates[0][1:] == (pytest.approx(0.02), pytest.approx(0.02))
        assert recorder.updates[1][1:] == (pytest.approx(0.03), pytest.approx(0.05))

    @respx.mock
    def test_sync_stream_dispatches_on_cost_update(self) -> None:
        respx.post("https://gateway.test/v1/chat/completions").respond(
            200,
            content=SSE_CHUNKS.encode(),
            headers={"content-type": "text/event-stream", "x-agentcc-cost": "0.012"},
        )
        recorder = _CostRecorder()
        client = AgentCC(api_key="sk-test", base_url="https://gateway.test", callbacks=[recorder])

        stream = client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
        )
        list(stream)

        assert client.current_cost == pytest.approx(0.012)
        assert len(recorder.updates) == 1
        assert recorder.updates[0][1] == pytest.approx(0.012)
        assert recorder.updates[0][2] == pytest.approx(0.012)

    @respx.mock
    @pytest.mark.asyncio
    async def test_async_stream_dispatches_on_cost_update(self) -> None:
        respx.post("https://gateway.test/v1/chat/completions").respond(
            200,
            content=SSE_CHUNKS.encode(),
            headers={"content-type": "text/event-stream", "x-agentcc-cost": "0.018"},
        )
        recorder = _CostRecorder()
        client = AsyncAgentCC(api_key="sk-test", base_url="https://gateway.test", callbacks=[recorder])

        stream = await client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
        )
        async for _ in stream:
            pass

        assert client.current_cost == pytest.approx(0.018)
        assert len(recorder.updates) == 1
        assert recorder.updates[0][1] == pytest.approx(0.018)
        assert recorder.updates[0][2] == pytest.approx(0.018)


class TestBudgetManagerFractionalCap:
    def test_exact_fractional_user_cap_remains_valid_and_passes_check(self) -> None:
        budget = BudgetManager()
        budget.set_user_budget("alice", 0.3)
        for _ in range(3):
            budget.update_cost(0.1, user="alice")

        # 0.1 + 0.1 + 0.1 == 0.30000000000000004 in IEEE 754 float
        assert budget.is_valid_user("alice") is True
        budget.check_budget(0.0, user="alice")

        with pytest.raises(AgentCCError, match="User budget exceeded"):
            budget.check_budget(0.0001, user="alice")

        budget.update_cost(0.0001, user="alice")
        assert budget.is_valid_user("alice") is False

    def test_exact_fractional_global_cap_passes_check_and_rejects_overage(self) -> None:
        budget = BudgetManager(max_budget=0.3)
        for _ in range(3):
            budget.update_cost(0.1)

        budget.check_budget(0.0)
        with pytest.raises(AgentCCError, match="Budget exceeded"):
            budget.check_budget(0.0001)
