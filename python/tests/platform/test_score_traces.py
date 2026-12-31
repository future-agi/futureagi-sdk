"""Unit tests for client.evals.score_traces (sync & async)."""

from __future__ import annotations

import asyncio
import json
import warnings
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
from fi.utils._eval_inputs import code_inputs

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


OUTPUT = {"output": "output.value"}
BOTH = {"output": "output.value", "input": "input.value"}
WHOLE_SPAN = {"run_config": {"data_injection": {"span_context": True}}}


def _code_evaluator(code: str) -> Dict[str, Any]:
    """The detail of a code evaluator. The platform finds its settings only in a function ``evaluate``."""
    settings = code_inputs(code, "python").settings if "evaluate" in code else {}
    schema = {key: {"default": value} for key, value in settings.items()}
    return {"code": code, "code_language": "python", "config": {"function_params_schema": schema} if schema else {}}


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("code,call,expected,warning", [
    ("def evaluate(output=None, input=None, limit=3, **kwargs): ...", {}, BOTH, None),
    ("def evaluate(): ...", {}, {}, None),
    ("def evaluate(output, reference): ...", {}, "needs a value for 'reference'", None),
    ("def evaluate(output, reference): ...", {"mapping": OUTPUT}, "needs a value for 'reference'", None),
    ("def evaluate(output, span_context): return span_context", {"mapping": OUTPUT, "config": WHOLE_SPAN}, OUTPUT, None),
    ("def evaluate(output, reference): ...", {"mapping": OUTPUT, "config": WHOLE_SPAN}, OUTPUT, "must take span_context or **kwargs"),
    # What the code reads and does not get.
    ("def evaluate(output, span_context=None): return span_context", {}, OUTPUT, "reads 'span_context', which has no value here. Pass config="),
    ("def evaluate(output, context): return context", {"mapping": OUTPUT}, OUTPUT, "reads 'context', and context[\"row\"] has only the inputs of the mapping"),
    ("def evaluate(output, context, **kwargs): return context", {"mapping": OUTPUT, "config": WHOLE_SPAN}, OUTPUT, "To read the span, take span_context"),
    ("def evaluate(output): return output", {"config": {"config": {"code": "x"}}}, OUTPUT, "runs the code of the evaluator, and not the code in config"),
    ("def evaluate(output, row_context=None): return row_context", {"mapping": OUTPUT}, OUTPUT, "reads 'row_context', which score_traces does not hand over"),
    ("def evaluate(output, session_context=None): return session_context", {}, OUTPUT, "reads 'session_context', which score_traces does not hand over"),
    ("def evaluate(output, strict=True): return strict", {"config": {"strict": False}}, OUTPUT, "The right place is config={'params': {'strict': False}}"),
    ("def evaluate(output, labels=['a']): return labels", {"mapping": OUTPUT}, OUTPUT, "runs with None for 'labels', and not with the default"),
    ("def evaluate(output, **kwargs): return kwargs['gold']", {}, OUTPUT, "without a value for 'gold'"),
    ("def evaluate(output, **kwargs): return kwargs['gold']", {"mapping": OUTPUT}, OUTPUT, "without a value for 'gold'"),
    ("def evaluate(output, **kwargs): return score(kwargs)", {}, OUTPUT, "can read inputs that it does not list"),
    ("def evaluate(output, **kwargs): return score(kwargs)", {"mapping": OUTPUT}, OUTPUT, None),
    ("def evaluate(output, word='a'): return word", {"config": {"params": {"word": ""}}}, OUTPUT, "runs with word='a'"),
    ("def main(output, limit=5): return limit", {}, OUTPUT, "no value for it. Give the value in config={\"params\": {...}}. Config 'is_json' exists now"),
    ("def main(output, limit=5): return limit", {"config": {"params": {"limit": 5}}}, OUTPUT, None),
    ("def evaluate(output, **kwargs): return output", {"mapping": OUTPUT, "config": {"params": {"limt": 5}}}, OUTPUT, "The call names 'limt'"),
    ("def evaluate(output, reference=None): ...", {}, OUTPUT, "without a value for 'reference'"),
    ("def evaluate(output, reference=None): ...", {"mapping": OUTPUT}, OUTPUT, None),
    ("def evaluate(output, input): ...", {"mapping": BOTH}, BOTH, None),
    ("def evaluate(input, output, expected, context, **kwargs): return bool(output)", {"mapping": OUTPUT}, OUTPUT, None),
    ("def evaluate(output, expected): return output == expected", {"mapping": OUTPUT}, "needs a value for 'expected'", None),
    ("def evaluate(output, reference): ...", {"config": {"params": {"reference": "a"}}}, OUTPUT, None),
    ("def evaluate(output, reference): ...", {"mapping": OUTPUT, "config": {"params": {"reference": "a"}}}, OUTPUT, None),
    ("def evaluate(**kwargs): return kwargs", {}, {}, "cannot be read from its code"),
    ("def evaluate(**kwargs): return kwargs", {"mapping": OUTPUT}, OUTPUT, None),
    ("def evaluate(:", {"mapping": OUTPUT}, OUTPUT, None),
    ("def evaluate(text='', limit=3): ...", {}, {"text": "output.value"}, "default for 'text', and there is a value in the span"),
    ("def evaluate(text='', limit=3): ...", {"config": {"params": {"text": "x"}}}, {}, None),
    ("def evaluate(text='', limit=3): ...", {"mapping": {}}, {}, None),
    # The code expects that this one can be missing.
    ("def evaluate(output, expected, **kwargs): return expected is None or output == expected", {}, OUTPUT, "without a value for 'expected'"),
    ("def evaluate(output, expected, **kwargs): return expected is None or output == expected", {"mapping": OUTPUT}, OUTPUT,
     "without a value for 'expected'"),
    # The function would fail on a key that it does not take.
    ("def evaluate(output): return bool(output)", {"mapping": BOTH}, OUTPUT, "has no input 'input'"),
    ("def evaluate(output): return bool(output)", {"mapping": BOTH, "config": WHOLE_SPAN}, OUTPUT, "has no input 'input'"),
])
def test_score_traces_never_leaves_out_a_required_input(code, call, expected, warning, is_async) -> None:
    handler, calls = _make_mock_api(required_keys=[])
    sent: List[Dict[str, Any]] = []

    def with_code(request: httpx.Request) -> httpx.Response:
        response = handler(request)
        if request.url.path.endswith("/detail/"):
            return httpx.Response(200, json={"result": {**response.json()["result"], **_code_evaluator(code)}})
        if (request.method, request.url.path) == ("POST", "/tracer/custom-eval-config/"):
            sent.append(json.loads(request.content))
        return response

    transport = httpx.MockTransport(with_code)
    settings: Dict[str, Any] = {"api_key": "k", "secret_key": "s", "base_url": "https://api.example.com"}
    call = {"trace_ids": [TRACE_UUID], "eval_template": "is_json", "project": PROJECT_ID, "wait": False, **call}

    async def score_async() -> None:
        async with httpx.AsyncClient(transport=transport) as http:
            await AsyncClient(**settings, http_client=http).evals.score_traces(**call)

    def score() -> None:
        if is_async:
            asyncio.run(score_async())
            return
        with httpx.Client(transport=transport) as http:
            Client(**settings, http_client=http).evals.score_traces(**call)

    if isinstance(expected, str):
        with pytest.raises(ScoreTracesError, match=expected):
            score()
        assert not [path for method, path in calls if method == "POST" and path.startswith("/tracer/")]
        return
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        score()
    assert sent[0]["mapping"] == expected
    messages = [str(item.message) for item in caught if item.category is UserWarning]
    assert len(messages) == (1 if warning else 0)
    assert not warning or warning in messages[0]


