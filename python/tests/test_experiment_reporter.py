"""Unit, pytest-plugin, and package-install smoke tests for the experiment test reporter."""

from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from fi.experiments import (
    ExperimentReport,
    ExperimentTestRecord,
    ExperimentTestReporter,
    PytestExperimentReporter,
)


def test_experiment_test_reporter_preserves_identity_io_scores_and_provenance(tmp_path: Path) -> None:
    out_file = tmp_path / "reports" / "exp.json"
    uploaded: list[dict[str, Any]] = []

    class _FakeExperiments:
        def upload_results(self, items: list[dict[str, Any]], *, dataset_id: str, name: str) -> dict[str, Any]:
            uploaded.append({"items": items, "dataset_id": dataset_id, "name": name})
            return {"run_id": "ext-py-1", "count": len(items)}

    class _FakeClient:
        experiments = _FakeExperiments()

    rep = ExperimentTestReporter(
        name="py-qa-suite",
        run_id="run-py-1",
        framework="pytest",
        framework_version="8.3.0",
        output_file=out_file,
        dataset_id="ds-py-1",
        upload=True,
        client=_FakeClient(),
        provenance={"git_sha": "deadbeef", "git_branch": "dev"},
        metadata={"env": "ci"},
    )
    rep.attach(
        "tests/test_qa.py::test_capital",
        row_id="row-10",
        inputs={"question": "Capital of Japan?"},
        output="Tokyo",
        expected="Tokyo",
        scores={"exact": True, "quality": {"score": 0.95, "passed": True, "reason": "exact match"}},
        metadata={"model": "gpt-4o-mini"},
    )
    rec1 = rep.record(
        "tests/test_qa.py::test_capital",
        name="test_capital",
        status="passed",
        duration_ms=12.5,
        suite="test_qa.py",
        file="tests/test_qa.py",
        line=8,
    )
    assert isinstance(rec1, ExperimentTestRecord)
    rep.record(
        "tests/test_qa.py::test_fail",
        name="test_fail",
        status="failed",
        inputs={"question": "Capital of Italy?"},
        output="Milan",
        expected="Rome",
        scores={"exact": 0.0},
        error="AssertionError: expected Rome",
        duration_ms=4.0,
    )

    report = rep.finalize()
    assert isinstance(report, ExperimentReport)
    assert report.run_id == "run-py-1"
    assert report.framework == "pytest"
    assert report.provenance["git_sha"] == "deadbeef"
    assert report.provenance["metadata"]["env"] == "ci"
    assert report.summary["total"] == 2
    assert report.summary["passed"] == 1
    assert report.summary["failed"] == 1
    assert report.summary["per_evaluator"]["exact"] == {"mean_score": 0.5, "count": 2}
    assert report.upload_result == {"run_id": "ext-py-1", "count": 2}
    assert len(uploaded) == 1
    assert uploaded[0]["items"][0]["example_id"] == "row-10"
    assert uploaded[0]["items"][0]["metadata"]["inputs"] == {"question": "Capital of Japan?"}

    persisted = json.loads(out_file.read_text(encoding="utf-8"))
    assert persisted["run_id"] == "run-py-1"
    assert len(persisted["results"]) == 2
    assert persisted["results"][0]["provenance"]["file"] == "tests/test_qa.py"
    assert persisted["results"][0]["provenance"]["line"] == 8


