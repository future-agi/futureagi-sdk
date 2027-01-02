"""Unit tests for .github/scripts/staging_dataset_gate.py (stdlib only)."""
from __future__ import annotations

import pathlib
import sys
import types
import unittest
import warnings

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import staging_dataset_gate  # noqa: E402


class _FakeBetaWarning(UserWarning):
    pass


class _CreatedDataset:
    def __init__(self, dataset_id: str) -> None:
        self.dataset_id = dataset_id


class _DatasetTable:
    def __init__(self, rows: list[dict]) -> None:
        self.table = rows


class _RecordingDatasets:
    def __init__(
        self,
        *,
        eval_result=None,
        get_result=None,
        fail_run: Exception | None = None,
        fail_delete: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self._eval_result = eval_result if eval_result is not None else {
            "status": "completed",
            "rows": [{"row_id": "r1", "output": "pong", "score": 1.0}],
        }
        self._get_result = get_result if get_result is not None else _DatasetTable(
            [{"id": "r1", "cells": []}]
        )
        self._fail_run = fail_run
        self._fail_delete = fail_delete
        self.columns = types.SimpleNamespace(add=self._columns_add)
        self.rows = types.SimpleNamespace(add=self._rows_add)

    def create(self, *args, **kwargs):
        self.calls.append(("datasets.create", args, kwargs))
        if args or set(kwargs) - {"new_dataset_name", "model_type", "is_sdk", "row"} or "new_dataset_name" not in kwargs:
            raise TypeError(f"invalid Datasets.create kwargs: args={args}, kwargs={kwargs}")
        return _CreatedDataset("ds-gate-123")

    def _columns_add(self, dataset_id, *, new_columns_data):
        self.calls.append(("datasets.columns.add", (dataset_id,), {"new_columns_data": new_columns_data}))
        return {"message": "ok", "data": [{"id": "c1", "name": "input"}, {"id": "c2", "name": "output"}]}

    def _rows_add(self, dataset_id, *, rows):
        warnings.warn("datasets.rows.add is in beta", _FakeBetaWarning, stacklevel=2)
        self.calls.append(("datasets.rows.add", (dataset_id,), {"rows": rows}))
        return "added"

    def run_evaluation(self, dataset_id, *, name, template_id, config=None, run=True, wait=False, timeout=600.0):
        self.calls.append(
            (
                "datasets.run_evaluation",
                (dataset_id,),
                {"name": name, "template_id": template_id, "config": config, "run": run, "wait": wait, "timeout": timeout},
            )
        )
        if self._fail_run is not None:
            raise self._fail_run
        return self._eval_result

    def get(self, dataset_id):
        self.calls.append(("datasets.get", (dataset_id,), {}))
        return self._get_result

    def delete(self, *args, **kwargs):
        self.calls.append(("datasets.delete", args, kwargs))
        if args or "dataset_ids" not in kwargs or not isinstance(kwargs["dataset_ids"], list):
            raise TypeError(f"invalid Datasets.delete kwargs: args={args}, kwargs={kwargs}")
        if self._fail_delete is not None:
            raise self._fail_delete
        return "deleted"


class _FakeClient:
    def __init__(self, datasets: _RecordingDatasets) -> None:
        self.datasets = datasets
        self.closed = False

    def close(self) -> None:
        self.closed = True


class StagingDatasetGateTests(unittest.TestCase):
    def test_requires_env_vars(self) -> None:
        rc = staging_dataset_gate.main({"FI_BASE_URL": "https://staging.example.com"})
        self.assertEqual(rc, 1)

    def test_happy_path_runs_lifecycle_under_w_error_without_beta_warning_failure(self) -> None:
        ds = _RecordingDatasets()
        client = _FakeClient(ds)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            dataset_id = staging_dataset_gate.run_staging_dataset_gate(
                client,
                eval_template_id="tpl-1",
                beta_warning=_FakeBetaWarning,
                dataset_name="sdk-staging-gate-fixed",
                timeout=300.0,
            )
        self.assertEqual(dataset_id, "ds-gate-123")
        self.assertTrue(client.closed)
        self.assertEqual(
            [c[0] for c in ds.calls],
            [
                "datasets.create",
                "datasets.columns.add",
                "datasets.rows.add",
                "datasets.run_evaluation",
                "datasets.get",
                "datasets.delete",
            ],
        )
        create_kwargs = ds.calls[0][2]
        self.assertEqual(create_kwargs["new_dataset_name"], "sdk-staging-gate-fixed")
        delete_kwargs = ds.calls[5][2]
        self.assertEqual(delete_kwargs["dataset_ids"], ["ds-gate-123"])

    def test_evaluation_inputs_are_mapped_to_the_ids_of_the_added_columns(self) -> None:
        ds = _RecordingDatasets()
        staging_dataset_gate.run_staging_dataset_gate(
            _FakeClient(ds),
            eval_template_id="tpl-1",
            beta_warning=_FakeBetaWarning,
        )
        run_kwargs = next(kwargs for name, _, kwargs in ds.calls if name == "datasets.run_evaluation")
        self.assertEqual(run_kwargs["config"], {"mapping": {"input": "c1", "output": "c2"}})

    def test_fails_when_eval_status_failed_and_still_cleans_up(self) -> None:
        ds = _RecordingDatasets(eval_result={"status": "failed", "rows": [{"row_id": "r1"}]})
        client = _FakeClient(ds)
        with self.assertRaises(RuntimeError):
            staging_dataset_gate.run_staging_dataset_gate(
                client,
                eval_template_id="tpl-1",
                beta_warning=_FakeBetaWarning,
            )
        self.assertTrue(client.closed)
        self.assertEqual(ds.calls[-1][0], "datasets.delete")

    def test_cleanup_error_propagates_when_gate_body_succeeded(self) -> None:
        ds = _RecordingDatasets(fail_delete=RuntimeError("delete exploded"))
        client = _FakeClient(ds)
        with self.assertRaisesRegex(RuntimeError, "delete exploded"):
            staging_dataset_gate.run_staging_dataset_gate(
                client,
                eval_template_id="tpl-1",
                beta_warning=_FakeBetaWarning,
            )
        self.assertTrue(client.closed)

    def test_gate_error_wins_if_both_gate_and_cleanup_fail(self) -> None:
        ds = _RecordingDatasets(
            fail_run=RuntimeError("eval failed"),
            fail_delete=RuntimeError("delete exploded"),
        )
        client = _FakeClient(ds)
        with self.assertRaisesRegex(RuntimeError, "eval failed"):
            staging_dataset_gate.run_staging_dataset_gate(
                client,
                eval_template_id="tpl-1",
                beta_warning=_FakeBetaWarning,
            )
        self.assertTrue(client.closed)


if __name__ == "__main__":
    unittest.main()
