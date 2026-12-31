"""Tests for Python runner trace IDs/URLs and ExperimentRun trace URL/open helpers."""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from fi.experiments.__main__ import main as experiments_cli_main
from fi.platform._errors import NotFoundError
from fi.platform.resources.experiments import (
    AsyncExperimentRun,
    AsyncExperiments,
    ExperimentRun,
    Experiments,
)


ROW_1 = "00000000-0000-4000-8000-000000000001"
ROW_2 = "00000000-0000-4000-8000-000000000002"


def _install_fake_tracer(monkeypatch) -> list[dict]:
    """A configured OpenTelemetry tracer; returns the recorded spans' ids and attributes."""
    spans: list[dict] = []

    class _Span:
        def __init__(self, number: int) -> None:
            self.record = {"trace_id": f"{number:032x}", "span_id": f"{number:016x}", "attributes": {}}
            self._context = SimpleNamespace(is_valid=True, trace_id=number, span_id=number)

        def set_attribute(self, key, value):
            self.record["attributes"][key] = value

        def get_span_context(self):
            return self._context

        def record_exception(self, exc):
            self.record["exception"] = exc

    class _Tracer:
        @contextmanager
        def start_as_current_span(self, name):
            span = _Span(len(spans) + 1)
            spans.append(span.record)
            yield span

    monkeypatch.setitem(
        sys.modules, "opentelemetry.trace", SimpleNamespace(get_tracer=lambda name: _Tracer())
    )
    return spans


def _install_untraced_otel(monkeypatch) -> None:
    """OpenTelemetry's API without a tracer provider: every span context is invalid."""

    class _Tracer:
        @contextmanager
        def start_as_current_span(self, name):
            context = SimpleNamespace(is_valid=False, trace_id=0, span_id=0)
            yield SimpleNamespace(get_span_context=lambda: context)

    monkeypatch.setitem(
        sys.modules, "opentelemetry.trace", SimpleNamespace(get_tracer=lambda name: _Tracer())
    )


def _install_client(monkeypatch, response) -> list[tuple[list, dict]]:
    monkeypatch.setenv("FI_API_KEY", "ak-test")
    monkeypatch.setenv("FI_SECRET_KEY", "sk-test")
    calls: list[tuple[list, dict]] = []

    class _FakeExp:
        def upload_results(self, rows, **kwargs):
            calls.append(([dict(row) for row in rows], kwargs))
            return {"run_id": kwargs["run_id"], **response}

    class _FakeClient:
        experiments = _FakeExp()

    monkeypatch.setitem(sys.modules, "fi.platform", type("M", (), {"Client": _FakeClient})())
    return calls


def _write_two_row_target(tmp_path: Path, body: str) -> tuple[str, str]:
    dataset = tmp_path / "rows.json"
    dataset.write_text(json.dumps([{"id": ROW_1, "q": "sky"}, {"id": ROW_2, "q": "grass"}]), encoding="utf-8")
    target = tmp_path / "eval_traced.py"
    target.write_text(f"def run(row):\n    {body}\n", encoding="utf-8")
    return str(target), str(dataset)


@pytest.mark.parametrize("otel", ["not-installed", "no-provider"])
def test_python_runner_invents_no_trace_ids_without_a_tracer(tmp_path: Path, capsys, monkeypatch, otel):
    monkeypatch.chdir(tmp_path)
    if otel == "not-installed":
        monkeypatch.setitem(sys.modules, "opentelemetry.trace", None)
    else:
        _install_untraced_otel(monkeypatch)
    calls = _install_client(monkeypatch, {})
    target, dataset = _write_two_row_target(tmp_path, "return {'output': row['q'], 'score': 1.0}")

    code = experiments_cli_main(
        ["run", target, "--dataset", dataset, "--dataset-id", "ds-1", "--upload", "--json"]
    )

    assert code == 0
    run = json.loads(capsys.readouterr().out)["runs"][0]
    assert run["trace_ids"] == []
    assert run["traces"] == []
    uploaded = calls[0][0]
    assert [row["output"] for row in uploaded] == ["sky", "grass"]
    for row in [*run["rows"], *uploaded]:
        assert "trace_id" not in row
        assert "root_span_id" not in row


