from __future__ import annotations

from typing import Any

from fi.platform.resources.experiments import Experiments


class _Transport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]] = []

    def raw(self, method: str, path: str, *, query=None, body=None, unwrap=None, options=None):
        self.calls.append((method, path, query, body))
        if path.endswith("/get-dataset-table/"):
            page = int((query or {}).get("current_page_index", 0))
            if page == 0:
                return {"result": {"dataset_id": "ds-1", "column_config": [{"id": "c", "name": "question"}], "table": [{"row_id": "r-1", "cells": [{"column_id": "c", "value": "one"}]}], "metadata": {"has_more": True}}}
            return {"result": {"dataset_id": "ds-1", "column_config": [{"id": "c", "name": "question"}], "table": [{"row_id": "r-2", "cells": [{"column_id": "c", "value": "two"}]}], "metadata": {"has_more": False}}}
        if path.endswith("/versions/"):
            return {"result": {"results": []}}
        if path == "/model-hub/experiment-runs/":
            return {"result": {"run_id": "run-1"}}
        return {"result": {}}


def test_run_local_fetches_pages_and_preserves_row_ids() -> None:
    transport = _Transport()
    exps = Experiments(transport)  # type: ignore[arg-type]
    seen: list[dict[str, Any]] = []

    def task(values: dict[str, Any]) -> Any:
        seen.append(values)
        if values["question"] == "two":
            raise RuntimeError("bad row")
        return {"output": values["question"].upper()}

    result = exps.run_local("ds-1", task, name="local", wait=False)
    assert [row["question"] for row in seen] == ["one", "two"]
    posts = [entry for entry in transport.calls if entry[0] == "POST"]
    assert posts[0][1] == "/model-hub/experiment-runs/"
    assert "dataset_version_id" not in (posts[0][3] or {})
    uploaded = posts[1][3]["items"]  # type: ignore[index]
    assert [item["example_id"] for item in uploaded] == ["r-1", "r-2"]
    assert uploaded[1]["status"] == "failed"
    assert result["run_id"] == "run-1"


def test_upload_results_allows_dataset_without_saved_version() -> None:
    transport = _Transport()
    exps = Experiments(transport)  # type: ignore[arg-type]
    result = exps.upload_results([{"row_id": "r-1", "output": "ok"}], dataset_id="ds-1")
    create = [entry for entry in transport.calls if entry[1] == "/model-hub/experiment-runs/"][0]
    assert "dataset_version_id" not in (create[3] or {})
    assert result["uploaded_count"] == 1