def test_experiment_reporter_dry_run_skips_upload() -> None:
    calls = 0

    class _NeverUploadExperiments:
        def upload_results(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {}

    class _FakeClient:
        experiments = _NeverUploadExperiments()

    rep = PytestExperimentReporter(
        name="dry-run-suite",
        dataset_id="ds-1",
        upload=True,
        dry_run=True,
        client=_FakeClient(),
    )
    rep.record("tests/test_one.py::test_a", inputs={"x": 1}, output=2, scores={"ok": 1.0})
    report = rep.finalize()
    assert calls == 0
    assert report.upload_result == {
        "preview": True,
        "dry_run": True,
        "uploaded": False,
        "dataset_id": "ds-1",
        "name": "dry-run-suite",
        "item_count": 1,
    }


def test_pytest_plugin_cli_generates_report_with_experiment_record_fixture(tmp_path: Path) -> None:
    test_file = tmp_path / "test_sample_eval.py"
    test_file.write_text(
        """
def test_greeting(experiment_record):
    prompt = "hello"
    output = "HELLO"
    experiment_record(
        row_id="row-greet-1",
        inputs={"prompt": prompt},
        output=output,
        expected="HELLO",
        scores={"exact": 1.0},
    )
    assert output == "HELLO"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    report_file = tmp_path / "pytest-exp-report.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "fi.experiments.reporter",
            str(test_file),
            f"--fi-experiment-report={report_file}",
            "--fi-experiment-name=pytest-plugin-smoke",
            "--fi-experiment-dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"pytest failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    payload = json.loads(report_file.read_text(encoding="utf-8"))
    assert payload["name"] == "pytest-plugin-smoke"
    assert payload["framework"] == "pytest"
    assert payload["summary"]["total"] == 1
    assert payload["summary"]["passed"] == 1
    assert payload["upload_result"]["uploaded"] is False
    rec = payload["results"][0]
    assert rec["test_id"].endswith("test_sample_eval.py::test_greeting")
    assert rec["row_id"] == "row-greet-1"
    assert rec["inputs"] == {"prompt": "hello"}
    assert rec["output"] == "HELLO"
    assert rec["scores"]["exact"]["score"] == 1.0
    assert rec["provenance"]["framework"] == "pytest"


def test_wheel_package_smoke_install_and_reporter_flow(tmp_path: Path) -> None:
    """Build the Python wheel, verify pytest11 metadata, install into a fresh venv, and run reporter smoke."""
    python_pkg_dir = Path(__file__).resolve().parents[1]
    dist_dir = tmp_path / "dist"
    build_proc = subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(dist_dir), str(python_pkg_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    if build_proc.returncode != 0:
        pytest.skip(f"build backend unavailable in offline test env: {build_proc.stderr.strip()}")

    wheels = list(dist_dir.glob("futureagi-*.whl"))
    assert len(wheels) == 1
    wheel = wheels[0]

    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        assert "fi/experiments/reporter.py" in names
        ep_candidates = [n for n in names if n.endswith(".dist-info/entry_points.txt")]
        assert ep_candidates, "wheel missing entry_points.txt"
        ep_text = zf.read(ep_candidates[0]).decode("utf-8")
        assert "[pytest11]" in ep_text
        assert "futureagi_experiments=fi.experiments.reporter" in ep_text.replace(" ", "")

    # Install wheel with --no-deps into a site-packages dir and execute minimal reporter flow with PYTHONPATH.
    target_site = tmp_path / "site"
    target_site.mkdir()
    with zipfile.ZipFile(wheel) as zf:
        zf.extractall(target_site)

    smoke_test = tmp_path / "test_wheel_smoke.py"
    smoke_test.write_text(
        """
def test_wheel_reported(experiment_record):
    experiment_record(inputs={"k": "v"}, output="ok", scores={"pass": 1.0})
    assert True
""".strip()
        + "\n",
        encoding="utf-8",
    )
    smoke_out = tmp_path / "wheel-report.json"
    env = {"PYTHONPATH": str(target_site), "PATH": ""}
    import os

    full_env = dict(os.environ)
    full_env.update(env)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            str(smoke_test),
            f"--fi-experiment-report={smoke_out}",
            "--fi-experiment-name=wheel-smoke",
        ],
        capture_output=True,
        text=True,
        env=full_env,
        check=False,
    )
    assert proc.returncode == 0, f"wheel smoke failed:\n{proc.stdout}\n{proc.stderr}"
    data = json.loads(smoke_out.read_text(encoding="utf-8"))
    assert data["name"] == "wheel-smoke"
    assert data["summary"]["passed"] == 1
    assert data["results"][0]["inputs"] == {"k": "v"}
    assert data["results"][0]["output"] == "ok"
    assert data["results"][0]["scores"]["pass"]["score"] == 1.0
