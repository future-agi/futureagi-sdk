"""Contract-fixture unit tests for experiment runs, sources, schedules, and handles."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from fi.experiments import A2ASource, AsyncExperiments, EvalMetric, Experiments


class _SyncFixtureTransport:
    def __init__(self, handler: Callable[[str, str, Any, Any], Any]) -> None:
        self.calls: List[Tuple[str, str, Any, Any]] = []
        self._handler = handler

    def raw(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        body: Any = None,
        unwrap: Any = None,
        decode: str = "json",
        options: Any = None,
    ) -> Any:
        del unwrap, decode, options
        self.calls.append((method, path, query, body))
        return self._handler(method, path, query, body)


class _AsyncFixtureTransport:
    def __init__(self, handler: Callable[[str, str, Any, Any], Any]) -> None:
        self.calls: List[Tuple[str, str, Any, Any]] = []
        self._handler = handler

    async def raw(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        body: Any = None,
        unwrap: Any = None,
        decode: str = "json",
        options: Any = None,
    ) -> Any:
        del unwrap, decode, options
        self.calls.append((method, path, query, body))
        return self._handler(method, path, query, body)


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("name,value,instead", [
    ("items", [{"row_id": "row-1", "output": "hello"}], "upload_results"),
    ("outputs", [], "upload_results"),
    ("scores", [{"name": "accuracy", "score": 0.95}], "run_evaluations"),
    ("judgements", [{"winner": "a"}], "pairwise_preference"),
    ("status", "completed", "finished run"),
    ("metadata", {"source": "ci"}, "upload_results"),
    ("label", "nightly", "does not take it"),
])
def test_record_run_refuses_what_the_server_does_not_take(name, value, instead, is_async) -> None:
    def no_request(*call: Any) -> Any:
        raise AssertionError(f"Unexpected call: {call}")

    with pytest.raises(ValueError, match=f"record_run.. cannot send '{name}'.*{instead}"):
        if is_async:
            asyncio.run(AsyncExperiments(_AsyncFixtureTransport(no_request)).record_run("exp-1", "run-1", **{name: value}))
        else:
            Experiments(_SyncFixtureTransport(no_request)).record_run("exp-1", "run-1", **{name: value})


@pytest.mark.parametrize("is_async", [False, True])
def test_record_run_sends_an_empty_body(is_async) -> None:
    seen: List[Tuple[str, str, Any]] = []

    def handler(method: str, path: str, query: Any, body: Any) -> Dict[str, Any]:
        seen.append((method, path, body))
        return {"status": True, "result": {"recorded": True, "run_id": "run-1"}}

    if is_async:
        res = asyncio.run(AsyncExperiments(_AsyncFixtureTransport(handler)).record_run("exp-1", "run-1", status=None))
    else:
        res = Experiments(_SyncFixtureTransport(handler)).record_run("exp-1", "run-1", status=None)
    assert res["recorded"] is True
    assert seen == [("POST", "/model-hub/experiments/v2/exp-1/runs/run-1/record/", {})]


def test_pairwise_strict_contract_and_trace_run_trace_ids_sync_and_async() -> None:
    def handler(method: str, path: str, query: Any, body: Any) -> Dict[str, Any]:
        if method == "GET" and path == "/model-hub/datasets/ds-1/versions/":
            return {"status": True, "result": {"versions": [{"id": "ver-1"}]}}
        if method == "POST" and path == "/model-hub/experiments/v2/exp-1/pairwise/judges/":
            return {"status": True, "result": {"job_id": "pj-1", "status": "completed"}}
        if method == "POST" and path == "/model-hub/datasets/ds-1/trace-runs/":
            return {"status": True, "result": {"trace_run_id": "tr-1", "status": "started"}}
        raise AssertionError(f"Unexpected call: {method} {path}")

    t_sync = _SyncFixtureTransport(handler)
    exps = Experiments(t_sync)

    # Strict pairwise-judge contract accepts only run_a, run_b, and judge_version.
    pj = exps.pairwise_judge(
        "exp-1",
        candidate_a="run-a",
        candidate_b="run-b",
        judge_template_id="judge-v1",
        row_ids=["r-1", "r-2"],
        trace_ids=["t-10", "t-11"],
    )
    assert pj["job_id"] == "pj-1"
    pj_body = t_sync.calls[0][3]
    assert pj_body == {
        "run_a": "run-a",
        "run_b": "run-b",
        "judge_version": "judge-v1",
    }

    calls_before = len(t_sync.calls)
    for start in (exps.create_trace_run, exps.run_on_traces):
        with pytest.raises(ValueError, match="cannot send 'trace_ids'.*project_id.*match_key"):
            start("ds-1", project_id="proj-1", trace_ids=["tr-a", "tr-b"])
    assert len(t_sync.calls) == calls_before
    tr = exps.create_trace_run("ds-1", project_id="proj-1")
    assert tr["trace_run_id"] == "tr-1"
    tr_body = next(c[3] for c in t_sync.calls if c[1] == "/model-hub/datasets/ds-1/trace-runs/")
    assert tr_body == {"dataset_version_id": "ver-1", "project_id": "proj-1", "match_key": "example_id"}

    async def _run_async() -> None:
        t_async = _AsyncFixtureTransport(handler)
        aexps = AsyncExperiments(t_async)
        apj = await aexps.pairwise_judge(
            "exp-1",
            run_a="run-a",
            run_b="run-b",
            judge_version="judge-v2",
            row_ids=["r-3"],
            trace_ids=["t-12"],
        )
        assert apj["job_id"] == "pj-1"
        assert t_async.calls[0][3] == {
            "run_a": "run-a",
            "run_b": "run-b",
            "judge_version": "judge-v2",
        }

        with pytest.raises(ValueError, match="cannot send 'trace_ids'"):
            await aexps.create_trace_run("ds-1", dataset_version_id="ver-9", trace_ids=["tr-c"])
        atr = await aexps.create_trace_run("ds-1", dataset_version_id="ver-9", project_id="proj-1")
        assert atr["trace_run_id"] == "tr-1"
        assert t_async.calls[1][3]["project_id"] == "proj-1"

    asyncio.run(_run_async())


def test_a2a_source_accepts_card_url_only_and_rejects_empty() -> None:
    src_kw = A2ASource(card_url="https://agent.example.invalid/.well-known/agent.json")
    assert src_kw.to_payload() == {
        "target_type": "a2a",
        "a2a": {"card_url": "https://agent.example.invalid/.well-known/agent.json"},
    }

    src_pos = A2ASource("https://agent.example.invalid/.well-known/agent.json")
    assert src_pos.to_payload() == src_kw.to_payload()

    with pytest.raises(ValueError, match="card_url or card"):
        A2ASource()

    with pytest.raises(ValueError, match="card_url or card"):
        A2ASource(card_url="   ")

    def handler(method: str, path: str, query: Any, body: Any) -> Dict[str, Any]:
        if method == "POST" and path == "/model-hub/experiments/v2/":
            return {"status": True, "result": {"experiment_id": "exp-a2a", "run_id": "run-a2a", "status": "STARTED"}}
        if method == "POST" and path == "/model-hub/datasets/ds-1/quick-tests/":
            return {"status": True, "result": {"experiment_id": "exp-qt", "run_id": "run-qt", "status": "STARTED"}}
        raise AssertionError(f"Unexpected call: {method} {path}")

    transport = _SyncFixtureTransport(handler)
    exps = Experiments(transport)

    handle = exps.run(
        name="a2a-card-url-only",
        dataset_id="ds-1",
        sources=[src_kw, {"card_url": "https://agent2.example.invalid/.well-known/agent.json"}],
        evaluations=[EvalMetric(template_id="tpl-1", name="quality")],
    )
    assert handle.experiment_id == "exp-a2a"
    assert handle.run_id == "run-a2a"
    assert transport.calls[0][3]["prompt_config"] == [
        {"target_type": "a2a", "a2a": {"card_url": "https://agent.example.invalid/.well-known/agent.json"}},
        {"target_type": "a2a", "a2a": {"card_url": "https://agent2.example.invalid/.well-known/agent.json"}},
    ]

    qt = exps.quick_test("ds-1", sources=[src_kw], row_id="row-1")
    assert qt.experiment_id == "exp-qt"
    assert qt.run_id == "run-qt"
    assert transport.calls[1][3]["config"] == {
        "kind": "a2a",
        "a2a": {"card_url": "https://agent.example.invalid/.well-known/agent.json"},
    }


def test_schedule_threshold_enforces_non_negative_integer_sync_and_async() -> None:
    seen: List[Dict[str, Any]] = []

    def handler(method: str, path: str, query: Any, body: Any) -> Dict[str, Any]:
        assert method == "PUT"
        assert path == "/model-hub/experiments/v2/exp-sched/schedule/"
        seen.append(body)
        return {"status": True, "result": body}

    exps = Experiments(_SyncFixtureTransport(handler))
    out_zero = exps.set_schedule("exp-sched", frequency="daily", threshold=0)
    assert out_zero["threshold"] == 0
    assert type(seen[0]["threshold"]) is int

    out_int = exps.set_schedule("exp-sched", frequency="weekly", weekday=2, threshold=80)
    assert out_int["threshold"] == 80
    assert type(seen[1]["threshold"]) is int
    assert seen[1]["weekday"] == 2

    for bad in (0.75, 0.925, -1, True):
        with pytest.raises(ValueError, match="non-negative integer"):
            exps.set_schedule("exp-sched", frequency="daily", threshold=bad)  # type: ignore[arg-type]
    assert len(seen) == 2

    async def _run_async() -> None:
        aexps = AsyncExperiments(_AsyncFixtureTransport(handler))
        out = await aexps.set_schedule("exp-sched", frequency="daily", threshold=90)
        assert out["threshold"] == 90
        assert type(seen[2]["threshold"]) is int

        for bad in (0.75, 0.925, -1, False):
            with pytest.raises(ValueError, match="non-negative integer"):
                await aexps.set_schedule("exp-sched", frequency="daily", threshold=bad)  # type: ignore[arg-type]
        assert len(seen) == 3

    asyncio.run(_run_async())


def test_start_wait_fetch_handle_preserves_experiment_and_run_ids_sync_and_async() -> None:
    def _make_handler() -> Callable[[str, str, Any, Any], Dict[str, Any]]:
        polls = {"n": 0}

        def handler(method: str, path: str, query: Any, body: Any) -> Dict[str, Any]:
            if method == "POST" and path == "/model-hub/experiments/v2/":
                return {
                    "status": True,
                    "result": {
                        "experiment_id": "exp-handle-42",
                        "run_id": "run-handle-99",
                        "name": "fixture-exp",
                        "status": "STARTED",
                        "dataset_id": "ds-1",
                    },
                }
            if method == "GET" and path == "/model-hub/experiments/v2/exp-handle-42/":
                polls["n"] += 1
                if polls["n"] == 1:
                    # Omit run_id on intermediate poll to verify handle preserves its distinct run_id.
                    return {"status": True, "result": {"id": "exp-handle-42", "status": "RUNNING"}}
                return {"status": True, "result": {"id": "exp-handle-42", "status": "COMPLETED"}}
            if method == "GET" and path == "/model-hub/experiments/v2/exp-handle-42/rows/":
                return {"status": True, "result": {"rows": [{"id": "row-1", "output": "ok"}], "total": 1}}
            if method == "GET" and path == "/model-hub/experiments/v2/exp-handle-42/stats/":
                return {"status": True, "result": {"pass_rate": 1.0}}
            if method == "GET" and path == "/model-hub/experiments/v2/exp-no-run/":
                return {"status": True, "result": {"id": "exp-no-run", "status": "COMPLETED"}}
            raise AssertionError(f"Unexpected call: {method} {path}")

        return handler

    # Sync start -> wait -> fetch (rows/stats) -> open
    exps = Experiments(_SyncFixtureTransport(_make_handler()))
    handle = exps.run(
        name="fixture-exp",
        dataset_id="ds-1",
        sources=[A2ASource(card_url="https://agent.example.invalid/.well-known/agent.json")],
        evaluations=[EvalMetric(template_id="tpl-1", name="acc")],
    )
    assert handle.experiment_id == "exp-handle-42"
    assert handle.id == "exp-handle-42"
    assert handle.run_id == "run-handle-99"

    waited = handle.wait(timeout=5.0, poll_interval=0.01, sleep_fn=lambda _: None)
    assert waited.status == "COMPLETED"
    assert waited.experiment_id == "exp-handle-42"
    assert waited.run_id == "run-handle-99"

    rows = waited.rows(page=1, page_size=25)
    assert rows["total"] == 1
    assert waited.stats()["pass_rate"] == 1.0

    opened = exps.open("exp-no-run")
    assert opened.experiment_id == "exp-no-run"
    assert opened.run_id == ""

    # Async start -> wait -> fetch -> open
    async def _run_async() -> None:
        aexps = AsyncExperiments(_AsyncFixtureTransport(_make_handler()))
        ahandle = await aexps.run(
            name="fixture-exp",
            dataset_id="ds-1",
            sources=[A2ASource(card_url="https://agent.example.invalid/.well-known/agent.json")],
            evaluations=[EvalMetric(template_id="tpl-1", name="acc")],
        )
        assert ahandle.experiment_id == "exp-handle-42"
        assert ahandle.run_id == "run-handle-99"

        async def _noop(_: float) -> None:
            return None

        awaited = await ahandle.wait(timeout=5.0, poll_interval=0.01, sleep_fn=_noop)
        assert awaited.status == "COMPLETED"
        assert awaited.experiment_id == "exp-handle-42"
        assert awaited.run_id == "run-handle-99"
        assert (await awaited.rows())["total"] == 1
        assert (await awaited.stats())["pass_rate"] == 1.0

        aopened = await aexps.open("exp-no-run")
        assert aopened.experiment_id == "exp-no-run"
        assert aopened.run_id == ""

    asyncio.run(_run_async())
