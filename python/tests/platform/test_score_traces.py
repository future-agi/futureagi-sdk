"""Unit tests for client.evals.score_traces (sync & async)."""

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
    ScoreTracesError,
    ScoreTracesTask,
    TraceScore,
)
from fi.platform.resources import evals as evals_module

PROJECT_ID = "11111111-1111-1111-1111-111111111111"
TEMPLATE_ID = "22222222-2222-2222-2222-222222222222"
CONFIG_ID = "33333333-3333-3333-3333-333333333333"
TASK_ID = "44444444-4444-4444-4444-444444444444"
TRACE_HEX = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
TRACE_UUID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
TRACE_UUID_2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
SPAN_ID = "span-root-1"
SPAN_ID_2 = "span-root-2"


def _make_mock_api(
    *,
    existing_configs: List[Dict[str, Any]] | None = None,
    trace_eval_sequence: Dict[str, List[Any]] | None = None,
    task_status: str = "completed",
    required_keys: List[str] | None = None,
) -> tuple[Callable[[httpx.Request], httpx.Response], List[tuple[str, str]]]:
    calls: List[tuple[str, str]] = []
    configs = list(existing_configs or [])
    read_counts: Dict[str, int] = {}
    seq = trace_eval_sequence or {
        TRACE_UUID: [
            [],  # initial before-snapshot
            [{"eval_config_id": CONFIG_ID, "eval_name": "is_json", "status": "completed", "result": "Passed", "score": 1.0}],
        ]
    }
    req_keys = ["text"] if required_keys is None else required_keys

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append((request.method, path))
        if request.method == "GET" and path == "/tracer/project/":
            return httpx.Response(200, json={"projects": [{"id": PROJECT_ID, "name": "my-app"}]})
        if request.method == "POST" and path == "/model-hub/eval-templates/list/":
            return httpx.Response(
                200,
                json={"result": {"items": [{"id": TEMPLATE_ID, "name": "is_json", "owner": "system"}]}},
            )
        if request.method == "GET" and path == f"/model-hub/eval-templates/{TEMPLATE_ID}/detail/":
            return httpx.Response(
                200,
                json={"result": {"id": TEMPLATE_ID, "name": "is_json", "required_keys": req_keys}},
            )
        if request.method == "GET" and path == "/tracer/custom-eval-config/":
            return httpx.Response(200, json={"results": configs, "next": None})
        if request.method == "POST" and path == "/tracer/custom-eval-config/":
            body = json.loads(request.content.decode())
            created = {"id": CONFIG_ID, **body}
            configs.append(created)
            return httpx.Response(200, json=created)
        if request.method == "POST" and path == "/tracer/eval-task/":
            body = json.loads(request.content.decode())
            assert body["run_type"] == "historical"
            assert body["row_type"] == "spans"
            assert body["evals"] == [CONFIG_ID]
            return httpx.Response(200, json={"result": {"id": TASK_ID, "status": "running"}})
        if request.method == "GET" and path == f"/tracer/eval-task/{TASK_ID}/":
            return httpx.Response(200, json={"id": TASK_ID, "status": task_status})
        if request.method == "GET" and path.startswith("/tracer/trace/"):
            tid = path.rstrip("/").split("/")[-1]
            span_id = SPAN_ID if tid == TRACE_UUID else SPAN_ID_2
            idx = read_counts.get(tid, 0)
            read_counts[tid] = idx + 1
            entries = seq.get(tid, [[]])
            item = entries[min(idx, len(entries) - 1)]
            if isinstance(item, int):
                return httpx.Response(item, json={"message": "lag"})
            return httpx.Response(
                200,
                json={
                    "result": {
                        "observation_spans": [
                            {
                                "observation_span": {
                                    "id": span_id,
                                    "parent_span_id": None,
                                    "start_time": "2026-12-09T10:00:00Z",
                                },
                                "eval_scores": item,
                            }
                        ]
                    }
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    return handler, calls


def test_score_traces_sync_end_to_end_and_dedup() -> None:
    handler, calls = _make_mock_api()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        scores = client.evals.score_traces(
            trace_ids=[TRACE_HEX, TRACE_UUID],
            eval_template="is_json",
            project="my-app",
            poll_interval_s=0.001,
            timeout_s=1.0,
        )

    assert len(scores) == 1
    s = scores[0]
    assert isinstance(s, TraceScore)
    assert s.trace_id == TRACE_UUID
    assert s.span_id == SPAN_ID
    assert s.eval_name == "is_json"
    assert s.config_id == CONFIG_ID
    assert s.task_id == TASK_ID
    assert s.status == "completed"
    assert s.result == "Passed"
    assert s.score == 1.0
    assert s.passed is True
    assert s.error is None
    assert ("POST", "/tracer/custom-eval-config/") in calls
    assert ("POST", "/tracer/eval-task/") in calls


def test_score_traces_sync_reuses_config_and_refuses_mismatch() -> None:
    existing = [
        {
            "id": CONFIG_ID,
            "name": "is_json",
            "project": PROJECT_ID,
            "eval_template": TEMPLATE_ID,
            "mapping": {"text": "output.value"},
            "config": {},
            "model": None,
        }
    ]
    handler, calls = _make_mock_api(existing_configs=existing)
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        scores = client.evals.score_traces(
            trace_ids=[TRACE_UUID],
            eval_template="is_json",
            project=PROJECT_ID,
            poll_interval_s=0.001,
        )
        assert scores[0].status == "completed"
        assert ("POST", "/tracer/custom-eval-config/") not in calls

        with pytest.raises(ScoreTracesError, match="different mapping"):
            client.evals.score_traces(
                trace_ids=[TRACE_UUID],
                eval_template="is_json",
                project=PROJECT_ID,
                mapping={"text": "input.value"},
            )


def test_score_traces_sync_wait_false_and_failed_task_and_lag() -> None:
    handler, _ = _make_mock_api(
        trace_eval_sequence={
            TRACE_UUID: [[], 503, [{"eval_config_id": CONFIG_ID, "status": "skipped", "skipped": True, "skipped_reason": "empty"}]],
            TRACE_UUID_2: [[], []],
        },
        task_status="failed",
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http, max_retries=0)
        task = client.evals.score_traces(
            trace_ids=[TRACE_UUID, TRACE_UUID_2],
            eval_template="is_json",
            project=PROJECT_ID,
            wait=False,
        )
        assert isinstance(task, ScoreTracesTask)
        first = task.results()
        assert first[0].status == "failed"
        assert first[0].error == "eval task failed"
        assert first[1].status == "failed"

        second = task.results()
        assert second[0].status == "failed"
        assert second[0].error == "skipped: empty"


# A row that every read returns: the old score of the trace, or an equal new one.
SAME_ROW = {"eval_config_id": CONFIG_ID, "eval_name": "is_json", "status": "completed", "result": "Passed", "score": 1.0}


NEW_ROW = {**SAME_ROW, "result": "Failed", "score": 0.0}
OLD_ERROR = {**SAME_ROW, "status": "errored", "error": True, "explanation": "provider timeout", "result": None, "score": None}
ALL_GOOD = {"success_count": 1, "errors_count": 0, "skipped_count": 0}
FAILED = {**ALL_GOOD, "success_count": 0, "errors_count": 1, "error_groups": [{"sample": "model not found", "count": 1}]}
MIXED = {**ALL_GOOD, "errors_count": 1}


def _score_again(mode, handler, log=None, *, trace_ids=(TRACE_UUID,), timeout_s=5.0) -> List[TraceScore]:
    def with_log(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tracer/eval-task/get_eval_task_logs/":
            assert request.url.params["eval_task_id"] == TASK_ID
            return httpx.Response(200, json={"result": log}) if log else httpx.Response(403, json={"message": "no"})
        return handler(request)

    transport = httpx.MockTransport(with_log)
    arguments: Dict[str, Any] = dict(
        trace_ids=list(trace_ids), eval_template="is_json", project=PROJECT_ID, poll_interval_s=0.001, timeout_s=timeout_s
    )
    keys: Dict[str, Any] = dict(api_key="k", secret_key="s", base_url="https://api.example.com")

    async def score_async() -> List[TraceScore]:
        async with httpx.AsyncClient(transport=transport) as http:
            return await AsyncClient(**keys, http_client=http).evals.score_traces(**arguments)

    if mode == "async":
        return asyncio.run(score_async())
    with httpx.Client(transport=transport) as http:
        return Client(**keys, http_client=http).evals.score_traces(**arguments)


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("old", [SAME_ROW, OLD_ERROR], ids=["old-score", "old-error"])
def test_an_old_row_that_is_still_there_after_the_task_is_not_its_result(mode, old, recwarn) -> None:
    # The task is completed at once, and its row can be read some seconds later.
    handler, _ = _make_mock_api(trace_eval_sequence={TRACE_UUID: [[old]] * 5 + [[NEW_ROW]]})
    [score] = _score_again(mode, handler, ALL_GOOD)
    assert (score.status, score.score, score.passed, score.confirmed) == ("completed", 0.0, False, True)
    assert not recwarn.list


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    ("log", "expected"),
    [
        (ALL_GOOD, ("completed", 1.0, False, None)),
        (FAILED, ("failed", None, True, "model not found")),
        ({**ALL_GOOD, "success_count": 0, "skipped_count": 1}, ("failed", None, True, "skipped")),
        (MIXED, ("pending", None, False, "The score on the trace is from before this task, and 1 evaluations of the task failed")),
        (None, ("pending", None, False, "the task log could not be read")),
    ],
    ids=["same-score-again", "failed", "skipped", "some-failed", "no-log"],
)
def test_a_row_that_never_changes_is_not_reported_as_a_new_score(monkeypatch, recwarn, mode, log, expected) -> None:
    monkeypatch.setattr(evals_module, "_SETTLE_S", 0.05)
    handler, _ = _make_mock_api(trace_eval_sequence={TRACE_UUID: [[SAME_ROW]]})
    [score] = _score_again(mode, handler, log)
    status, value, confirmed, error = expected
    assert (score.status, score.score, score.confirmed) == (status, value, confirmed)
    assert error in (score.error or "") if error else score.error is None
    unconfirmed = [item for item in recwarn.list if "could not be confirmed as new" in str(item.message)]
    assert len(unconfirmed) == (0 if confirmed else 1)
    assert all(item.filename == __file__ for item in unconfirmed)


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("status", ["running", "completed"])
def test_an_unchanged_row_stays_pending_until_the_rows_had_time_to_arrive(mode, status) -> None:
    handler, _ = _make_mock_api(trace_eval_sequence={TRACE_UUID: [[SAME_ROW]]}, task_status=status)
    [score] = _score_again(mode, handler, ALL_GOOD, timeout_s=0.05)
    assert (score.status, score.score) == ("pending", None)


def test_score_traces_validation_errors_before_any_request() -> None:
    calls: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        with pytest.raises(ScoreTracesError, match="at least one"):
            client.evals.score_traces(trace_ids=[], eval_template="is_json", project=PROJECT_ID)
        with pytest.raises(ScoreTracesError, match="not a trace id"):
            client.evals.score_traces(trace_ids=["bad-id"], eval_template="is_json", project=PROJECT_ID)
        with pytest.raises(ScoreTracesError, match="positive number"):
            client.evals.score_traces(trace_ids=[TRACE_UUID], eval_template="is_json", project=PROJECT_ID, timeout_s=0)
    assert calls == []


def test_score_traces_async_end_to_end() -> None:
    handler, _ = _make_mock_api(
        trace_eval_sequence={
            TRACE_UUID: [
                [],
                [{"eval_config_id": CONFIG_ID, "status": "running"}],
                [{"eval_config_id": CONFIG_ID, "eval_name": "is_json", "status": "completed", "result": False, "score": 0.0}],
            ]
        }
    )

    async def _run() -> List[TraceScore]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = AsyncClient(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
            task = await client.evals.score_traces(
                trace_ids=[TRACE_HEX],
                eval_template="is_json",
                project=PROJECT_ID,
                wait=False,
                poll_interval_s=0.001,
                timeout_s=1.0,
            )
            assert isinstance(task, AsyncScoreTracesTask)
            return await task.wait()

    scores = asyncio.run(_run())

    assert len(scores) == 1
    assert scores[0].status == "completed"
    assert scores[0].passed is False
    assert scores[0].score == 0.0