def test_python_runner_records_distinct_trace_ids_and_honors_no_trace(
    tmp_path: Path, capsys, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FI_APP_URL", raising=False)
    spans = _install_fake_tracer(monkeypatch)
    target, dataset = _write_two_row_target(tmp_path, "return {'output': row['q'], 'score': 1.0}")
    argv = ["run", target, "--dataset", dataset, "--no-upload", "--json"]

    assert experiments_cli_main(argv) == 0
    run = json.loads(capsys.readouterr().out)["runs"][0]
    assert run["trace_ids"] == [span["trace_id"] for span in spans]
    assert len(set(run["trace_ids"])) == 2
    assert [row["root_span_id"] for row in run["rows"]] == [span["span_id"] for span in spans]
    assert run["trace_url"] is None

    assert experiments_cli_main([*argv, "--no-trace"]) == 0
    untraced = json.loads(capsys.readouterr().out)["runs"][0]
    assert len(spans) == 2
    assert untraced["trace_ids"] == []
    assert untraced["traces"] == []
    assert all("trace_id" not in row for row in untraced["rows"])


def test_python_runner_tags_spans_with_the_run_id_it_uploads_to(tmp_path: Path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    spans = _install_fake_tracer(monkeypatch)
    calls = _install_client(monkeypatch, {})
    target, dataset = _write_two_row_target(tmp_path, "return {'output': row['q'], 'score': 1.0}")

    code = experiments_cli_main(
        ["run", target, "--dataset", dataset, "--dataset-id", "ds-1", "--upload", "--json"]
    )

    assert code == 0
    (rows, kwargs), = calls
    run_id = kwargs["run_id"]
    assert str(uuid.UUID(run_id)) == run_id
    assert [span["attributes"]["fi.experiment.run_id"] for span in spans] == [run_id, run_id]
    assert [span["attributes"]["fi.experiment.row_id"] for span in spans] == [ROW_1, ROW_2]
    assert [row["trace_id"] for row in rows] == [span["trace_id"] for span in spans]
    assert json.loads(capsys.readouterr().out)["runs"][0]["run_id"] == run_id


def test_python_runner_does_not_pair_the_targets_trace_with_its_own_span(
    tmp_path: Path, capsys, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    spans = _install_fake_tracer(monkeypatch)
    target, dataset = _write_two_row_target(
        tmp_path,
        f"return {{'score': 1.0, 'trace_id': 'a' * 32 if row['id'] == {ROW_1!r} else f'{{2:032x}}'}}",
    )

    assert experiments_cli_main(["run", target, "--dataset", dataset, "--no-upload", "--json"]) == 0

    first, second = json.loads(capsys.readouterr().out)["runs"][0]["rows"]
    assert first["trace_id"] == "a" * 32
    assert "root_span_id" not in first
    # The target reported the runner's own trace: its root span is known.
    assert (second["trace_id"], second["root_span_id"]) == (spans[1]["trace_id"], spans[1]["span_id"])


def test_python_runner_preserves_explicit_trace_and_records_uploaded_trace_urls(
    tmp_path: Path, capsys, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "opentelemetry.trace", None)
    monkeypatch.setenv("FI_BASE_URL", "https://api.futureagi.com")
    monkeypatch.setenv("FI_APP_URL", "https://app.futureagi.com")
    calls = _install_client(monkeypatch, {"experiment_id": "exp-up-9", "project_id": "proj-7"})
    target, dataset = _write_two_row_target(
        tmp_path,
        "return {'output': 'ok', 'score': 1.0, "
        f"**({{'trace_id': 'a' * 32, 'root_span_id': 'b' * 16}} if row['id'] == {ROW_1!r} else {{}})}}",
    )

    code = experiments_cli_main(
        ["run", target, "--dataset", dataset, "--dataset-name", "ds-55", "--upload", "--json"]
    )

    assert code == 0
    uploaded = calls[0][0]
    assert uploaded[0]["trace_id"] == "a" * 32
    assert uploaded[0]["root_span_id"] == "b" * 16
    assert "trace_id" not in uploaded[1]

    run = json.loads(capsys.readouterr().out)["runs"][0]
    run_id = calls[0][1]["run_id"]
    assert run["url"] == f"https://api.futureagi.com/dashboard/datasets/ds-55/experiments/{run_id}"
    assert run["trace_url"] == (
        "https://app.futureagi.com/dashboard/develop/experiment/exp-up-9/traces"
        f"?datasetId=ds-55&run={run_id}"
    )
    assert run["trace_ids"] == ["a" * 32]
    assert (
        run["rows"][0]["trace_url"]
        == f"https://app.futureagi.com/dashboard/observe/proj-7/trace/{'a' * 32}"
    )
    assert run["traces"][0]["trace_url"] == run["rows"][0]["trace_url"]


_RUN_PATH = "/dashboard/develop/ds-1?tab=experiments&run=run-1"


@pytest.mark.parametrize(
    ("app_url", "project_id", "app_env", "expected"),
    [
        pytest.param(
            f"http://localhost:3100{_RUN_PATH}",
            "proj-7",
            None,
            f"http://localhost:3100/dashboard/observe/proj-7/trace/{'a' * 32}",
            id="origin-of-app-url",
        ),
        pytest.param(
            f"https://host.example/fagi{_RUN_PATH}",
            "proj-7",
            None,
            f"https://host.example/fagi/dashboard/observe/proj-7/trace/{'a' * 32}",
            id="app-served-under-a-path",
        ),
        pytest.param(
            f"http://localhost:3100{_RUN_PATH}",
            "proj-7",
            "https://ui.example/",
            f"https://ui.example/dashboard/observe/proj-7/trace/{'a' * 32}",
            id="FI_APP_URL-wins",
        ),
        # The app has no page for a trace without its project: link to the run.
        pytest.param(
            f"http://localhost:3100{_RUN_PATH}",
            None,
            None,
            f"http://localhost:3100{_RUN_PATH}",
            id="no-project-links-to-the-run",
        ),
        pytest.param(
            None,
            "proj-7",
            None,
            f"http://localhost:8100/dashboard/observe/proj-7/trace/{'a' * 32}",
            id="no-app-url-falls-back",
        ),
        pytest.param(
            "not a url",
            "proj-7",
            None,
            f"http://localhost:8100/dashboard/observe/proj-7/trace/{'a' * 32}",
            id="unusable-app-url-falls-back",
        ),
    ],
)
def test_python_runner_row_trace_url_uses_the_web_app_not_the_api(
    tmp_path: Path, capsys, monkeypatch, app_url, project_id, app_env, expected
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rows.json").write_text(json.dumps([{"id": ROW_1}]), encoding="utf-8")
    target = tmp_path / "eval_web_origin.py"
    target.write_text(
        "def score_fn(row):\n    return {'output': 'ok', 'score': 1.0, 'trace_id': 'a' * 32}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FI_API_KEY", "ak-test")
    monkeypatch.setenv("FI_SECRET_KEY", "sk-test")
    monkeypatch.setenv("FI_BASE_URL", "http://localhost:8100")
    for name, value in (("FI_APP_URL", app_env), ("FI_PROJECT_ID", project_id)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    class _FakeExp:
        def upload_results(self, rows, *, run_id, dataset_id, name):
            return {"run_id": "run-1", **({"app_url": app_url} if app_url else {})}

    class _FakeClient:
        experiments = _FakeExp()

    monkeypatch.setitem(sys.modules, "fi.platform", type("M", (), {"Client": _FakeClient})())

    code = experiments_cli_main(
        ["run", f"{target}:score_fn", "--dataset", "rows.json", "--dataset-id", "ds-1", "--upload", "--json"]
    )

    assert code == 0
    run = json.loads(capsys.readouterr().out)["runs"][0]
    assert run["rows"][0]["trace_url"] == expected
    assert run["traces"][0]["trace_url"] == expected
    if app_url and app_url.startswith("http"):
        assert run["url"] == app_url
        assert "8100" not in json.dumps(run)


def test_python_experiment_run_traces_trace_url_and_open(monkeypatch):
    monkeypatch.delenv("FI_APP_URL", raising=False)
    calls = []

    class _StubTransport:
        _config = SimpleNamespace(base_url="https://selfhost.example.com")

        def raw(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            if path.endswith("/traces/"):
                return {"result": {"traces": [{"trace_id": "t-1"}], "items_with_trace": 1}}
            if path == "/model-hub/experiment-runs/":
                return {
                    "result": {
                        "run_id": "run-ext-1",
                        "app_url": "https://selfhost.example.com/dashboard/develop/ds-1?tab=experiments&run=run-ext-1",
                    }
                }
            return {"result": {}}

    exps = Experiments(_StubTransport())  # type: ignore[arg-type]
    uploaded = exps.upload_results(
        [{"row_id": "r1", "output": "hi", "trace_id": "c" * 32}],
        dataset_version_id="ver-1",
    )
    assert uploaded["app_url"] == (
        "https://selfhost.example.com/dashboard/develop/ds-1?tab=experiments&run=run-ext-1"
    )
    assert uploaded["trace_ids"] == ["c" * 32]

    run = ExperimentRun(
        exps,
        {
            "id": "exp-1",
            "experiment_id": "exp-1",
            "run_id": "run-1",
            "dataset_id": "ds-1",
            "name": "demo",
            "status": "completed",
            "raw": {},
        },
    )
    traces_res = run.traces(limit=10, offset=5)
    assert traces_res["items_with_trace"] == 1
    assert calls[-1][0] == "GET"
    assert calls[-1][1] == "/model-hub/experiment-runs/run-1/traces/"
    assert calls[-1][2]["query"] == {"limit": 10, "offset": 5}

    assert (
        run.trace_url()
        == "https://selfhost.example.com/dashboard/develop/experiment/exp-1/traces?datasetId=ds-1&run=run-1"
    )
    assert (
        run.trace_url("t-99", project_id="p-3")
        == "https://selfhost.example.com/dashboard/observe/p-3/trace/t-99"
    )
    opened = []
    opened_url = run.open(opener=opened.append)
    assert opened_url == run.trace_url()
    assert opened == [opened_url]

    with pytest.raises(ValueError, match="non-http"):
        run.open_trace(base_url="javascript:alert(1)", opener=opened.append)


def test_async_experiment_run_traces_and_open(monkeypatch):
    monkeypatch.delenv("FI_APP_URL", raising=False)
    calls = []

    class _AsyncStubTransport:
        _config = SimpleNamespace(base_url="https://app.futureagi.com")

        async def raw(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            return {"result": {"traces": [{"trace_id": "ta-1"}], "items_with_trace": 1}}

    exps = AsyncExperiments(_AsyncStubTransport())  # type: ignore[arg-type]
    run = AsyncExperimentRun(
        exps,
        {
            "id": "",
            "experiment_id": "",
            "run_id": "run-only-9",
            "dataset_id": "ds-9",
            "name": "external",
            "status": "completed",
            "raw": {},
        },
    )
    res = asyncio.run(run.traces(limit=25))
    assert res["items_with_trace"] == 1
    assert calls[-1][1] == "/model-hub/experiment-runs/run-only-9/traces/"
    assert (
        run.trace_url()
        == "https://app.futureagi.com/dashboard/develop/ds-9?tab=experiments&run=run-only-9"
    )
    opened = []
    url = asyncio.run(run.open(opener=opened.append))
    assert opened == [url]


def _submitted_experiment(is_async: bool, recorded: list[str]):
    """A handle as experiments.run() returns it: its run_id is the workflow, not a recorded run."""
    calls: list[str] = []

    def reply(path):
        calls.append(path)
        if path == "/model-hub/experiments/v2/exp-1/":
            runs = [{"run_id": run_id, "name": f"model of {run_id}"} for run_id in recorded]
            return {"result": {"id": "exp-1", "dataset_id": "ds-1", "status": "Completed", "runs": runs}}
        run_id = path.split("/")[3]
        if run_id not in recorded:
            response = httpx.Response(404, request=httpx.Request("GET", f"https://api.example.com{path}"))
            raise NotFoundError("404 Experiment run not found", response=response, body=None)
        return {"result": {"run_id": run_id, "traces": [{"trace_id": f"trace-of-{run_id}"}]}}

    class _Transport:
        _config = SimpleNamespace(base_url="https://app.futureagi.com")

        def raw(self, method, path, **kwargs):
            return reply(path)

    class _AsyncTransport(_Transport):
        async def raw(self, method, path, **kwargs):
            return reply(path)

    fields = {
        "id": "exp-1",
        "run_id": "workflow-1",
        "workflow_id": "workflow-1",
        "dataset_id": "ds-1",
        "status": "Queued",
        "raw": {"run_id": "workflow-1", "workflow_id": "workflow-1"},
    }
    if is_async:
        return AsyncExperimentRun(AsyncExperiments(_AsyncTransport()), fields), calls  # type: ignore[arg-type]
    return ExperimentRun(Experiments(_Transport()), fields), calls  # type: ignore[arg-type]


@pytest.mark.parametrize("is_async", [False, True])
def test_traces_of_a_submitted_experiment_use_its_recorded_run(monkeypatch, is_async):
    monkeypatch.delenv("FI_APP_URL", raising=False)
    run, _ = _submitted_experiment(is_async, ["run-a"])
    # No run is known before the first refresh, so the link opens the experiment, not a workflow id.
    assert run.trace_url().endswith("/experiment/exp-1/traces?datasetId=ds-1")

    res =asyncio.run(run.traces()) if is_async else run.traces()

    assert res["traces"] == [{"trace_id": "trace-of-run-a"}]
    assert run.trace_url().endswith("/experiment/exp-1/traces?datasetId=ds-1&run=run-a")


@pytest.mark.parametrize("is_async", [False, True])
def test_traces_of_an_experiment_with_several_runs_ask_for_one(monkeypatch, is_async):
    monkeypatch.delenv("FI_APP_URL", raising=False)
    run, _ = _submitted_experiment(is_async, ["run-a", "run-b"])

    with pytest.raises(NotFoundError, match=r"pass run_id, one of: run-a \(model of run-a\), run-b \(model of run-b\)"):
        asyncio.run(run.traces()) if is_async else run.traces()

    res = asyncio.run(run.traces(run_id="run-b")) if is_async else run.traces(run_id="run-b")
    assert res["traces"] == [{"trace_id": "trace-of-run-b"}]
    assert run.trace_url().endswith("/experiment/exp-1/traces?datasetId=ds-1")


@pytest.mark.parametrize("is_async", [False, True])
def test_a_refresh_does_not_bring_the_workflow_back_into_the_link(monkeypatch, is_async):
    monkeypatch.delenv("FI_APP_URL", raising=False)
    recorded: list[str] = []
    run, calls = _submitted_experiment(is_async, recorded)
    asyncio.run(run.refresh()) if is_async else run.refresh()
    assert run.trace_url().endswith("/experiment/exp-1/traces?datasetId=ds-1")

    recorded.append("run-a")
    asyncio.run(run.refresh()) if is_async else run.refresh()
    calls.clear()
    for _ in range(2):
        asyncio.run(run.traces()) if is_async else run.traces()
    # The recorded run is known now, so it is read at once.
    assert calls == ["/model-hub/experiment-runs/run-a/traces/"] * 2


def test_the_run_of_a_handle_is_never_replaced_by_another_one(monkeypatch):
    monkeypatch.delenv("FI_APP_URL", raising=False)
    parent, calls = _submitted_experiment(False, ["run-parent"])
    fields = {"id": "exp-1", "run_id": "run-child", "dataset_id": "ds-1", "raw": {"runs": [{"run_id": "run-parent"}]}}
    child = ExperimentRun(parent._resource, fields)
    assert child.trace_url().endswith("&run=run-child")


@pytest.mark.parametrize("is_async", [False, True])
def test_traces_of_an_unknown_run_stay_not_found(is_async):
    run, calls = _submitted_experiment(is_async, [])
    with pytest.raises(NotFoundError):
        asyncio.run(run.traces()) if is_async else run.traces()

    calls.clear()
    with pytest.raises(NotFoundError):
        asyncio.run(run.traces(run_id="nope")) if is_async else run.traces(run_id="nope")
    assert calls == ["/model-hub/experiment-runs/nope/traces/"]
