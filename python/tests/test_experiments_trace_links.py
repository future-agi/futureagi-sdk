"""Tests for Python runner trace IDs/URLs and ExperimentRun trace URL/open helpers."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.experiments.__main__ import main as experiments_cli_main
from fi.platform.resources.experiments import (
    AsyncExperimentRun,
    AsyncExperiments,
    ExperimentRun,
    Experiments,
)


def test_python_runner_records_distinct_trace_ids_and_honors_no_trace(
    tmp_path: Path, capsys, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FI_APP_URL", raising=False)
    monkeypatch.delenv("FI_BASE_URL", raising=False)

    dataset_file = tmp_path / "rows.json"
    dataset_file.write_text(
        json.dumps([{"id": "r1", "q": "sky"}, {"id": "r2", "q": "grass"}]),
        encoding="utf-8",
    )
    target = tmp_path / "eval_colors.py"
    target.write_text(
        "def run(row):\n"
        "    return {'output': row['q'].upper(), 'score': 1.0}\n",
        encoding="utf-8",
    )

    code = experiments_cli_main(
        ["run", str(target), "--dataset", str(dataset_file), "--no-upload", "--json"]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    run = report["runs"][0]
    assert len(run["trace_ids"]) == 2
    assert len(set(run["trace_ids"])) == 2
    assert len(run["traces"]) == 2
    for row in run["rows"]:
        assert isinstance(row["trace_id"], str) and len(row["trace_id"]) == 32
        assert isinstance(row["root_span_id"], str) and len(row["root_span_id"]) == 16
    assert run["trace_url"] is None

    code_no_trace = experiments_cli_main(
        [
            "run",
            str(target),
            "--dataset",
            str(dataset_file),
            "--no-upload",
            "--no-trace",
            "--json",
        ]
    )
    assert code_no_trace == 0
    report_no_trace = json.loads(capsys.readouterr().out)
    run_no_trace = report_no_trace["runs"][0]
    assert run_no_trace["trace_ids"] == []
    assert run_no_trace["traces"] == []
    assert all("trace_id" not in row for row in run_no_trace["rows"])


def test_python_runner_preserves_explicit_trace_and_records_uploaded_trace_urls(
    tmp_path: Path, capsys, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    dataset_file = tmp_path / "rows.json"
    dataset_file.write_text(
        json.dumps([{"id": "ex-1", "q": "a"}, {"id": "ex-2", "q": "b"}]),
        encoding="utf-8",
    )
    target = tmp_path / "eval_traced.py"
    target.write_text(
        "def score_fn(row):\n"
        "    if row['id'] == 'ex-1':\n"
        "        return {'output': 'ok', 'score': 1.0, 'trace_id': 'a' * 32, 'root_span_id': 'b' * 16}\n"
        "    return {'output': 'ok2', 'score': 0.9}\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("FI_API_KEY", "ak-test")
    monkeypatch.setenv("FI_SECRET_KEY", "sk-test")
    monkeypatch.setenv("FI_BASE_URL", "https://api.futureagi.com")
    monkeypatch.setenv("FI_APP_URL", "https://app.futureagi.com")

    uploaded_rows = []

    class _FakeExp:
        def upload_results(self, rows, *, dataset_id, name):
            uploaded_rows.extend(rows)
            return {
                "run_id": "run-up-42",
                "experiment_id": "exp-up-9",
                "project_id": "proj-7",
            }

    class _FakeClient:
        experiments = _FakeExp()

    monkeypatch.setitem(sys.modules, "fi.platform", type("M", (), {"Client": _FakeClient})())

    code = experiments_cli_main(
        [
            "run",
            f"{target}:score_fn",
            "--dataset",
            str(dataset_file),
            "--dataset-name",
            "ds-55",
            "--upload",
            "--json",
        ]
    )
    assert code == 0
    assert len(uploaded_rows) == 2
    assert uploaded_rows[0]["trace_id"] == "a" * 32
    assert uploaded_rows[0]["root_span_id"] == "b" * 16
    assert len(uploaded_rows[1]["trace_id"]) == 32

    report = json.loads(capsys.readouterr().out)
    run = report["runs"][0]
    assert run["url"] == "https://api.futureagi.com/dashboard/datasets/ds-55/experiments/run-up-42"
    assert (
        run["trace_url"]
        == "https://app.futureagi.com/dashboard/develop/experiment/exp-up-9/traces?datasetId=ds-55&run=run-up-42"
    )
    assert run["trace_ids"][0] == "a" * 32
    assert len(run["trace_ids"]) == 2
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
    (tmp_path / "rows.json").write_text(json.dumps([{"id": "ex-1"}]), encoding="utf-8")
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
        def upload_results(self, rows, *, dataset_id, name):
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
