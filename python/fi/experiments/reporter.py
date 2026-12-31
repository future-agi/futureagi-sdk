"""Experiment test reporter and pytest plugin for Future AGI SDK."""

from __future__ import annotations

import json
import math
import os
import platform
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Union

from fi.experiments._verdict import read_score, read_verdict
from fi.utils._json_values import to_builtin, to_json_value

try:
    import pytest  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - pytest is an optional runtime dependency
    pytest = None  # type: ignore[assignment]

ScoreInput = Union[int, float, bool, str, None, Mapping[str, Any]]  # noqa: UP007


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def _finite(score: float | None) -> float | None:
    return score if score is not None and math.isfinite(score) else None


def _normalize_score(raw: ScoreInput) -> dict[str, Any]:
    """The score, None for no result, and the verdict when there is one."""
    raw = to_builtin(raw)
    if raw is None or isinstance(raw, (bool, str)):
        verdict = read_verdict(raw)
        return {"score": None} if verdict is None else {"score": float(verdict), "passed": verdict}
    if isinstance(raw, (int, float)):
        return {"score": _finite(float(raw))}
    if isinstance(raw, Mapping):
        out: dict[str, Any] = {"score": _finite(read_score(dict(raw)))}
        passed = read_verdict(raw.get("passed"))
        if passed is not None:
            out["passed"] = passed
        if "reason" in raw and raw["reason"] is not None:
            out["reason"] = str(raw["reason"])
        if "metadata" in raw and isinstance(raw["metadata"], Mapping):
            out["metadata"] = dict(raw["metadata"])
        return out
    raise TypeError(f"Unsupported experiment score value: {type(raw).__name__}")


def _normalize_scores(
    scores: Mapping[str, ScoreInput] | None,
) -> dict[str, dict[str, Any]]:
    if not scores:
        return {}
    return {str(name): _normalize_score(val) for name, val in scores.items()}


# A test without a result did not pass and did not fail.
_WITHOUT_RESULT = frozenset(
    {"", "none", "null", "n/a", "pending", "queued", "notstarted", "not_started", "running", "processing"}
)


def _normalize_status(status: str | None) -> str:
    lowered = str(status or "").strip().lower()
    if lowered in ("pass", "passed"):
        return "passed"
    if lowered in ("skip", "skipped", "xfailed") or lowered in _WITHOUT_RESULT:
        return "skipped"
    if lowered == "error":
        return "error"
    return "failed"


@dataclass
class ExperimentTestRecord:
    """Single test-case experiment record preserving identity, I/O, scores, and provenance."""

    test_id: str
    name: str
    status: str = "passed"
    row_id: str | None = None
    inputs: dict[str, Any] = field(default_factory=dict)
    output: Any = None
    expected: Any = None
    scores: dict[str, dict[str, Any]] = field(default_factory=dict)
    error: str | None = None
    duration_ms: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)
    provenance: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "test_id": self.test_id,
            "name": self.name,
            "status": self.status,
            "inputs": dict(self.inputs),
            "scores": {k: dict(v) for k, v in self.scores.items()},
            "duration_ms": float(self.duration_ms),
            "metadata": dict(self.metadata),
            "provenance": dict(self.provenance),
        }
        if self.row_id is not None:
            payload["row_id"] = self.row_id
        if self.output is not None:
            payload["output"] = self.output
        if self.expected is not None:
            payload["expected"] = self.expected
        if self.error is not None:
            payload["error"] = self.error
        return payload


