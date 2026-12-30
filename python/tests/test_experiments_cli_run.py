"""Unit tests for `python -m fi.experiments run` aligned with futureagi-cli#119."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from fi.experiments.__main__ import main as experiments_cli_main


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
    dataset_file.write_text(json.dumps([{"id": "ex-1", "q": "hi"}]), encoding="utf-8")

    monkeypatch.setenv("FI_API_KEY", "test-ak")
    monkeypatch.setenv("FI_SECRET_KEY", "test-sk")
    monkeypatch.setenv("FI_BASE_URL", "https://api.futureagi.com")

    uploaded_calls = []

    class _FakeExp:
        def upload_results(self, rows, *, dataset_id, name):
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
    dataset_file.write_text(json.dumps([{"id": "ex-1"}]), encoding="utf-8")

    monkeypatch.setenv("FI_API_KEY", "test-ak")
    monkeypatch.setenv("FI_SECRET_KEY", "test-sk")

    class _FakeExp:
        def upload_results(self, rows, *, dataset_id, name):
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
    dataset_file.write_text(json.dumps([{"id": "ex-1"}]), encoding="utf-8")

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
    dataset_file.write_text(json.dumps([{"id": "ex-1"}]), encoding="utf-8")

    monkeypatch.setenv("FI_API_KEY", "test-ak")
    monkeypatch.setenv("FI_SECRET_KEY", "test-sk")
    uploaded_dataset_ids = []

    class _FakeDatasets:
        def list(self, **kwargs):
            return [{"id": "ds-resolved", "name": "friendly-name"}]

    class _FakeExp:
        def upload_results(self, rows, *, dataset_id, name):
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
    dataset_file.write_text(json.dumps([{"id": "ex-1"}]), encoding="utf-8")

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
    assert code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["runs"][0]["summary"]["mean_score"] == 0.0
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
                        {"row_id": "row-a", "values": {"question": "first"}},
                        {"row_id": "row-b", "values": {"question": "second"}},
                    ],
                    "has_more": True,
                }
            return {
                "examples": [{"row_id": "row-c", "values": {"question": "third"}}],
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
            "--run-id",
            "run-1",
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
    assert [row["row_id"] for row in rows] == ["row-a", "row-b", "row-c"]
    assert [row["values"]["question"] for row in rows] == ["first", "second", "third"]
    assert kwargs == {
        "dataset_id": "ds-platform",
        "experiment_id": "exp-1",
        "run_id": "run-1",
        "name": "platform-run",
        "wait": False,
    }
    report = json.loads(capsys.readouterr().out)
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
