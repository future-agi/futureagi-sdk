"""Regression tests for max_credits serialization on simulation environment runs."""

from __future__ import annotations

import asyncio
import json

import httpx
from fi.platform import AsyncClient, Client

BASE = "https://backend.test"
ENV_ID = "env-123"
RUN_PATH = f"/simulate/api/harness-environments/{ENV_ID}/run/"
PLAN_PATH = f"/simulate/api/harness-environments/{ENV_ID}/run-plan/"


def _run_response(max_credits: int | None = None) -> dict[str, object]:
    payload: dict[str, object] = {
        "job_id": "job-1",
        "test_execution_id": "te-1",
        "status": "queued",
    }
    if max_credits is not None:
        payload["max_credits"] = max_credits
    return payload


def test_simulation_environments_run_serializes_max_credits():
    captured: list[tuple[str, str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append((request.method, request.url.path, body))
        return httpx.Response(200, json=_run_response(body.get("max_credits")))

    client = Client(
        api_key="k",
        secret_key="s",
        base_url=BASE,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=0,
    )
    started = client.simulation.environments.run(ENV_ID, trials=1, max_credits=2)
    assert started.test_execution_id == "te-1"
    assert captured == [("POST", RUN_PATH, {"trials": 1, "max_credits": 2})]

    captured.clear()
    client.simulation.environments.run(ENV_ID, trials=1)
    assert captured == [("POST", RUN_PATH, {"trials": 1})]
    assert "max_credits" not in captured[0][2]


def test_async_simulation_environments_run_serializes_max_credits():
    async def _run() -> None:
        captured: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured.append((request.method, request.url.path, body))
            return httpx.Response(200, json=_run_response(body.get("max_credits")))

        client = AsyncClient(
            api_key="k",
            secret_key="s",
            base_url=BASE,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            max_retries=0,
        )
        try:
            started = await client.simulation.environments.run(ENV_ID, trials=1, max_credits=2)
            assert started.test_execution_id == "te-1"
            assert captured == [("POST", RUN_PATH, {"trials": 1, "max_credits": 2})]
        finally:
            await client.aclose()

    asyncio.run(_run())


def test_simulation_environments_run_plan_returns_cost_estimate():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == PLAN_PATH
        return httpx.Response(
            200,
            json={
                "runnable": True,
                "trials": 2,
                "calls": 10,
                "cost": {
                    "available": True,
                    "low": 12.5,
                    "high": 18.0,
                    "basis_runs": 3,
                    "max_allowed": 500,
                },
            },
        )

    client = Client(
        api_key="k",
        secret_key="s",
        base_url=BASE,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=0,
    )
    plan = client.simulation.environments.run_plan(ENV_ID, trials=2)
    assert plan.runnable is True
    assert plan.cost is not None
    assert plan.cost.available is True
    assert plan.cost.low == 12.5
    assert plan.cost.high == 18.0
    assert plan.cost.max_allowed == 500