@dataclass
class ExperimentReport:
    """Aggregated experiment report produced by a test reporter."""

    run_id: str
    name: str
    framework: str
    provenance: dict[str, Any]
    results: list[ExperimentTestRecord]
    summary: dict[str, Any]
    schema_version: str = "1.0"
    upload_result: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "name": self.name,
            "framework": self.framework,
            "provenance": dict(self.provenance),
            "results": [r.to_dict() for r in self.results],
            "summary": dict(self.summary),
        }
        if self.upload_result is not None:
            data["upload_result"] = dict(self.upload_result)
        return data

    def to_upload_items(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for rec in self.results:
            item_status = (
                "completed"
                if rec.status == "passed"
                else ("skipped" if rec.status == "skipped" else "failed")
            )
            item: dict[str, Any] = {
                "example_id": rec.row_id or rec.test_id,
                "row_id": rec.row_id or rec.test_id,
                "status": item_status,
                "output": rec.output,
                "latency_ms": rec.duration_ms,
                "metadata": {
                    "test_id": rec.test_id,
                    "name": rec.name,
                    "inputs": dict(rec.inputs),
                    "provenance": dict(rec.provenance),
                    "run_id": self.run_id,
                    **rec.metadata,
                },
            }
            if rec.expected is not None:
                item["metadata"]["expected"] = rec.expected
            if rec.error is not None:
                item["error"] = rec.error
            items.append(item)
        return items

    def write_json(self, output_path: str | Path) -> Path:
        target = Path(output_path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(to_json_value(self.to_dict()), indent=2) + "\n", encoding="utf-8"
        )
        return target


class ExperimentTestReporter:
    """Framework-agnostic experiment test reporter that collects results and builds reports."""

    def __init__(
        self,
        *,
        name: str = "sdk-test-experiment",
        run_id: str | None = None,
        framework: str = "pytest",
        framework_version: str | None = None,
        output_file: str | Path | None = None,
        dataset_id: str | None = None,
        upload: bool = False,
        dry_run: bool = False,
        no_upload: bool = False,
        client: Any = None,
        provenance: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        on_report: Callable[[ExperimentReport], Any] | None = None,
    ) -> None:
        self.name = name
        self.run_id = run_id or str(uuid.uuid4())
        self.framework = framework
        self.framework_version = framework_version
        self.output_file = Path(output_file) if output_file is not None else None
        self.dataset_id = dataset_id
        self.upload = upload
        self.dry_run = dry_run
        self.no_upload = no_upload
        self.client = client
        self._extra_provenance = dict(provenance or {})
        self._metadata = dict(metadata or {})
        self._on_report = on_report
        self._started_monotonic = time.monotonic()
        self._started_at = str(
            self._extra_provenance.get("started_at") or _utc_now_iso()
        )
        self._records: list[ExperimentTestRecord] = []
        self._attachments: dict[str, dict[str, Any]] = {}
        self.last_report: ExperimentReport | None = None

    @property
    def records(self) -> Sequence[ExperimentTestRecord]:
        return tuple(self._records)

    def attach(
        self,
        test_id: str,
        *,
        row_id: str | None = None,
        inputs: Mapping[str, Any] | None = None,
        output: Any = None,
        expected: Any = None,
        scores: Mapping[str, ScoreInput] | None = None,
        metadata: Mapping[str, Any] | None = None,
        provenance: Mapping[str, Any] | None = None,
    ) -> None:
        key = str(test_id).strip()
        if not key:
            raise ValueError("test_id must be a non-empty string.")
        prev = self._attachments.get(key, {})
        merged_inputs = {**dict(prev.get("inputs") or {}), **dict(inputs or {})}
        merged_scores = {**dict(prev.get("scores") or {}), **_normalize_scores(scores)}
        merged_meta = {**dict(prev.get("metadata") or {}), **dict(metadata or {})}
        merged_prov = {**dict(prev.get("provenance") or {}), **dict(provenance or {})}
        self._attachments[key] = {
            "row_id": row_id if row_id is not None else prev.get("row_id"),
            "inputs": merged_inputs,
            "output": output if output is not None else prev.get("output"),
            "expected": expected if expected is not None else prev.get("expected"),
            "scores": merged_scores,
            "metadata": merged_meta,
            "provenance": merged_prov,
        }

    def record(
        self,
        test_id: str,
        *,
        name: str | None = None,
        status: str = "passed",
        row_id: str | None = None,
        inputs: Mapping[str, Any] | None = None,
        output: Any = None,
        expected: Any = None,
        scores: Mapping[str, ScoreInput] | None = None,
        error: str | None = None,
        duration_ms: float = 0.0,
        suite: str | None = None,
        file: str | None = None,
        line: int | None = None,
        metadata: Mapping[str, Any] | None = None,
        provenance: Mapping[str, Any] | None = None,
    ) -> ExperimentTestRecord:
        key = str(test_id).strip()
        if not key:
            raise ValueError("test_id must be a non-empty string.")
        attached = self._attachments.get(key, {})
        merged_inputs = {**dict(attached.get("inputs") or {}), **dict(inputs or {})}
        merged_scores = {
            **dict(attached.get("scores") or {}),
            **_normalize_scores(scores),
        }
        merged_metadata = {
            **dict(attached.get("metadata") or {}),
            **dict(metadata or {}),
        }

        rec_prov: dict[str, Any] = {
            "framework": self.framework,
            "timestamp": _utc_now_iso(),
            **dict(attached.get("provenance") or {}),
            **dict(provenance or {}),
        }
        if suite is not None:
            rec_prov.setdefault("suite", suite)
        if file is not None:
            rec_prov.setdefault("file", file)
        if line is not None:
            rec_prov.setdefault("line", line)

        rec = ExperimentTestRecord(
            test_id=key,
            name=name or key,
            status=_normalize_status(status),
            row_id=row_id if row_id is not None else attached.get("row_id"),
            inputs=merged_inputs,
            output=output if output is not None else attached.get("output"),
            expected=expected if expected is not None else attached.get("expected"),
            scores=merged_scores,
            error=error,
            duration_ms=max(0.0, float(duration_ms)),
            metadata=merged_metadata,
            provenance=rec_prov,
        )
        for idx, existing in enumerate(self._records):
            if existing.test_id == rec.test_id:
                self._records[idx] = rec
                return rec
        self._records.append(rec)
        return rec

    def build_report(self) -> ExperimentReport:
        total = len(self._records)
        passed = sum(1 for r in self._records if r.status == "passed")
        skipped = sum(1 for r in self._records if r.status == "skipped")
        failed = total - passed - skipped

        per_eval_vals: dict[str, list[float]] = {}
        all_scores: list[float] = []
        for rec in self._records:
            for eval_name, payload in rec.scores.items():
                val = payload["score"]
                per_eval_vals.setdefault(eval_name, [])
                if val is not None:
                    per_eval_vals[eval_name].append(val)
                    all_scores.append(val)

        per_evaluator = {
            eval_name: {
                "mean_score": (sum(vals) / len(vals)) if vals else None,
                "count": len(vals),
            }
            for eval_name, vals in per_eval_vals.items()
        }

        duration_ms = max(0.0, (time.monotonic() - self._started_monotonic) * 1000.0)
        run_provenance: dict[str, Any] = {
            "run_id": self.run_id,
            "framework": self.framework,
            "runtime": "python",
            "runtime_version": platform.python_version(),
            "cwd": os.getcwd(),
            "started_at": self._started_at,
            "finished_at": _utc_now_iso(),
            "duration_ms": duration_ms,
            "metadata": dict(self._metadata),
        }
        if self.framework_version:
            run_provenance["framework_version"] = self.framework_version
        git_sha = self._extra_provenance.get("git_sha") or os.environ.get("GITHUB_SHA")
        git_branch = self._extra_provenance.get("git_branch") or os.environ.get(
            "GITHUB_REF_NAME"
        )
        if git_sha:
            run_provenance["git_sha"] = git_sha
        if git_branch:
            run_provenance["git_branch"] = git_branch
        for k, v in self._extra_provenance.items():
            if k not in run_provenance:
                run_provenance[k] = v

        summary = {
            "total": total,
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "error_rate": (failed / total) if total > 0 else 0.0,
            "mean_score": (sum(all_scores) / len(all_scores)) if all_scores else None,
            "per_evaluator": per_evaluator,
        }
        report = ExperimentReport(
            run_id=self.run_id,
            name=self.name,
            framework=self.framework,
            provenance=run_provenance,
            results=list(self._records),
            summary=summary,
        )
        self.last_report = report
        return report

    def finalize(self) -> ExperimentReport:
        report = self.build_report()
        if self.dry_run or self.no_upload:
            report.upload_result = {
                "preview": True,
                "dry_run": True,
                "uploaded": False,
                "dataset_id": self.dataset_id,
                "name": self.name,
                "item_count": len(report.results),
            }
        elif self.upload:
            if self.client is None or not self.dataset_id:
                raise ValueError(
                    "ExperimentTestReporter upload requires both `client` and `dataset_id`."
                )
            report.upload_result = self.client.experiments.upload_results(
                report.to_upload_items(),
                dataset_id=self.dataset_id,
                name=self.name,
            )
        if self.output_file is not None:
            report.write_json(self.output_file)
        if self._on_report is not None:
            self._on_report(report)
        self.last_report = report
        return report


class PytestExperimentReporter(ExperimentTestReporter):
    """Pytest plugin wrapper over `ExperimentTestReporter`."""

    def __init__(self, **kwargs: Any) -> None:
        framework_ver = kwargs.pop("framework_version", None)
        if framework_ver is None and pytest is not None:
            framework_ver = getattr(pytest, "__version__", None)
        super().__init__(framework="pytest", framework_version=framework_ver, **kwargs)

    def pytest_runtest_makereport(self, item: Any, call: Any) -> None:
        # Record call phase, setup failures/skips, and teardown failures.
        when = getattr(call, "when", None)
        excinfo = getattr(call, "excinfo", None)
        if when not in ("setup", "call", "teardown"):
            return
        if when in ("setup", "teardown") and excinfo is None:
            return

        file_path: str | None = None
        line_no: int | None = None
        loc = getattr(item, "location", None)
        if isinstance(loc, tuple) and len(loc) >= 2:
            file_path = str(loc[0])
            line_no = (int(loc[1]) + 1) if isinstance(loc[1], int) else None

        parent = getattr(item, "parent", None)
        suite = getattr(parent, "name", None) if parent is not None else None
        duration_ms = max(0.0, float(getattr(call, "duration", 0.0) or 0.0) * 1000.0)

        if when == "teardown":
            if excinfo is None or getattr(excinfo, "typename", "") == "Skipped":
                return
            teardown_error = f"teardown: {excinfo.value}"
            existing = next(
                (r for r in self._records if r.test_id == item.nodeid), None
            )
            if existing is not None:
                new_status = (
                    existing.status
                    if existing.status in ("failed", "error")
                    else "failed"
                )
                combined_error = (
                    f"{existing.error}\n{teardown_error}"
                    if existing.error
                    else teardown_error
                )
                self.record(
                    item.nodeid,
                    name=existing.name,
                    status=new_status,
                    row_id=existing.row_id,
                    inputs=existing.inputs,
                    output=existing.output,
                    expected=existing.expected,
                    scores=existing.scores,
                    error=combined_error,
                    duration_ms=existing.duration_ms + duration_ms,
                    suite=suite,
                    file=file_path,
                    line=line_no,
                    metadata=existing.metadata,
                    provenance={**existing.provenance, "teardown_failed": True},
                )
            else:
                self.record(
                    item.nodeid,
                    name=getattr(item, "name", item.nodeid),
                    status="failed",
                    error=teardown_error,
                    duration_ms=duration_ms,
                    suite=suite,
                    file=file_path,
                    line=line_no,
                    provenance={"teardown_failed": True},
                )
            return

        if excinfo is None:
            status = "passed"
            error = None
        elif getattr(excinfo, "typename", "") == "Skipped":
            status = "skipped"
            error = None
        else:
            status = "failed" if when == "call" else "error"
            error = str(excinfo.value)

        self.record(
            item.nodeid,
            name=getattr(item, "name", item.nodeid),
            status=status,
            error=error,
            duration_ms=duration_ms,
            suite=suite,
            file=file_path,
            line=line_no,
        )

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        del session
        self._extra_provenance["exit_status"] = int(exitstatus)
        self.finalize()


_ACTIVE_PLUGIN_ATTR = "_futureagi_experiment_reporter"


def pytest_addoption(parser: Any) -> None:
    group = parser.getgroup("futureagi-experiments", "Future AGI experiment reporting")
    group.addoption(
        "--fi-experiment-report",
        action="store",
        default=None,
        dest="fi_experiment_report",
        help="Write a Future AGI experiment JSON report to the given path.",
    )
    group.addoption(
        "--fi-experiment-name",
        action="store",
        default="pytest-experiment",
        dest="fi_experiment_name",
        help="Experiment name recorded in the Future AGI report.",
    )
    group.addoption(
        "--fi-experiment-dataset-id",
        action="store",
        default=None,
        dest="fi_experiment_dataset_id",
        help="Optional Future AGI dataset ID associated with the experiment report.",
    )
    group.addoption(
        "--fi-experiment-dry-run",
        action="store_true",
        default=False,
        dest="fi_experiment_dry_run",
        help="Mark report as dry-run/no-upload without performing remote POSTs.",
    )


def pytest_configure(config: Any) -> None:
    report_path = config.getoption("fi_experiment_report", default=None)
    if not report_path:
        return
    plugin = PytestExperimentReporter(
        name=config.getoption("fi_experiment_name", default="pytest-experiment"),
        output_file=report_path,
        dataset_id=config.getoption("fi_experiment_dataset_id", default=None),
        dry_run=bool(config.getoption("fi_experiment_dry_run", default=False)),
    )
    setattr(config, _ACTIVE_PLUGIN_ATTR, plugin)
    config.pluginmanager.register(plugin, name="futureagi_experiment_reporter_session")


if pytest is not None:

    @pytest.fixture
    def experiment_record(request: Any) -> Callable[..., None]:
        """Fixture to attach inputs, output, expected, scores, and metadata to the current test."""
        plugin: PytestExperimentReporter | None = getattr(
            request.config, _ACTIVE_PLUGIN_ATTR, None
        )

        def _attach(
            *,
            row_id: str | None = None,
            inputs: Mapping[str, Any] | None = None,
            output: Any = None,
            expected: Any = None,
            scores: Mapping[str, ScoreInput] | None = None,
            metadata: Mapping[str, Any] | None = None,
            provenance: Mapping[str, Any] | None = None,
        ) -> None:
            if plugin is not None:
                plugin.attach(
                    request.node.nodeid,
                    row_id=row_id,
                    inputs=inputs,
                    output=output,
                    expected=expected,
                    scores=scores,
                    metadata=metadata,
                    provenance=provenance,
                )

        return _attach


__all__ = [
    "ExperimentReport",
    "ExperimentTestRecord",
    "ExperimentTestReporter",
    "PytestExperimentReporter",
    "ScoreInput",
]
