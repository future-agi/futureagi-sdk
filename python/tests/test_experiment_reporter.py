"""Unit, pytest-plugin, and package-install smoke tests for the experiment test reporter."""

from __future__ import annotations

import json
import os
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


def test_numpy_scores_count_and_a_nan_score_leaves_the_mean_alone() -> None:
    np = pytest.importorskip("numpy")
    reporter = ExperimentTestReporter(dry_run=True)
    reporter.record("t-1", scores={"acc": np.float32(1), "n": np.int64(3), "ok": np.bool_(True)})
    reporter.record("t-2", scores={"acc": float("nan"), "only": float("nan")})
    summary = reporter.finalize().summary

    assert reporter.records[0].scores["ok"] == {"score": 1.0, "passed": True}
    assert summary["per_evaluator"]["acc"] == {"mean_score": 1.0, "count": 1}
    assert summary["per_evaluator"]["only"] == {"mean_score": None, "count": 0}
    assert summary["mean_score"] == pytest.approx(5 / 3)


@pytest.mark.parametrize("raw,expected", [
    ("Passed", {"score": 1.0, "passed": True}),
    ("Pass", {"score": 1.0, "passed": True}),
    ("Failed", {"score": 0.0, "passed": False}),
    ("fail", {"score": 0.0, "passed": False}),
    ({"passed": True}, {"score": 1.0, "passed": True}),
    ({"passed": "Failed", "reason": "too long"}, {"score": 0.0, "passed": False, "reason": "too long"}),
    ({"score": 0.4, "passed": "Failed"}, {"score": 0.4, "passed": False}),
    ({"score": 0.4, "passed": "N/A"}, {"score": 0.4}),
    ({"passed": None, "reason": "judge did not answer"}, {"score": None, "reason": "judge did not answer"}),
    ({"score": None}, {"score": None}),
    ({"score": None, "passed": "Passed"}, {"score": 1.0, "passed": True}),
    (float("nan"), {"score": None}),
    ({"status": "running"}, {"score": None}),
    ("N/A", {"score": None}),
    ("running", {"score": None}),
    (None, {"score": None}),
    ({}, {"score": None}),
])
def test_a_score_without_a_result_is_no_pass_no_fail_and_not_in_the_mean(raw: Any, expected: dict) -> None:
    reporter = ExperimentTestReporter(dry_run=True)
    reporter.record("t-1", scores={"judge": 0.9})
    reporter.record("t-2", scores={"judge": raw})

    assert reporter.records[1].scores["judge"] == expected
    counted = [0.9] + ([] if expected["score"] is None else [expected["score"]])
    judge = reporter.finalize().summary["per_evaluator"]["judge"]
    assert judge == {"mean_score": pytest.approx(sum(counted) / len(counted)), "count": len(counted)}


@pytest.mark.parametrize("status,expected", [
    ("Pass", "passed"), ("Passed", "passed"), ("Fail", "failed"), ("Failed", "failed"), ("error", "error"), ("other", "failed"),
    ("running", "skipped"), ("Running", "skipped"), ("pending", "skipped"), ("NotStarted", "skipped"),
    ("not_started", "skipped"), ("N/A", "skipped"),
    (None, "skipped"), ("", "skipped"),
])
def test_a_test_that_still_runs_did_not_pass_and_did_not_fail(status: Any, expected: str) -> None:
    reporter = ExperimentTestReporter(dry_run=True)
    assert reporter.record("t-1", status=status).status == expected
    assert reporter.record("t-2").status == "passed"


def test_the_report_file_is_strict_json(tmp_path: Path) -> None:
    reporter = ExperimentTestReporter(dry_run=True, output_file=tmp_path / "report.json")
    reporter.record("t-1", output={"at": Path("a/b")}, scores={"judge": float("nan")})
    reporter.finalize()

    def refuse(constant: str) -> None:
        raise AssertionError(f"{constant} is not valid JSON")

    [result] = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"), parse_constant=refuse)["results"]
    assert result["output"] == {"at": str(Path("a/b"))}
    assert result["scores"]["judge"]["score"] is None


def test_experiment_test_reporter_preserves_identity_io_scores_and_provenance(
    tmp_path: Path,
) -> None:
    out_file = tmp_path / "reports" / "exp.json"
    uploaded: list[dict[str, Any]] = []

    class _FakeExperiments:
        def upload_results(
            self, items: list[dict[str, Any]], *, dataset_id: str, name: str
        ) -> dict[str, Any]:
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
        scores={
            "exact": True,
            "quality": {"score": 0.95, "passed": True, "reason": "exact match"},
        },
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
    assert uploaded[0]["items"][0]["metadata"]["inputs"] == {
        "question": "Capital of Japan?"
    }
    assert "scores" not in uploaded[0]["items"][0]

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
    rep.record(
        "tests/test_one.py::test_a", inputs={"x": 1}, output=2, scores={"ok": 1.0}
    )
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