def test_score_traces_keeps_a_mapping_that_cannot_be_checked() -> None:
    handler, _ = _make_mock_api()

    def without_detail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "no"}) if request.url.path.endswith("/detail/") else handler(request)

    with httpx.Client(transport=httpx.MockTransport(without_detail)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        with pytest.warns(UserWarning, match="could not be checked"):
            client.evals.score_traces(
                trace_ids=[TRACE_UUID], eval_template="is_json", project=PROJECT_ID, mapping={"text": "output.value"}, wait=False
            )


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("code,call,params,lacking", [
    ("def evaluate(output, limit=5, strict=True): ...", {}, {"limit": 5}, "'strict'"),
    ("def evaluate(output, limit=5, strict=True): ...", {}, {"limit": 5, "strict": True}, None),
    ("def evaluate(output, limit=5, strict=True): ...", {}, {"limit": 5, "strict": False}, "strict=False"),
    ("def evaluate(output, limit=5): ...", {}, None, "'limit'"),
    ("def evaluate(output, limit=5): ...", {}, {"limit": None}, "limit=None"),
    ("def evaluate(output, limit=None): ...", {}, {"limit": 5}, "Eval template 'is_json' runs with limit=5, which does not come"),
    ("def evaluate(output, **kwargs): return kwargs.get('limit')", {}, {"limit": 5}, "Eval template 'is_json' runs with limit=5, which does not come"),
    ("def evaluate(output, limit=5): ...", {}, {"limit": 9}, "limit=9, which does not come from this call"),
    ("def evaluate(output, limit=5): ...", {"config": {"params": {"limit": 9}}}, {"limit": 9}, None),
    # The same call again: the platform has filled in the other setting.
    ("def evaluate(output, limit=5, strict=True): ...", {"config": {"params": {"limit": 9}}}, {"limit": 9, "strict": True}, None),
    ("def evaluate(output, limit=0.5): ...", {"config": {"params": {"limit": 7}}}, {"limit": 7.0}, None),
    ("def evaluate(output, limit=5): ...", {"mapping": {**OUTPUT, "limit": "limit"}}, None, None),
    ("def evaluate(output): ...", {}, None, None),
])
def test_a_config_from_before_a_setting_of_the_evaluator_is_named(code, call, params, lacking, is_async) -> None:
    """The runner gives the code None for the setting. The config may be used elsewhere, so it is not changed."""
    config = {"id": CONFIG_ID, "name": "is_json", "project": PROJECT_ID, "eval_template": TEMPLATE_ID, "model": None,
              "mapping": call.get("mapping", OUTPUT), "config": {} if params is None else {"params": params}}
    handler, calls = _make_mock_api(existing_configs=[config], required_keys=[])

    def with_code(request: httpx.Request) -> httpx.Response:
        response = handler(request)
        if request.url.path.endswith("/detail/"):
            return httpx.Response(200, json={"result": {**response.json()["result"], **_code_evaluator(code)}})
        return response

    transport = httpx.MockTransport(with_code)
    settings: Dict[str, Any] = {"api_key": "k", "secret_key": "s", "base_url": "https://api.example.com"}
    call = {"trace_ids": [TRACE_UUID], "eval_template": "is_json", "project": PROJECT_ID, "wait": False, **call}

    async def score_async() -> None:
        async with httpx.AsyncClient(transport=transport) as http:
            await AsyncClient(**settings, http_client=http).evals.score_traces(**call)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        if is_async:
            asyncio.run(score_async())
        else:
            with httpx.Client(transport=transport) as http:
                Client(**settings, http_client=http).evals.score_traces(**call)
    said = [str(item.message) for item in caught if "runs with " in str(item.message)]
    assert len(said) == (1 if lacking else 0) and (not lacking or lacking in said[0] and "config_name" in said[0])
    assert ("POST", "/tracer/custom-eval-config/") not in calls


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
