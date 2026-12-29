from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional
import pytest

from fi.platform.resources.experiments import (
    AsyncExperimentRun,
    AsyncExperiments,
    ExperimentRun,
    Experiments,
)


class _StubSyncTransport:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def raw(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        body: Any = None,
        decode: Any = None,
        unwrap: Any = None,
        options: Any = None,
    ) -> Any:
        self.calls.append({"method": method, "path": path, "query": query, "body": body})
        if path.endswith("/versions/"):
            return {"result": {"versions": [{"id": "ver-1"}]}}
        if path.endswith("/download/"):
            return b"id,output\n1,hello\n"
        if path.endswith("/trace-runs/"):
            return {"result": {"experiment_id": "exp-trace-1", "run_id": "run-trace-1", "status": "running"}}
        if path.endswith("/run-evaluations/"):
            return {"result": {"queued": True}}
        return {"result": {"id": "exp-1", "status": "completed"}}


class _StubAsyncTransport:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def raw(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        body: Any = None,
        decode: Any = None,
        unwrap: Any = None,
        options: Any = None,
    ) -> Any:
        self.calls.append({"method": method, "path": path, "query": query, "body": body})
        if path.endswith("/versions/"):
            return {"result": {"versions": [{"id": "ver-2"}]}}
        if path.endswith("/download/"):
            return b"id,output\n1,hello-async\n"
        if path.endswith("/trace-runs/"):
            return {"result": {"experiment_id": "exp-trace-2", "run_id": "run-trace-2", "status": "running"}}
        if path.endswith("/run-evaluations/"):
            return {"result": {"queued": True}}
        return {"result": {"id": "exp-2", "status": "completed"}}


def test_sync_run_on_traces_rescore_and_download(tmp_path: Path) -> None:
    transport = _StubSyncTransport()
    exps = Experiments(transport)  # type: ignore[arg-type]

    trace_res = exps.run_on_traces("ds-1", name="trace-exp", project_id="proj-1")
    assert trace_res["experiment_id"] == "exp-trace-1"
    assert transport.calls[-1]["path"] == "/model-hub/datasets/ds-1/trace-runs/"

    run = ExperimentRun(exps, {"experiment_id": "exp-trace-1", "run_id": "run-trace-1", "status": "running"})
    res = run.rescore(evaluation_ids=["eval-1"])
    assert res == {"queued": True}
    assert transport.calls[-1]["path"] == "/model-hub/experiments/exp-trace-1/run-evaluations/"

    out_file = tmp_path / "results.csv"
    written = run.download(out_file, format="csv")
    assert written == out_file
    assert out_file.read_bytes() == b"id,output\n1,hello\n"
    assert transport.calls[-1]["query"] == {"format": "csv"}

    raw_bytes = run.download(format="json")
    assert raw_bytes == b"id,output\n1,hello\n"
    assert transport.calls[-1]["query"] == {"format": "json"}


def test_experiment_rows_uses_zero_based_current_page_index() -> None:
    transport = _StubSyncTransport()
    exps = Experiments(transport)  # type: ignore[arg-type]
    run = ExperimentRun(exps, {"experiment_id": "exp-rows"})

    run.rows(page=1, page_size=25)
    assert transport.calls[-1]["query"] == {
        "current_page_index": 0,
        "page_size": 25,
    }
    run.rows(page=3, page_size=10)
    assert transport.calls[-1]["query"] == {
        "current_page_index": 2,
        "page_size": 10,
    }


@pytest.mark.asyncio
async def test_async_run_on_traces_rescore_and_download(tmp_path: Path) -> None:
    transport = _StubAsyncTransport()
    exps = AsyncExperiments(transport)  # type: ignore[arg-type]

    trace_res = await exps.run_on_traces("ds-2", name="trace-exp-async", project_id="proj-2")
    assert trace_res["experiment_id"] == "exp-trace-2"
    assert transport.calls[-1]["path"] == "/model-hub/datasets/ds-2/trace-runs/"

    run = AsyncExperimentRun(exps, {"experiment_id": "exp-trace-2", "run_id": "run-trace-2", "status": "running"})
    res = await run.rescore(evaluation_ids=["eval-2"])
    assert res == {"queued": True}
    assert transport.calls[-1]["path"] == "/model-hub/experiments/exp-trace-2/run-evaluations/"

    out_file = tmp_path / "results-async.csv"
    written = await run.download(out_file, format="csv")
    assert written == out_file
    assert out_file.read_bytes() == b"id,output\n1,hello-async\n"
    assert transport.calls[-1]["query"] == {"format": "csv"}


@pytest.mark.asyncio
async def test_async_experiment_rows_uses_zero_based_current_page_index() -> None:
    transport = _StubAsyncTransport()
    exps = AsyncExperiments(transport)  # type: ignore[arg-type]
    run = AsyncExperimentRun(exps, {"experiment_id": "exp-rows"})

    await run.rows(page=2, page_size=15)
    assert transport.calls[-1]["query"] == {
        "current_page_index": 1,
        "page_size": 15,
    }