def test_pytest_plugin_cli_generates_report_with_experiment_record_fixture(
    tmp_path: Path,
) -> None:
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
    assert proc.returncode == 0, (
        f"pytest failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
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


def test_pytest_plugin_records_teardown_failures_as_failed_and_never_completed(
    tmp_path: Path,
) -> None:
    test_file = tmp_path / "test_teardown_failure.py"
    test_file.write_text(
        """
import pytest


@pytest.fixture
def failing_yield_fixture():
    yield "ready"
    raise RuntimeError("fixture teardown boom")


@pytest.fixture
def failing_finalizer_fixture(request):
    def _boom():
        raise RuntimeError("finalizer boom")

    request.addfinalizer(_boom)
    return "ready"


def test_pass_body_yield_teardown_fails(failing_yield_fixture, experiment_record):
    experiment_record(
        row_id="row-td-1",
        inputs={"prompt": "hi"},
        output="HI",
        scores={"exact": 1.0},
    )
    assert failing_yield_fixture == "ready"


def test_pass_body_finalizer_fails(failing_finalizer_fixture):
    assert failing_finalizer_fixture == "ready"


def test_fail_body_and_teardown_preserves_both_errors(failing_yield_fixture):
    assert failing_yield_fixture == "wrong", "body assertion failed"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    report_file = tmp_path / "teardown-report.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "fi.experiments.reporter",
            str(test_file),
            f"--fi-experiment-report={report_file}",
            "--fi-experiment-name=teardown-failure-check",
            "--fi-experiment-dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0, (
        "pytest should exit non-zero when fixture teardown raises"
    )
    payload = json.loads(report_file.read_text(encoding="utf-8"))
    assert payload["summary"]["total"] == 3
    assert payload["summary"]["passed"] == 0
    assert payload["summary"]["failed"] == 3
    assert payload["summary"]["error_rate"] == 1.0

    by_name = {rec["name"]: rec for rec in payload["results"]}
    yield_rec = by_name["test_pass_body_yield_teardown_fails"]
    assert yield_rec["status"] == "failed"
    assert "fixture teardown boom" in yield_rec["error"]
    assert yield_rec["row_id"] == "row-td-1"
    assert yield_rec["inputs"] == {"prompt": "hi"}
    assert yield_rec["output"] == "HI"
    assert yield_rec["scores"]["exact"]["score"] == 1.0
    assert yield_rec["provenance"]["teardown_failed"] is True

    fin_rec = by_name["test_pass_body_finalizer_fails"]
    assert fin_rec["status"] == "failed"
    assert "finalizer boom" in fin_rec["error"]
    assert fin_rec["provenance"]["teardown_failed"] is True

    both_rec = by_name["test_fail_body_and_teardown_preserves_both_errors"]
    assert both_rec["status"] == "failed"
    assert "body assertion failed" in both_rec["error"]
    assert "fixture teardown boom" in both_rec["error"]
    assert both_rec["provenance"]["teardown_failed"] is True


def test_pytest_teardown_failure_never_uploads_as_completed() -> None:
    uploaded_batches: list[list[dict[str, Any]]] = []

    class _FakeExperiments:
        def upload_results(
            self, items: list[dict[str, Any]], *, dataset_id: str, name: str
        ) -> dict[str, Any]:
            uploaded_batches.append(items)
            return {"count": len(items), "dataset_id": dataset_id, "name": name}

    class _FakeClient:
        experiments = _FakeExperiments()

    class _FakeExcInfo:
        typename = "RuntimeError"
        value = RuntimeError("cleanup failed")

    class _FakeItem:
        nodeid = "tests/test_td.py::test_cleanup"
        name = "test_cleanup"
        location = ("tests/test_td.py", 10, "test_cleanup")
        parent = None

    class _FakeCall:
        def __init__(
            self, when: str, excinfo: Any = None, duration: float = 0.01
        ) -> None:
            self.when = when
            self.excinfo = excinfo
            self.duration = duration

    rep = PytestExperimentReporter(
        name="upload-teardown-check",
        dataset_id="ds-td-1",
        upload=True,
        client=_FakeClient(),
    )
    item = _FakeItem()
    rep.attach(item.nodeid, inputs={"q": "x"}, output="y", scores={"ok": 1.0})
    rep.pytest_runtest_makereport(item, _FakeCall("call", excinfo=None, duration=0.05))
    rep.pytest_runtest_makereport(
        item, _FakeCall("teardown", excinfo=_FakeExcInfo(), duration=0.02)
    )

    report = rep.finalize()
    assert report.summary["passed"] == 0
    assert report.summary["failed"] == 1
    assert len(uploaded_batches) == 1
    item_payload = uploaded_batches[0][0]
    assert item_payload["status"] == "failed"
    assert "cleanup failed" in item_payload["error"]
    assert item_payload["output"] == "y"
    assert item_payload["latency_ms"] == pytest.approx(70.0)


def test_wheel_package_smoke_opt_in_and_reporter_flow(tmp_path: Path) -> None:
    """Build wheel, verify no pytest11 auto-load, and verify explicit -p / pytest_plugins opt-in."""
    python_pkg_dir = Path(__file__).resolve().parents[1]
    dist_dir = tmp_path / "dist"
    build_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            "--outdir",
            str(dist_dir),
            str(python_pkg_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if build_proc.returncode != 0:
        pytest.skip(
            f"build backend unavailable in offline test env: {build_proc.stderr.strip()}"
        )

    wheels = list(dist_dir.glob("futureagi-*.whl"))
    assert len(wheels) == 1
    wheel = wheels[0]

    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        assert "fi/experiments/reporter.py" in names
        for ep_name in (n for n in names if n.endswith(".dist-info/entry_points.txt")):
            ep_text = zf.read(ep_name).decode("utf-8")
            assert "[pytest11]" not in ep_text, (
                "pytest11 entry point must not auto-load"
            )
            assert "futureagi_experiments" not in ep_text

    # Install wheel with --no-deps into a site-packages dir and verify opt-in behavior.
    target_site = tmp_path / "site"
    target_site.mkdir()
    with zipfile.ZipFile(wheel) as zf:
        zf.extractall(target_site)

    full_env = dict(os.environ)
    full_env["PYTHONPATH"] = str(target_site)

    # 1. Plain pytest --help and --fixtures must NOT expose reporter options or fixture.
    help_proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-o", "addopts=", "--help"],
        capture_output=True,
        text=True,
        env=full_env,
        check=False,
    )
    assert help_proc.returncode == 0, f"pytest --help failed:\n{help_proc.stderr}"
    assert "--fi-experiment-report" not in help_proc.stdout

    plain_test = tmp_path / "test_plain.py"
    plain_test.write_text("def test_plain():\n    assert True\n", encoding="utf-8")
    fixtures_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "--fixtures",
            str(plain_test),
        ],
        capture_output=True,
        text=True,
        env=full_env,
        check=False,
    )
    assert fixtures_proc.returncode == 0, (
        f"pytest --fixtures failed:\n{fixtures_proc.stderr}"
    )
    assert "experiment_record" not in fixtures_proc.stdout

    # 2. Explicit opt-in via `-p fi.experiments.reporter` succeeds and writes report.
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
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-p",
            "fi.experiments.reporter",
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

    # 3. Explicit opt-in via `pytest_plugins = ["fi.experiments.reporter"]` also works.
    conftest_dir = tmp_path / "conftest_optin"
    conftest_dir.mkdir()
    (conftest_dir / "conftest.py").write_text(
        'pytest_plugins = ["fi.experiments.reporter"]\n', encoding="utf-8"
    )
    (conftest_dir / "test_conftest_smoke.py").write_text(
        """
def test_via_conftest(experiment_record):
    experiment_record(inputs={"mode": "conftest"}, output="done", scores={"ok": True})
    assert True
""".strip()
        + "\n",
        encoding="utf-8",
    )
    conftest_out = tmp_path / "conftest-report.json"
    conftest_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            str(conftest_dir),
            f"--fi-experiment-report={conftest_out}",
            "--fi-experiment-name=conftest-smoke",
        ],
        capture_output=True,
        text=True,
        env=full_env,
        check=False,
    )
    assert conftest_proc.returncode == 0, (
        f"conftest opt-in smoke failed:\n{conftest_proc.stdout}\n{conftest_proc.stderr}"
    )
    conftest_data = json.loads(conftest_out.read_text(encoding="utf-8"))
    assert conftest_data["name"] == "conftest-smoke"
    assert conftest_data["summary"]["passed"] == 1
    assert conftest_data["results"][0]["output"] == "done"
