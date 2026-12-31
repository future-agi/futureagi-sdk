"""Unit tests for `python -m fi.experiments run` aligned with futureagi-cli#119."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx
import pytest

from fi.experiments.__main__ import main as experiments_cli_main

ROW_1 = "00000000-0000-4000-8000-000000000001"
ROW_2 = "00000000-0000-4000-8000-000000000002"
ROW_3 = "00000000-0000-4000-8000-000000000003"
RUN_ID = "11111111-1111-4111-8111-111111111111"


def test_experiments_cli_run_sync_async_zero_arg_and_env_file(tmp_path: Path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TEST_EXP_CLI_KEY", raising=False)

    env_file = tmp_path / "custom.env"
    env_file.write_text('TEST_EXP_CLI_KEY="loaded-from-env"\n', encoding="utf-8")

    dataset_file = tmp_path / "rows.json"
    dataset_file.write_text(
        json.dumps([{"id": "row-1", "question": "2+2"}, {"id": "row-2", "question": "3+3"}]),
        encoding="utf-8",
    )

    eval_sync = tmp_path / "eval_sync.py"
    eval_sync.write_text(
        "import os\n"
        "def run(row):\n"
        "    return {'output': f\"{row['question']}:{os.environ.get('TEST_EXP_CLI_KEY', '')}\", 'score': 1.0}\n",
        encoding="utf-8",
    )

    eval_async = tmp_path / "async_eval.py"
    eval_async.write_text(
        "async def eval_target():\n"
        "    return {'response': 'zero-arg-async', 'score': 0.8}\n",
        encoding="utf-8",
    )

    code = experiments_cli_main(
        [
            "run",
            str(tmp_path),
            "--dataset",
            str(dataset_file),
            "--dataset-name",
            "ds-local",
            "--env-file",
            str(env_file),
            "--fail-under",
            "0.7",
            "--json",
        ]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["exit_code"] == 0
    assert len(report["runs"]) == 2
    by_label = {r["label"]: r for r in report["runs"]}

    sync_run = by_label["eval_sync.py:run"]
    assert sync_run["url"] is None
    assert sync_run["dataset_name"] == "ds-local"
    assert len(sync_run["rows"]) == 2
    assert sync_run["rows"][0]["row_id"] == "row-1"
    assert sync_run["rows"][0]["output"] == "2+2:loaded-from-env"
    assert sync_run["rows"][0]["status"] == "completed"
    assert isinstance(sync_run["rows"][0]["latency_ms"], float)

    async_run = by_label["async_eval.py:eval_target"]
    assert len(async_run["rows"]) == 2
    assert async_run["rows"][0]["output"] == "zero-arg-async"
    assert async_run["rows"][0]["score"] == 0.8
    assert os.environ.get("TEST_EXP_CLI_KEY") == "loaded-from-env"


def test_experiments_cli_missing_env_file_exits_2(tmp_path: Path):
    target = tmp_path / "eval_ok.py"
    target.write_text("def check(row):\n    return 1.0\n", encoding="utf-8")
    code = experiments_cli_main(["run", f"{target}:score_fn", "--env-file", str(tmp_path / "missing.env"), "--json"])
    assert code == 2


def test_experiments_cli_upload_flag_calls_experiments_upload_results(tmp_path: Path, capsys, monkeypatch):
    target = tmp_path / "eval_u.py"
    target.write_text("def score_fn(row):\n    return {'output': 'ok', 'score': 0.9}\n", encoding="utf-8")
    dataset_file = tmp_path / "rows.json"
    dataset_file.write_text(json.dumps([{"id": ROW_1, "q": "hi"}]), encoding="utf-8")

    monkeypatch.setenv("FI_API_KEY", "test-ak")
    monkeypatch.setenv("FI_SECRET_KEY", "test-sk")
    monkeypatch.setenv("FI_BASE_URL", "https://api.futureagi.com")

    uploaded_calls = []

    class _FakeExp:
        def upload_results(self, rows, *, run_id, dataset_id, name):
            uploaded_calls.append((rows, dataset_id, name))
            return {"run_id": "run-uploaded-1"}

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
            "ds-123",
            "--upload",
            "--json",
        ]
    )
    assert code == 0
    assert len(uploaded_calls) == 1
    assert uploaded_calls[0][1] == "ds-123"
    report = json.loads(capsys.readouterr().out)
    assert report["runs"][0]["run_id"] == "run-uploaded-1"
    assert report["runs"][0]["url"] == "https://api.futureagi.com/dashboard/datasets/ds-123/experiments/run-uploaded-1"


def test_experiments_cli_uses_server_returned_app_url(tmp_path: Path, capsys, monkeypatch):
    target = tmp_path / "eval_u.py"
    target.write_text("def score_fn(row):\n    return {'score': 1.0}\n", encoding="utf-8")
    dataset_file = tmp_path / "rows.json"
    dataset_file.write_text(json.dumps([{"id": ROW_1}]), encoding="utf-8")

    monkeypatch.setenv("FI_API_KEY", "test-ak")
    monkeypatch.setenv("FI_SECRET_KEY", "test-sk")

    class _FakeExp:
        def upload_results(self, rows, *, run_id, dataset_id, name):
            return {
                "run_id": "run-uploaded-2",
                "app_url": "https://app.futureagi.com/dashboard/develop/ds-123?tab=experiments&run=run-uploaded-2",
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
            "ds-123",
            "--upload",
            "--json",
        ]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["runs"][0]["url"] == (
        "https://app.futureagi.com/dashboard/develop/ds-123?tab=experiments&run=run-uploaded-2"
    )


def test_experiments_cli_unknown_dataset_name_fails_upload(tmp_path: Path, capsys, monkeypatch):
    target = tmp_path / "eval_u.py"
    target.write_text("def score_fn(row):\n    return {'score': 1.0}\n", encoding="utf-8")
    dataset_file = tmp_path / "rows.json"
    dataset_file.write_text(json.dumps([{"id": ROW_1}]), encoding="utf-8")

    monkeypatch.setenv("FI_API_KEY", "test-ak")
    monkeypatch.setenv("FI_SECRET_KEY", "test-sk")

    class _FakeDatasets:
        def list(self, **kwargs):
            return []

    class _FakeExp:
        def upload_results(self, *args, **kwargs):
            raise AssertionError("upload must not run for an unresolved dataset name")

    class _FakeClient:
        datasets = _FakeDatasets()
        experiments = _FakeExp()

    monkeypatch.setitem(sys.modules, "fi.platform", type("M", (), {"Client": _FakeClient})())
    code = experiments_cli_main(
        [
            "run",
            f"{target}:score_fn",
            "--dataset",
            str(dataset_file),
            "--dataset-name",
            "missing-dataset",
            "--upload",
            "--json",
        ]
    )
    assert code == 5
    report = json.loads(capsys.readouterr().out)
    assert report["runs"][0]["status"] == "failed"
    assert "not found" in report["runs"][0]["url_note"]


def test_experiments_cli_resolves_dataset_name_before_upload(tmp_path: Path, capsys, monkeypatch):
    target = tmp_path / "eval_u.py"
    target.write_text("def score_fn(row):\n    return {'score': 1.0}\n", encoding="utf-8")
    dataset_file = tmp_path / "rows.json"
    dataset_file.write_text(json.dumps([{"id": ROW_1}]), encoding="utf-8")

    monkeypatch.setenv("FI_API_KEY", "test-ak")
    monkeypatch.setenv("FI_SECRET_KEY", "test-sk")
    uploaded_dataset_ids = []

    class _FakeDatasets:
        def list(self, **kwargs):
            return [{"id": "ds-resolved", "name": "friendly-name"}]

    class _FakeExp:
        def upload_results(self, rows, *, run_id, dataset_id, name):
            uploaded_dataset_ids.append(dataset_id)
            return {"run_id": "run-resolved", "app_url": "https://app.example/run-resolved"}

    class _FakeClient:
        datasets = _FakeDatasets()
        experiments = _FakeExp()

    monkeypatch.setitem(sys.modules, "fi.platform", type("M", (), {"Client": _FakeClient})())
    code = experiments_cli_main(
        [
            "run",
            f"{target}:score_fn",
            "--dataset",
            str(dataset_file),
            "--dataset-name",
            "friendly-name",
            "--upload",
            "--json",
        ]
    )
    assert code == 0
    assert uploaded_dataset_ids == ["ds-resolved"]
    report = json.loads(capsys.readouterr().out)
    assert report["runs"][0]["url"] == "https://app.example/run-resolved"


def test_experiments_cli_zero_scorers_do_not_vacuously_pass_fail_under(tmp_path: Path, capsys):
    target = tmp_path / "eval_no_score.py"
    target.write_text("def score_fn(row):\n    return {'output': 'ok'}\n", encoding="utf-8")
    dataset_file = tmp_path / "rows.json"
    dataset_file.write_text(json.dumps([{"id": ROW_1}]), encoding="utf-8")

    code = experiments_cli_main(
        [
            "run",
            f"{target}:score_fn",
            "--dataset",
            str(dataset_file),
            "--no-upload",
            "--fail-under",
            "0.5",
            "--json",
        ]
    )
    assert code == 5
    report = json.loads(capsys.readouterr().out)
    assert report["runs"][0]["summary"]["mean_score"] is None
    assert report["runs"][0]["gate"]["passed"] is False


def test_experiments_cli_dataset_id_fetches_rows_and_forwards_run_options(
    tmp_path: Path, capsys, monkeypatch
):
    target = tmp_path / "eval_platform.py"
    target.write_text(
        "def run(row):\n"
        "    return {'output': row['question'].upper(), 'score': 1.0}\n",
        encoding="utf-8",
    )
    fetch_calls = []
    upload_calls = []

    class _FakeDatasets:
        def get_examples(self, dataset_id, *, limit, offset):
            fetch_calls.append((dataset_id, limit, offset))
            if offset == 0:
                return {
                    "examples": [
                        {"row_id": ROW_1, "values": {"question": "first"}},
                        {"row_id": ROW_2, "values": {"question": "second"}},
                    ],
                    "has_more": True,
                }
            return {
                "examples": [{"row_id": ROW_3, "values": {"question": "third"}}],
                "has_more": False,
            }

    class _FakeExperiments:
        def upload_results(self, rows, **kwargs):
            upload_calls.append((rows, kwargs))
            return {"run_id": kwargs.get("run_id") or "run-platform"}

    class _FakeClient:
        datasets = _FakeDatasets()
        experiments = _FakeExperiments()

    monkeypatch.setenv("FI_API_KEY", "test-ak")
    monkeypatch.setenv("FI_SECRET_KEY", "test-sk")
    monkeypatch.setitem(sys.modules, "fi.platform", type("M", (), {"Client": _FakeClient})())

    code = experiments_cli_main(
        [
            "run",
            str(target),
            "--dataset-id",
            "ds-platform",
            "--experiment-id",
            "exp-1",
            "--limit",
            "3",
            "--upload",
            "--no-wait",
            "--name",
            "platform-run",
            "--json",
        ]
    )
    assert code == 0
    assert fetch_calls == [("ds-platform", 3, 0), ("ds-platform", 3, 2)]
    assert len(upload_calls) == 1
    rows, kwargs = upload_calls[0]
    assert [row["row_id"] for row in rows] == [ROW_1, ROW_2, ROW_3]
    assert [row["values"]["question"] for row in rows] == ["first", "second", "third"]
    report = json.loads(capsys.readouterr().out)
    assert kwargs == {
        "dataset_id": "ds-platform",
        "experiment_id": "exp-1",
        "run_id": report["runs"][0]["run_id"],
        "name": "platform-run",
    }
    assert report["runs"][0]["name"] == "platform-run"
    assert report["runs"][0]["dataset_id"] == "ds-platform"
    assert report["runs"][0]["experiment_id"] == "exp-1"


def test_experiments_cli_unknown_dataset_name_without_upload_exits_nonzero(
    tmp_path: Path, capsys, monkeypatch
):
    target = tmp_path / "eval_u.py"
    target.write_text(
        "def score_fn(row):\n    raise AssertionError('target must not run on empty row')\n",
        encoding="utf-8",
    )

    class _FakeDatasets:
        def list(self, **kwargs):
            return []

    class _FakeClient:
        datasets = _FakeDatasets()

    monkeypatch.setitem(sys.modules, "fi.platform", type("M", (), {"Client": _FakeClient})())
    code = experiments_cli_main(
        [
            "run",
            f"{target}:score_fn",
            "--dataset-name",
            "missing-without-upload",
            "--json",
        ]
    )
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "DATASET_NOT_FOUND"
    assert "missing-without-upload" in payload["error"]["message"]


def test_experiments_cli_resolves_dataset_name_and_loads_rows_without_upload(
    tmp_path: Path, capsys, monkeypatch
):
    target = tmp_path / "eval_local_ds_name.py"
    target.write_text(
        "def run(row):\n    return {'output': row['question'].upper(), 'score': 1.0}\n",
        encoding="utf-8",
    )

    class _FakeDatasets:
        def list(self, **kwargs):
            return [{"id": "ds-named-42", "name": "named-dataset"}]

        def get_examples(self, dataset_id, *, limit, offset):
            assert dataset_id == "ds-named-42"
            return {
                "examples": [
                    {"row_id": "r-1", "values": {"question": "alpha"}},
                    {"row_id": "r-2", "values": {"question": "beta"}},
                ],
                "has_more": False,
            }

    class _FakeClient:
        datasets = _FakeDatasets()

    monkeypatch.setitem(sys.modules, "fi.platform", type("M", (), {"Client": _FakeClient})())
    code = experiments_cli_main(
        [
            "run",
            str(target),
            "--dataset-name",
            "named-dataset",
            "--json",
        ]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert len(report["runs"][0]["rows"]) == 2
    assert [r["output"] for r in report["runs"][0]["rows"]] == ["ALPHA", "BETA"]


class _Transport:
    """Stands in for the HTTP transport under the real ``Experiments`` resource."""

    def __init__(self, *, run_status: str = "completed", app_url: str | None = None) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.run_status = run_status
        self.app_url = app_url

    def raw(self, method, path, *, body=None, **kwargs):
        self.calls.append((method, path, body))
        if method == "GET" and path == f"/model-hub/experiment-runs/{RUN_ID}/":
            return {"result": {"id": RUN_ID, "status": self.run_status, "app_url": self.app_url}}
        if method == "POST" and path == "/model-hub/experiment-runs/":
            return {"result": {"id": body["run_id"], "app_url": self.app_url}}
        if method == "POST" and path.endswith("/results/"):
            return {"result": {}}
        raise AssertionError(f"unexpected request: {method} {path}")


def _use_platform(monkeypatch, transport=None, *, datasets=None):
    from fi.platform.resources.experiments import Experiments

    client = type("C", (), {"experiments": Experiments(transport), "datasets": datasets})
    monkeypatch.setitem(sys.modules, "fi.platform", type("M", (), {"Client": client})())
    monkeypatch.setenv("FI_API_KEY", "test-ak")
    monkeypatch.setenv("FI_SECRET_KEY", "test-sk")


def _run_captured(tmp_path: Path, capsys, target_source: str, rows, *argv: str):
    target = tmp_path / "eval_t.py"
    target.write_text(target_source, encoding="utf-8")
    args = ["run", str(target), "--json", *argv]
    if rows is not None:
        dataset = tmp_path / "rows.json"
        dataset.write_text(json.dumps(rows), encoding="utf-8")
        args += ["--dataset", str(dataset)]
    code = experiments_cli_main(args)
    captured = capsys.readouterr()
    return code, json.loads(captured.out), captured.err


def _run(tmp_path: Path, capsys, target_source: str, rows, *argv: str):
    code, report, _ = _run_captured(tmp_path, capsys, target_source, rows, *argv)
    return code, report


_ECHO = "def run(row):\n    return {'output': 'answer', 'score': 1.0}\n"
_CRASH = "def run(row):\n    raise RuntimeError('boom')\n"
_RESULT_COLUMNS = {
    "output": "dataset text",
    "error": "dataset error",
    "status": "archived",
    "score": "n/a",
    "passed": False,
    "latency_ms": "slow",
    "trace_id": "column-trace",
    "root_span_id": "column-span",
    "token_usage": "many",
    "cost": "cheap",
    "score_refs": "none",
    "receipt_key": "same-for-every-row",
}


@pytest.mark.parametrize("source", ["local", "platform"])
@pytest.mark.parametrize("target", [_ECHO, _CRASH], ids=["ok", "crash"])
def test_cli_never_uploads_dataset_columns_as_results(tmp_path, capsys, monkeypatch, source, target):
    class _Datasets:
        def get_examples(self, dataset_id, *, limit, offset):
            values = {**_RESULT_COLUMNS, "trial_number": "third", "example_id": "column-example"}
            return {"examples": [{"row_id": ROW_1, "values": values}], "has_more": False}

    transport = _Transport()
    _use_platform(monkeypatch, transport, datasets=_Datasets())
    rows = [{"row_id": ROW_1, **_RESULT_COLUMNS}] if source == "local" else None
    code, report = _run(tmp_path, capsys, target, rows, "--dataset-id", "ds-1", "--upload", "--no-trace")

    run_id = report["runs"][0]["run_id"]
    create, results = [body for method, _, body in transport.calls]
    assert create["expected_items"] == [{"example_id": ROW_1, "trial_number": 1}]
    (item,) = results["items"]
    latency = item.pop("latency_ms")
    assert isinstance(latency, float)
    expected = {"example_id": ROW_1, "trial_number": 1, "receipt_key": f"{run_id}:{ROW_1}:1"}
    if target is _ECHO:
        assert code == 0
        assert item == {**expected, "status": "completed", "output": "answer"}
        assert report["runs"][0]["rows"][0]["passed"] is True
    else:
        assert code == 5
        assert item == {**expected, "status": "failed", "error": "RuntimeError: boom"}


def test_cli_fail_under_does_not_hide_failed_rows(tmp_path, capsys):
    source = (
        "def run(row):\n"
        "    if row['id'] == 'bad':\n"
        "        raise RuntimeError('boom')\n"
        "    return 1.0\n"
    )
    rows = [{"id": "good"}, {"id": "bad"}]

    code, report = _run(tmp_path, capsys, source, rows, "--fail-under", "0.9")
    assert code == 5
    reason = "1 of 2 rows has no score, so --fail-under cannot pass"
    assert report["runs"][0]["gate"] == {"exit_code": 5, "passed": False, "configured": True, "reasons": [reason]}

    # An explicit tolerance still allows them.
    code, _ = _run(tmp_path, capsys, source, rows, "--fail-under", "0.9", "--max-error-rate", "0.5")
    assert code == 0


# The kinds of a row: scored 1.0 or 0.2, a crashed target, an evaluator that failed, no score given.
_KINDS = (
    "def run(row):\n"
    "    if row['kind'] == 'crash':\n"
    "        raise RuntimeError('boom')\n"
    "    return {'good': 1.0, 'bad': 0.2, 'evaluator': {'output': 'a', 'score': float('nan')},\n"
    "            'none': {'output': 'a'}, 'null': {'output': 'a', 'score': None, 'passed': None}}[row['kind']]\n"
)


@pytest.mark.parametrize(
    ("kinds", "args", "exit_code", "text"),
    [
        ("good good", [], 0, None),
        ("good bad", [], 1, None),
        ("good none none none", [], 5, "3 of 4 rows have no score, so --fail-under cannot pass"),
        ("good good good null", [], 5, "1 of 4 rows has no score, so --fail-under cannot pass"),
        ("good crash evaluator none", [], 5, "3 of 4 rows have no score, so --fail-under cannot pass"),
        ("none none", [], 5, "2 of 2 rows have no score, so --fail-under cannot pass"),
        ("bad none", [], 5, "1 of 2 rows has no score, so --fail-under cannot pass"),
        # --max-error-rate below, at and above the share of rows without a score.
        ("good good none none", ["0.4"], 5,
         "2 of 4 rows have no score, more than --max-error-rate 0.4 allows, so --fail-under cannot pass"),
        ("good good none crash", ["0.5"], 0,
         "2 of 4 rows have no score and were left out of the mean that --fail-under judged, as --max-error-rate 0.5 allows"),
        ("good good good none", ["0.6"], 0,
         "1 of 4 rows has no score and was left out of the mean that --fail-under judged, as --max-error-rate 0.6 allows"),
        ("bad none", ["0.5"], 1,
         "1 of 2 rows has no score and was left out of the mean that --fail-under judged, as --max-error-rate 0.5 allows"),
        ("good none", ["0"], 5,
         "1 of 2 rows has no score, more than --max-error-rate 0 allows, so --fail-under cannot pass"),
        ("none crash", ["100"], 5, "2 of 2 rows have no score, so --fail-under has nothing to judge"),
        ("good good", ["0.5"], 0, None),
    ],
)
def test_cli_fail_under_cannot_pass_with_rows_without_a_score(tmp_path, capsys, kinds, args, exit_code, text):
    rows = [{"kind": kind} for kind in kinds.split()]
    rate = ["--max-error-rate", args[0]] if args else []
    code, report, err = _run_captured(tmp_path, capsys, _KINDS, rows, "--fail-under", "0.9", *rate)
    [run] = report["runs"]
    assert code == report["exit_code"] == exit_code
    key = "reasons" if exit_code == 5 else "note"
    said = {} if text is None else {key: [text] if key == "reasons" else text}
    assert run["gate"] == {"exit_code": exit_code, "passed": exit_code == 0, "configured": True, **said}
    assert "no score" not in err

    # Without --json, a person reads the same text on stderr.
    files = [str(tmp_path / "eval_t.py"), "--dataset", str(tmp_path / "rows.json")]
    assert experiments_cli_main(["run", *files, "--fail-under", "0.9", *rate]) == exit_code
    captured = capsys.readouterr()
    assert json.loads(captured.out)["runs"][0]["gate"] == run["gate"]
    lines = [line for line in captured.err.splitlines() if "no score" in line]
    assert lines == ([] if text is None else [f"{run['label']}: {text}"])


@pytest.mark.parametrize(
    ("kinds", "args", "exit_code"),
    [("good none", [], 0), ("none none", [], 0), ("good crash", [], 5), ("good evaluator", [], 5),
     ("good none", ["--max-error-rate", "0"], 0), ("good crash", ["--max-error-rate", "0.5"], 0)],
)
def test_cli_without_fail_under_does_not_ask_for_scores(tmp_path, capsys, kinds, args, exit_code):
    code, report, err = _run_captured(tmp_path, capsys, _KINDS, [{"kind": kind} for kind in kinds.split()], *args)
    assert code == exit_code
    assert report["runs"][0]["gate"] == {"exit_code": exit_code, "passed": exit_code == 0, "configured": bool(args)}
    assert "no score" not in err


def test_cli_without_a_gate_says_so_and_counts_the_rows(tmp_path, capsys):
    kinds = ["good", "good", "bad", "none", "evaluator", "crash"]
    _, report, err = _run_captured(tmp_path, capsys, _KINDS, [{"kind": kind} for kind in kinds])
    assert report["runs"][0]["gate"]["configured"] is False
    assert "no gate" not in err

    files = [str(tmp_path / "eval_t.py"), "--dataset", str(tmp_path / "rows.json")]
    experiments_cli_main(["run", *files])
    said = "no gate was set. 2 of 6 rows passed, 1 failed, 3 without a result"
    assert f"{report['runs'][0]['label']}: {said}" in capsys.readouterr().err.splitlines()
    experiments_cli_main(["run", *files, "--fail-under", "0.5"])
    assert "no gate" not in capsys.readouterr().err
    experiments_cli_main(["run", *files, "--max-error-rate", "1"])
    said = "2 of 6 rows passed, 1 failed, 3 without a result"
    assert f"{report['runs'][0]['label']}: {said}" in capsys.readouterr().err.splitlines()


_GIVEN = "def run(row):\n    return row['given']\n"


@pytest.mark.parametrize("given,error,output", [
    ({"output": None, "error": "model is down"}, "model is down", None),
    ({"output": "half", "error": "cut off", "score": 1.0, "passed": True}, "cut off", "half"),
    ({"output": None, "status": "in_progress"}, 'The task returned the status "in_progress".', None),
    ({"error": {"code": 500}}, '{"code":500}',{"error": {"code": 500}}),
    ({"output": "a", "status": "failed"}, 'The task returned the status "failed".', "a"),
    ({"output": "a", "status": "Error", "error": "no quota"}, "no quota", "a"),
    ({"output": "a", "status": "running", "passed": True}, 'The task returned the status "running".', "a"),
    ({"output": "a", "status": "stopped", "score": 0.9}, 'The task returned the status "stopped".', "a"),
])
def test_cli_counts_an_error_that_the_target_returns(tmp_path, capsys, monkeypatch, given, error, output):
    rows = [{"row_id": ROW_1, "given": {"output": "fine", "score": 1.0}}, {"row_id": ROW_2, "given": given}]
    for gate, code in ((["--max-error-rate", "0"], 5), (["--max-error-rate", "0.5"], 0), ([], 5), (["--fail-under", "0.5"], 5)):
        found, report = _run(tmp_path, capsys, _GIVEN, rows, *gate)
        [run] = report["runs"]
        assert (found, run["gate"]["passed"]) == (code, code == 0)
        assert (run["status"], run["summary"]["completed"], run["summary"]["failed"]) == ("failed", 1, 1)
        row = run["rows"][1]
        assert (row["status"], row["error"], row["output"]) == ("failed", error, output)
        assert "score" not in row and "passed" not in row

    transport = _Transport()
    _use_platform(monkeypatch, transport)
    _run(tmp_path, capsys, _GIVEN, rows, "--dataset-id", "ds-1", "--upload", "--no-trace")
    first, second = transport.calls[-1][2]["items"]
    assert (first["status"], "error" in first) == ("completed", False)
    assert (second["status"], second["error"]) == ("failed", error)


@pytest.mark.parametrize("given", [
    {"status": "pending", "order_id": 5}, {"status": "cancelled"}, {"status": "failed", "reason": "card declined"},
])
def test_cli_judges_a_status_of_the_answer_as_usual(tmp_path, capsys, monkeypatch, given):
    rows = [{"row_id": ROW_1, "given": given}, {"row_id": ROW_2, "given": {**given, "score": 1.0}}]
    transport = _Transport()
    _use_platform(monkeypatch, transport)
    code, report = _run(tmp_path, capsys, _GIVEN, rows, "--dataset-id", "ds-1", "--upload", "--no-trace", "--max-error-rate", "0")
    first, second = report["runs"][0]["rows"]
    assert (code, first["status"], first["output"], "error" in first) == (0, "completed", given, False)
    assert (second["status"], second["score"], second["passed"]) == ("completed", 1.0, True)
    assert [item["status"] for item in transport.calls[-1][2]["items"]] == ["completed", "completed"]


def test_cli_keeps_the_type_of_an_exception_that_the_target_returns(tmp_path, capsys):
    source = "def run(row):\n    return {'output': None, 'error': ValueError('too long')}\n"
    _, report = _run(tmp_path, capsys, source, [{"id": "a"}])
    assert report["runs"][0]["rows"][0]["error"] == "ValueError: too long"


@pytest.mark.parametrize("trace", [[], ["--no-trace"]])
def test_cli_counts_an_exception_that_is_returned_as_a_value(tmp_path, capsys, trace):
    source = (
        "import asyncio\nasync def call():\n    raise ValueError('too long')\n"
        "async def both():\n    return await asyncio.gather(call(), return_exceptions=True)\n"
        "def run(row):\n    return asyncio.run(both())[0]\n"
    )
    code, report = _run(tmp_path, capsys, source, [{"id": "a"}], "--max-error-rate", "0", *trace)
    [row] = report["runs"][0]["rows"]
    assert (code, row["status"], row["error"], "output" in row) == (5, "failed", "ValueError: too long", False)


@pytest.mark.parametrize("given", [
    {"error": None}, {"error": ""}, {"error": "  "}, {"error": False}, {"error": 0}, {"error": []}, {"error": {}},
    {"status": "completed"}, {"status": "Completed", "error": "a warning"}, {"status": "archived"}, {"status": 200}, {"status": None},
])
def test_cli_takes_an_empty_error_and_a_status_of_the_answer_for_no_error(tmp_path, capsys, monkeypatch, given):
    rows = [{"row_id": ROW_1, "given": {"output": "a", "score": 1.0, **given}}]
    transport = _Transport()
    _use_platform(monkeypatch, transport)
    code, report = _run(tmp_path, capsys, _GIVEN, rows, "--dataset-id", "ds-1", "--upload", "--no-trace", "--max-error-rate", "0")
    [row] = report["runs"][0]["rows"]
    assert (code, row["status"], row["score"], row["passed"]) == (0, "completed", 1.0, True)
    [item] = transport.calls[-1][2]["items"]
    assert item["status"] == "completed" and "error" not in item


def test_cli_counts_a_row_that_the_target_skipped(tmp_path, capsys):
    rows = [{"given": {"output": "a", "score": 1.0}}, {"given": {"output": None, "status": "skipped", "passed": True}}]
    code, report = _run(tmp_path, capsys, _GIVEN, rows, "--max-error-rate", "0")
    [run] = report["runs"]
    assert (code, run["summary"]["completed"], run["summary"]["failed"], run["summary"]["skipped"]) == (0, 1, 0, 1)
    assert run["rows"][1]["status"] == "skipped" and "passed" not in run["rows"][1]


@pytest.mark.parametrize("given,counts", [
    ({"passed": None}, True), ({"score": None}, True), ({"passed": "N/A"}, True), ({"score": "N/A", "passed": "running"}, True),
    ({"output": "a"}, False), (None, False), ("N/A", False), ({"score": 0.9, "passed": "N/A"}, False), ({"passed": False}, False),
])
def test_cli_counts_a_verdict_without_a_result_against_the_error_rate(tmp_path, capsys, given, counts):
    rows = [{"given": {"output": "a", "score": 1.0}}, {"given": given}]
    assert _run(tmp_path, capsys, _GIVEN, rows, "--max-error-rate", "0")[0] == (5 if counts else 0)
    assert _run(tmp_path, capsys, _GIVEN, rows, "--max-error-rate", "0.5")[0] == 0
    assert _run(tmp_path, capsys, _GIVEN, rows)[0] == 0  # no gate


@pytest.mark.parametrize("flag", ["--run-id", "--resume"])
@pytest.mark.parametrize("dataset_args", [[], ["--dataset-id", "ds-1"]], ids=["no-dataset-id", "dataset-id"])
def test_cli_run_id_attaches_without_creating_a_run(tmp_path, capsys, monkeypatch, flag, dataset_args):
    app_url = f"https://app.example/dashboard/develop/ds-1?tab=experiments&run={RUN_ID}"
    transport = _Transport(app_url=app_url)
    _use_platform(monkeypatch, transport)

    code, report = _run(
        tmp_path, capsys, _ECHO, [{"row_id": ROW_1}], flag, RUN_ID, "--upload", "--no-trace", *dataset_args
    )

    assert code == 0, report
    posts = [path for method, path, _ in transport.calls if method == "POST"]
    assert posts == [f"/model-hub/experiment-runs/{RUN_ID}/results/"]
    assert report["runs"][0]["run_id"] == RUN_ID
    assert report["runs"][0]["url"] == app_url


def _conflict(message: str):
    from fi.platform._errors import ConflictError

    return ConflictError(message, response=httpx.Response(409, request=httpx.Request("POST", "https://x")), body={})


def test_cli_resume_uploads_only_the_rows_without_a_result(tmp_path, capsys, monkeypatch):
    stored = {ROW_2}

    class Transport(_Transport):
        def raw(self, method, path, *, body=None, **kwargs):
            if path.endswith("/results/"):
                ids = {item["example_id"] for item in body["items"]}
                if ids & stored:
                    raise _conflict("409 terminal run item cannot be overwritten")
                stored.update(ids)
            return super().raw(method, path, body=body, **kwargs)

    _use_platform(monkeypatch, Transport())
    rows = [{"row_id": row} for row in (ROW_1, ROW_2, ROW_3)]

    code, report = _run(tmp_path, capsys, _ECHO, rows, "--resume", RUN_ID, "--upload", "--no-trace")

    assert code == 0, report
    assert stored == {ROW_1, ROW_2, ROW_3}
    assert report["runs"][0]["url_note"] == f"1 of 3 rows already had a result in run {RUN_ID} and keep it"


def test_cli_resume_still_reports_another_conflict(tmp_path, capsys, monkeypatch):
    class Transport(_Transport):
        def raw(self, method, path, **kwargs):
            raise _conflict("409 run plan contains an example outside the dataset version")

    _use_platform(monkeypatch, Transport())
    code, report = _run(tmp_path, capsys, _ECHO, [{"row_id": ROW_1}], "--resume", RUN_ID, "--upload", "--no-trace")
    assert code == 5
    assert "outside the dataset version" in report["runs"][0]["url_note"]


@pytest.mark.parametrize(
    ("rows", "named"),
    [
        ([{"q": "a"}], "'row-0'"),
        ([{"id": ROW_1}, {"id": "ex-2"}], "1 of 2 rows"),
        ([{"row_id": ""}], "no row_id"),
        ([{"row_id": ROW_1, "example_id": "ex-1"}], "'ex-1'"),
    ],
    ids=["no-id", "text-id", "empty-id", "bad-example-id"],
)
def test_cli_refuses_rows_without_a_platform_uuid_before_running_or_uploading(
    tmp_path, capsys, monkeypatch, rows, named
):
    transport = _Transport()
    _use_platform(monkeypatch, transport)
    marker = tmp_path / "ran"
    source = f"def run(row):\n    open({str(marker)!r}, 'w').close()\n    return 1.0\n"

    code, report = _run(tmp_path, capsys, source, rows, "--dataset-id", "ds-1", "--upload")

    assert code == 2
    assert report["error"]["code"] == "INVALID_ROW_IDS"
    assert named in report["error"]["message"]
    assert "row_id" in report["error"]["message"]
    assert transport.calls == []
    assert not marker.exists()

    # The same rows are fine for a run that stays local.
    code, _ = _run(tmp_path, capsys, source, rows, "--dataset-id", "ds-1", "--no-upload")
    assert code == 0


def test_cli_wait_failure_keeps_the_uploaded_run(tmp_path, capsys, monkeypatch):
    from fi.platform.resources.experiments import Experiments

    app_url = "https://app.example/dashboard/develop/ds-1?tab=experiments&run=r"
    transport = _Transport(app_url=app_url)
    _use_platform(monkeypatch, transport)
    waited = []

    def _never_finishes(self, run_id, **kwargs):
        waited.append(run_id)
        raise TimeoutError(f"Experiment run {run_id} did not finish within 600s")

    monkeypatch.setattr(Experiments, "get_external_run", _never_finishes)

    code, report = _run(
        tmp_path, capsys, _ECHO, [{"row_id": ROW_1}], "--dataset-id", "ds-1", "--upload", "--wait", "--no-trace"
    )

    run = report["runs"][0]
    assert code == 5
    assert waited == [run["run_id"]]
    assert run["run_id"] == transport.calls[0][2]["run_id"]
    assert run["url"] == app_url
    assert run["url_note"].startswith(f"results uploaded to run {run['run_id']}")
    assert "did not finish" in run["url_note"]
    assert [path for _, path, _ in transport.calls].count(
        f"/model-hub/experiment-runs/{run['run_id']}/results/"
    ) == 1


@pytest.mark.parametrize("score", ["nan", "inf"])
def test_cli_score_that_is_not_finite_fails_the_gate(tmp_path, capsys, score):
    source = f"def run(row):\n    return {{'output': float('nan'), 'score': float('{score}') if row['n'] else 1.0}}\n"
    target = tmp_path / "eval_t.py"
    target.write_text(source, encoding="utf-8")
    dataset = tmp_path / "rows.json"
    dataset.write_text(json.dumps([{"n": 0}, {"n": 1}]), encoding="utf-8")

    code = experiments_cli_main(["run", str(target), "--dataset", str(dataset), "--fail-under", "0.9"])

    def refuse(constant):
        raise AssertionError(f"{constant} is not valid JSON")

    [run] = json.loads(capsys.readouterr().out, parse_constant=refuse)["runs"]
    assert code == 5
    assert run["status"] == "failed"
    assert run["summary"]["mean_score"] == 1.0
    assert [row.get("passed") for row in run["rows"]] == [True, None]  # no result is no fail
    assert run["rows"][1]["score_error"] == f"score is not a finite number: {score}"
    assert "score" not in run["rows"][1]


@pytest.mark.parametrize("result", ["{'output': 'answer', 'score': float('nan'), 'passed': True}", "float('nan')"])
def test_cli_uploads_the_output_of_a_row_whose_local_score_is_not_finite(tmp_path, capsys, monkeypatch, result):
    source = f"def run(row):\n    return {result} if row['n'] else {{'output': 'other', 'score': 1.0}}\n"
    rows = [{"row_id": ROW_1, "n": 1}, {"row_id": ROW_2, "n": 0}]
    transport = _Transport()
    _use_platform(monkeypatch, transport)

    code, report = _run(tmp_path, capsys, source, rows, "--dataset-id", "ds-1", "--upload", "--no-trace")

    assert code == 5
    [first, second] = transport.calls[-1][2]["items"]
    output = "answer" if "answer" in result else None
    assert (first["status"], first.get("output"), first.get("error")) == ("completed", output, None)
    assert "score_error" not in first
    assert (second["status"], second["output"]) == ("completed", "other")
    # The error rate still counts the row that has no usable score.
    code, _ = _run(tmp_path, capsys, source, rows, "--no-upload", "--max-error-rate", "0.4")
    assert code == 5
    for rate in ("0.5", "100"):
        code, _ = _run(tmp_path, capsys, source, rows, "--no-upload", "--max-error-rate", rate)
        assert code == 0


@pytest.mark.parametrize(
    "result",
    ["np.array([1.0])", "{'score': np.array([[1.0]])}", "np.float32(1)","np.int64(1)", "np.bool_(True)", "{'score': np.float32(1)}", "{'passed': np.bool_(True)}"],
)
def test_cli_counts_numpy_scores(tmp_path, capsys, result):
    source = f"import numpy as np\ndef run(row):\n    return {result}\n"
    code, report = _run(tmp_path, capsys, source, [{"id": "a"}], "--fail-under", "0.9")
    assert code == 0
    row = report["runs"][0]["rows"][0]
    assert row["score"] == 1.0
    assert row["passed"] is True


@pytest.mark.parametrize("passed", ["np.array([False])", "np.array(False)", "np.bool_(False)"])
def test_cli_reads_passed_from_an_array_with_one_element(tmp_path, capsys, passed):
    source = f"import numpy as np\ndef run(row):\n    return {{'score': 0.9, 'passed': {passed}}}\n"
    _, report = _run(tmp_path, capsys, source, [{"id": "a"}])
    assert report["runs"][0]["rows"][0]["passed"] is False


@pytest.mark.parametrize("key", ["passed", "score"])
@pytest.mark.parametrize("word,meaning", [
    ("Pass", True), ("Passed", True), ("passed", True), (" PASS ", True), ("true", True),
    ("Fail", False), ("Failed", False), ("failed", False), ("false", False),
])
def test_cli_reads_the_words_of_the_platform_like_a_boolean(tmp_path, capsys, key, word, meaning):
    source = f"def run(row):\n    return {{'output': 'a', {key!r}: row['value']}}\n"
    results = []
    for value in (word, meaning):
        code, report = _run(tmp_path, capsys, source, [{"value": value}], "--fail-under", "0.5")
        [run] = report["runs"]
        results.append((code, run["summary"], run["gate"], run["rows"][0]["score"], run["rows"][0]["passed"]))
    assert results[0] == results[1]
    assert results[0][0] == (0 if meaning else 1)


@pytest.mark.parametrize("result", [
    {"passed": None}, {"passed": "N/A"}, {"passed": "running"}, {"passed": "error"}, {"passed": ""}, {"passed": 0.5},
    {"score": None}, {"score": "N/A"}, {"score": "running"}, {"score": "running", "passed": "running"}, {"status": "running"},
])
def test_cli_counts_no_result_neither_as_a_pass_nor_as_a_fail(tmp_path, capsys, result):
    source = "def run(row):\n    return row['value'] or 1.0\n"
    rows = [{"value": None}, {"value": {"output": "a", **result}}]
    code, report = _run(tmp_path, capsys, source, rows, "--fail-under", "0.5")
    [run] = report["runs"]
    assert code == 5
    assert run["gate"]["reasons"] == ["1 of 2 rows has no score, so --fail-under cannot pass"]
    assert run["summary"]["mean_score"] == 1.0
    assert "score" not in run["rows"][1] and "passed" not in run["rows"][1]


def test_cli_does_not_make_a_pass_of_a_score_next_to_a_missing_verdict(tmp_path, capsys):
    source = "def run(row):\n    return {'output': 'a', 'score': 0.9, 'passed': row['value']}\n"
    _, report = _run(tmp_path, capsys, source, [{"value": "N/A"}, {"value": None}, {"value": "Failed"}])
    assert [row.get("passed") for row in report["runs"][0]["rows"]] == [None, None, False]


@pytest.mark.parametrize("word,score", [("Passed", 1.0), ("Failed", 0.0)])
def test_cli_reads_the_verdict_when_the_score_is_missing(tmp_path, capsys, word, score):
    _, report = _run(tmp_path, capsys, f"def run(row):\n    return {{'score': None, 'passed': {word!r}}}\n", [{"id": "a"}])
    assert (report["runs"][0]["rows"][0]["score"], report["runs"][0]["rows"][0]["passed"]) == (score, bool(score))


def test_cli_does_not_score_a_text_that_is_the_answer_of_the_target(tmp_path, capsys):
    _, report = _run(tmp_path, capsys, "def run(row):\n    return 'Failed'\n", [{"id": "a"}])
    [row] = report["runs"][0]["rows"]
    assert row["output"] == "Failed" and "score" not in row and "passed" not in row


def test_cli_reports_missing_values_objects_and_other_values(tmp_path, capsys):
    source = (
        "import dataclasses, pandas as pd\n@dataclasses.dataclass\nclass Reply:\n    text: str\n"
        "def run(row):\n    return {'output': [pd.NA, pd.NaT, Reply('hi'), {1}]}\n"
    )
    _, report = _run(tmp_path, capsys, source, [{"id": "a"}])
    assert report["runs"][0]["rows"][0]["output"] == [None, None, {"text": "hi"}, "{1}"]


def test_cli_reports_numpy_outputs_as_json_values(tmp_path, capsys):
    source = "import numpy as np\ndef run(row):\n    return {'output': [np.int64(3), np.array([1.5, 2.5])]}\n"
    _, report = _run(tmp_path, capsys, source, [{"id": "a"}])
    assert report["runs"][0]["rows"][0]["output"] == [3, [1.5, 2.5]]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("rows.csv", "question\nhello\n"),
        ("rows.json", '[{"question": "hello"}]'),
        ("rows.jsonl", '{"question": "hello"}\n'),
    ],
)
def test_cli_reads_a_dataset_with_a_byte_order_mark(tmp_path, capsys, name, text):
    dataset = tmp_path / name
    dataset.write_text(text, encoding="utf-8-sig")
    source = "def run(row):\n    return {'output': row['question']}\n"
    code, report = _run(tmp_path, capsys, source, None, "--dataset", str(dataset))
    assert code == 0
    assert report["runs"][0]["rows"][0]["output"] == "hello"


def test_cli_jsonl_line_ends_only_at_a_newline(tmp_path, capsys):
    text = "one\u2028two\u0085three"
    dataset = tmp_path / "rows.jsonl"
    dataset.write_text(json.dumps({"question": text}, ensure_ascii=False) + "\n", encoding="utf-8")
    source = "def run(row):\n    return {'output': row['question']}\n"
    code, report = _run(tmp_path, capsys, source, None, "--dataset", str(dataset))
    assert code == 0
    assert [row["output"] for row in report["runs"][0]["rows"]] == [text]


def test_cli_keeps_stdout_for_the_report_when_a_target_prints(tmp_path, capsys):
    source = "print('loading')\ndef run(row):\n    print('running')\n    return 1.0\n"
    code, _, err = _run_captured(tmp_path, capsys, source, [{"id": "a"}])
    assert code == 0
    assert err == "loading\nrunning\n"


@pytest.mark.parametrize(
    ("args", "error_code"),
    [
        (["--fail-under", "nan"], "INVALID_FAIL_UNDER"),
        (["--max-error-rate", "nan"], "INVALID_MAX_ERROR_RATE"),
        (["--max-error-rate=-0.1"], "INVALID_MAX_ERROR_RATE"),
    ],
)
def test_cli_refuses_a_threshold_out_of_range(tmp_path, capsys, args, error_code):
    code, report = _run(tmp_path, capsys, _ECHO, [{"id": "a"}], *args)
    assert code == 2
    assert report["error"]["code"] == error_code


def test_cli_limit_applies_to_a_local_dataset(tmp_path, capsys):
    rows = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    code, report = _run(tmp_path, capsys, _ECHO, rows, "--limit", "2")
    assert code == 0
    assert [row["row_id"] for row in report["runs"][0]["rows"]] == ["a", "b"]

    for limit in ("0", "-1"):
        code, report = _run(tmp_path, capsys, _ECHO, rows, "--limit", limit)
        assert code == 2
        assert report["error"]["code"] == "INVALID_LIMIT"


def test_cli_empty_dataset_is_an_error(tmp_path, capsys):
    code, report = _run(tmp_path, capsys, _ECHO, [])
    assert code == 2
    assert report["error"]["code"] == "EMPTY_DATASET"
    assert "rows.json" in report["error"]["message"]


def test_cli_loads_a_target_with_postponed_dataclass_annotations(tmp_path, capsys):
    source = (
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "from typing import ClassVar\n"
        "@dataclass\n"
        "class Case:\n"
        "    kind: ClassVar[str] = 'x'\n"
        "    score: float = 1.0\n"
        "def run(row):\n"
        "    return Case().score\n"
    )
    code, report = _run(tmp_path, capsys, source, [{"id": "a"}])
    assert code == 0, report


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, "AUTH_FAILED"), (403, "AUTH_FAILED"), (404, "DATASET_NOT_FOUND"), (500, "DATASET_FETCH_FAILED")],
)
@pytest.mark.parametrize("flag", ["--dataset-id", "--dataset-name"])
def test_cli_maps_platform_refusals_to_error_codes(tmp_path, capsys, monkeypatch, flag, status, expected):
    class _Refused(Exception):
        status_code = status

    class _Datasets:
        def list(self, **kwargs):
            raise _Refused("refused")

        def get_examples(self, dataset_id, **kwargs):
            raise _Refused("refused")

    _use_platform(monkeypatch, datasets=_Datasets())
    code, report = _run(tmp_path, capsys, _ECHO, None, flag, "ds-1")
    assert code == 2
    assert report["error"]["code"] == expected


def test_blank_base_url_is_reported_and_does_not_matter_for_a_local_run(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("FI_BASE_URL", "")
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")
    code, report = _run(tmp_path, capsys, _ECHO, None, "--dataset-id", ROW_1)
    assert code == 2 and "FI_BASE_URL is empty" in report["error"]["message"]
    code, _ = _run(tmp_path, capsys, _ECHO, [{"row_id": ROW_1}], "--no-upload")
    assert code == 0


_LOCAL_SCORES_NOTE = (
    "Note: local scores (score/passed) are evaluated locally only and are not uploaded to FutureAGI; "
    "attach platform evaluators to score runs on the platform.\n"
)
_NO_SCORE = "def run(row):\n    return {'output': 'answer'}\n"


def test_cli_upload_notes_on_stderr_that_local_scores_stay_local(tmp_path, capsys, monkeypatch):
    source = (
        "def run(row):\n"
        "    if row['kind'] == 'crash':\n"
        "        raise RuntimeError('boom')\n"
        "    return {'output': 'answer', 'score': 1.0 if row['kind'] == 'good' else 0.0}\n"
    )
    rows = [{"row_id": ROW_1, "kind": "good"}, {"row_id": ROW_2, "kind": "bad"}, {"row_id": ROW_3, "kind": "crash"}]
    transport = _Transport()
    _use_platform(monkeypatch, transport)

    # The helper parses the whole of stdout, so a note there would fail the test.
    code, report, err = _run_captured(
        tmp_path, capsys, source, rows, "--dataset-id", "ds-1", "--upload", "--no-trace"
    )

    assert err == _LOCAL_SCORES_NOTE
    assert code == report["exit_code"] == 5
    (run,) = report["runs"]
    assert [(r["status"], r.get("score"), r.get("passed")) for r in run["rows"]] == [
        ("completed", 1.0, True),
        ("completed", 0.0, False),
        ("failed", None, None),
    ]
    assert run["summary"] == {"trials": 3, "completed": 2, "failed": 1, "skipped": 0, "mean_score": 0.5}
    uploaded = transport.calls[-1][2]["items"]
    assert len(uploaded) == 3
    assert not any("score" in item or "passed" in item for item in uploaded)


@pytest.mark.parametrize("result", ["{'output': 'a', 'passed': True}", "{'score': None, 'passed': False}", "0.5"])
def test_cli_upload_note_covers_every_kind_of_local_score(tmp_path, capsys, monkeypatch, result):
    _use_platform(monkeypatch, _Transport())
    _, _, err = _run_captured(
        tmp_path,
        capsys,
        f"def run(row):\n    return {result}\n",
        [{"row_id": ROW_1}],
        "--dataset-id",
        "ds-1",
        "--upload",
        "--no-trace",
    )
    assert err == _LOCAL_SCORES_NOTE


def test_cli_upload_notes_local_scores_once_for_several_targets(tmp_path, capsys, monkeypatch):
    _use_platform(monkeypatch, _Transport())
    for name in ("eval_a.py", "eval_b.py"):
        (tmp_path / name).write_text(_ECHO, encoding="utf-8")
    dataset = tmp_path / "rows.json"
    dataset.write_text(json.dumps([{"row_id": ROW_1}]), encoding="utf-8")

    code = experiments_cli_main(
        ["run", str(tmp_path), "--dataset", str(dataset), "--dataset-id", "ds-1", "--upload", "--no-trace", "--json"]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert len(json.loads(captured.out)["runs"]) == 2
    assert captured.err == _LOCAL_SCORES_NOTE


@pytest.mark.parametrize(
    ("source", "upload_args"),
    [(_NO_SCORE, ["--upload"]), (_ECHO, []), (_ECHO, ["--upload", "--no-upload"])],
    ids=["upload-without-scores", "local-run", "no-upload-wins"],
)
def test_cli_has_no_local_scores_note_when_nothing_is_withheld(tmp_path, capsys, monkeypatch, source, upload_args):
    _use_platform(monkeypatch, _Transport())
    # Dataset columns named like results are inputs, not local scores.
    rows = [{"row_id": ROW_1, "score": 1.0, "passed": True}]
    code, _, err = _run_captured(
        tmp_path, capsys, source, rows, "--dataset-id", "ds-1", "--no-trace", *upload_args
    )
    assert code == 0
    assert err == ""
