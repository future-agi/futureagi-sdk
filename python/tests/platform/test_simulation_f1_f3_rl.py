"""RL v1 operations on client.simulation, against an in-process httpx MockTransport (no backend)."""

from __future__ import annotations

import asyncio
import json

import fi.platform as fp
import httpx
import pytest

BASE = "http://backend.test"
EVAL_ID = "33333333-3333-4333-8333-33333333333a"
RUN_ID = "44444444-4444-4444-8444-44444444444a"
RL = "/simulate/api/rl/v1/"


def _client(sent: list[httpx.Request], status: int = 200) -> fp.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, json={"status": True, "result": {}})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    return fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=http)


def _async_client(sent: list[httpx.Request], status: int = 200) -> fp.AsyncClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, json={"status": True, "result": {}})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=http)


CASES = [
    (
        lambda c: c.simulation.rl.evaluations.create(
            checkpoint_id="ckpt-1", mode="hosted_agent", policy={"kind": "openai"}, env_name="deals-desk", trials=2
        ),
        "POST",
        RL + "evaluations/",
        {"checkpoint_id": "ckpt-1", "mode": "hosted_agent", "policy": {"kind": "openai"}, "env_name": "deals-desk", "trials": 2},
        {},
        202,
    ),
    (
        lambda c: c.simulation.rl.evaluations.get(EVAL_ID),
        "GET",
        RL + f"evaluations/{EVAL_ID}/",
        None,
        {},
        200,
    ),
    (
        lambda c: c.simulation.rl.runs.create(
            policy={"kind": "openai"}, env_name="deals-desk", task_specs=["t1"], trials=1
        ),
        "POST",
        RL + "runs/",
        {"policy": {"kind": "openai"}, "env_name": "deals-desk", "task_specs": ["t1"], "trials": 1},
        {},
        201,
    ),
    (
        lambda c: c.simulation.rl.runs.episodes(RUN_ID),
        "GET",
        RL + f"runs/{RUN_ID}/episodes/",
        None,
        {},
        200,
    ),
]


@pytest.mark.parametrize("call,method,path,body,query,status", CASES)
def test_each_operation_sends_its_method_path_query_and_body(call, method, path, body, query, status):
    sent: list[httpx.Request] = []
    call(_client(sent, status))
    request = sent[0]
    assert (request.method, request.url.path) == (method, path)
    assert dict(request.url.params) == query
    if body is None:
        assert request.content in (b"", b"{}")
    else:
        assert json.loads(request.content or b"{}") == body


def test_async_client_matches_sync_for_every_operation():
    async def run_all():
        sent: list[httpx.Request] = []
        client = _async_client(sent)
        for call, *_ in CASES:
            await call(client)
        return sent

    sent = asyncio.run(run_all())
    assert [(r.method, r.url.path) for r in sent] == [(c[1], c[2]) for c in CASES]
