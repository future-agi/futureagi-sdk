"""Unit tests for nullable avg_time handling on client.datasets.prompts.stats."""

from __future__ import annotations

import asyncio

import fi.platform as fp
import httpx
import pytest
from fi.platform._errors import ResponseValidationError

BASE = "http://backend.test"
DATASET_ID = "11111111-1111-4111-8111-111111111111"


def _mock_client(payload: dict, *, strict_responses: bool = True) -> fp.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/model-hub/dataset/{DATASET_ID}/run-prompt-stats/"
        return httpx.Response(200, json={"result": payload})

    return fp.Client(
        api_key="test-key",
        secret_key="test-secret",
        base_url=BASE,
        strict_responses=strict_responses,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _mock_async_client(payload: dict, *, strict_responses: bool = True) -> fp.AsyncClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/model-hub/dataset/{DATASET_ID}/run-prompt-stats/"
        return httpx.Response(200, json={"result": payload})

    return fp.AsyncClient(
        api_key="test-key",
        secret_key="test-secret",
        base_url=BASE,
        strict_responses=strict_responses,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def test_dataset_prompt_stats_accepts_null_and_numeric_avg_time():
    prompt_entry = {
        "id": "22222222-2222-4222-8222-222222222222",
        "name": "answer_llm",
        "input_token": 0,
        "output_token": 0,
        "total_token": 0,
    }
    for avg_time in (None, 0, 1.25):
        payload = {"avg_tokens": 0, "avg_cost": 0, "avg_time": avg_time, "prompts": [prompt_entry]}
        with _mock_client(payload, strict_responses=True) as client:
            stats = client.datasets.prompts.stats(DATASET_ID)
        assert stats.avg_time == avg_time
        assert stats.avg_tokens == 0
        assert [p.name for p in stats.prompts or []] == ["answer_llm"]


def test_async_dataset_prompt_stats_accepts_null_avg_time():
    payload = {"avg_tokens": 0, "avg_cost": 0, "avg_time": None, "prompts": []}

    async def run():
        async with _mock_async_client(payload, strict_responses=True) as client:
            return await client.datasets.prompts.stats(DATASET_ID)

    stats = asyncio.run(run())
    assert stats.avg_time is None
    assert stats.prompts == []


def test_dataset_prompt_stats_rejects_missing_avg_time_key_in_strict_mode():
    payload = {"avg_tokens": 0, "avg_cost": 0, "prompts": []}
    with _mock_client(payload, strict_responses=True) as client:
        with pytest.raises(ResponseValidationError, match="avg_time"):
            client.datasets.prompts.stats(DATASET_ID)
