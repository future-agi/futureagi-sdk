"""Unit tests for client.traces.evaluate (sync & async)."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List

import httpx
import pytest
from fi.platform import (
    AsyncClient,
    AsyncScoreTracesTask,
    Client,
    ScoreTracesTask,
    TraceScore,
)

PROJECT_ID = "11111111-1111-1111-1111-111111111111"
TEMPLATE_ID = "22222222-2222-2222-2222-222222222222"
CONFIG_ID = "33333333-3333-3333-3333-333333333333"
TASK_ID = "44444444-4444-4444-4444-444444444444"
T1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
T2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
T3 = "cccccccc-cccc-cccc-cccc-cccccccccccc"
SPANS = {T1: "span-root-1", T2: "span-root-2", T3: "span-root-3"}


def _make_handler() -> tuple[Callable[[httpx.Request], httpx.Response], List[Dict[str, Any]]]:
    task_payloads: List[Dict[str, Any]] = []
    read_counts: Dict[str, int] = {}
    eval_seq: Dict[str, List[List[Dict[str, Any]]]] = {
        T1: [
            [],
            [{"eval_config_id": CONFIG_ID, "eval_name": "is_json", "status": "completed", "result": "Passed", "score": 1.0}],
        ],
        T2: [
            [],
            [{"eval_config_id": CONFIG_ID, "eval_name": "is_json", "status": "completed", "result": "Failed", "score": 0.0}],
        ],
        T3: [
            [],
            [{"eval_config_id": CONFIG_ID, "eval_name": "is_json", "status": "skipped", "skipped": True, "skipped_reason": "missing required input"}],
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/tracer/project/":
            return httpx.Response(200, json={"projects": [{"id": PROJECT_ID, "name": "demo-proj"}]})
        if request.method == "POST" and path == "/model-hub/eval-templates/list/":
            return httpx.Response(
                200,
                json={"result": {"items": [{"id": TEMPLATE_ID, "name": "is_json", "owner": "system"}]}},
            )
        if request.method == "GET" and path == f"/model-hub/eval-templates/{TEMPLATE_ID}/detail/":
            return httpx.Response(
                200,
                json={"result": {"id": TEMPLATE_ID, "name": "is_json", "required_keys": ["text"]}},
            )
        if request.method == "GET" and path == "/tracer/custom-eval-config/":
            return httpx.Response(200, json={"results": [], "next": None})
        if request.method == "POST" and path == "/tracer/custom-eval-config/":
            body = json.loads(request.content.decode())
            return httpx.Response(200, json={"id": CONFIG_ID, **body})
        if request.method == "POST" and path == "/tracer/eval-task/":
            body = json.loads(request.content.decode())
            task_payloads.append(body)
            return httpx.Response(200, json={"result": {"id": TASK_ID, "status": "running"}})
        if request.method == "GET" and path == f"/tracer/eval-task/{TASK_ID}/":
            return httpx.Response(200, json={"id": TASK_ID, "status": "completed"})
        if request.method == "GET" and path.startswith("/tracer/trace/"):
            tid = path.rstrip("/").split("/")[-1]
            idx = read_counts.get(tid, 0)
            read_counts[tid] = idx + 1
            rows_seq = eval_seq[tid]
            rows = rows_seq[min(idx, len(rows_seq) - 1)]
            return httpx.Response(
                200,
                json={
                    "result": {
                        "observation_spans": [
                            {
                                "observation_span": {
                                    "id": SPANS[tid],
                                    "parent_span_id": None,
                                    "start_time": "2026-12-10T10:00:00Z",
                                },
                                "eval_scores": rows,
                            }
                        ]
                    }
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    return handler, task_payloads


def test_traces_evaluate_sync_three_traces_with_failure_reason():
    handler, task_payloads = _make_handler()
    client = Client(
        api_key="test-key",
        secret_key="test-secret",
        base_url="https://api.test",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    scores = client.traces.evaluate(
        trace_ids=[T1, T2, T3],
        eval_template="is_json",
        project="demo-proj",
        poll_interval_s=0.01,
    )
    assert isinstance(scores, list)
    assert len(scores) == 3
    assert all(isinstance(s, TraceScore) for s in scores)
    assert [s.trace_id for s in scores] == [T1, T2, T3]
    assert scores[0].status == "completed" and scores[0].score == 1.0 and scores[0].passed is True
    assert scores[1].status == "completed" and scores[1].score == 0.0 and scores[1].passed is False
    assert scores[2].status == "failed" and scores[2].error == "skipped: missing required input"
    assert len(task_payloads) == 1
    assert task_payloads[0]["run_type"] == "historical"
    assert task_payloads[0]["filters"]["trace_id"] == [T1, T2, T3]


def test_traces_evaluate_sync_returns_task_handle_when_wait_false():
    handler, _ = _make_handler()
    client = Client(
        api_key="test-key",
        secret_key="test-secret",
        base_url="https://api.test",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    task = client.traces.evaluate(
        trace_ids=[T1, T2, T3],
        eval_template="is_json",
        project="demo-proj",
        wait=False,
    )
    assert isinstance(task, ScoreTracesTask)
    assert task.task_id == TASK_ID
    results = task.wait(poll_interval_s=0.01)
    assert len(results) == 3


def test_traces_evaluate_async_three_traces():
    handler, _ = _make_handler()

    async def _run():
        client = AsyncClient(
            api_key="test-key",
            secret_key="test-secret",
            base_url="https://api.test",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        task = await client.traces.evaluate(
            trace_ids=[T1, T2, T3],
            eval_template="is_json",
            project="demo-proj",
            wait=False,
        )
        assert isinstance(task, AsyncScoreTracesTask)
        scores = await task.wait(poll_interval_s=0.01)
        assert [s.status for s in scores] == ["completed", "completed", "failed"]
        assert scores[2].error == "skipped: missing required input"

    asyncio.run(_run())
