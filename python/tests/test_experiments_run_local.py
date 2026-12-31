from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pandas as pd
import pytest
from pydantic import BaseModel

from fi.experiments._verdict import returned_status
from fi.platform._errors import BadRequestError, ConflictError
from fi.platform.resources.experiments import AsyncExperiments, Experiments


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
            raise AssertionError("GET /versions/ must not be called when dataset_version_id is omitted")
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
    assert (posts[0][3] or {}).get("dataset_id") == "ds-1"
    assert "dataset_version_id" not in (posts[0][3] or {})
    uploaded = posts[1][3]["items"]  # type: ignore[index]
    assert [item["example_id"] for item in uploaded] == ["r-1", "r-2"]
    assert uploaded[1]["status"] == "failed"
    assert result["run_id"] == "run-1"


class _State(Enum):
    CUT = "in_progress"
    DONE = "completed"


class _Word(str, Enum):
    LATE = "Timed out"


# The same table as in the tests of runExperiment. A tag stands for what JSON cannot hold.
_CASES = json.loads((Path(__file__).parent / "fixtures" / "returned_answers.json").read_text(encoding="utf-8"))["cases"]


def _untag(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    if "$error" in value:
        name, message = value["$error"]
        return type(name, (Exception,), {})(*([message] if message else []))
    if "$value" in value:
        return float("nan") if value["$value"] == "NaN" else None
    return {key: _untag(item) for key, item in value.items()}


@pytest.mark.parametrize("case", _CASES, ids=lambda case: json.dumps(case["returned"]))
def test_run_local_reads_what_a_task_returned(case) -> None:
    returned = _untag(case["returned"])
    transport = _Transport()
    Experiments(transport).run_local("ds-1", lambda values: returned, wait=False)  # type: ignore[arg-type]
    item = [entry for entry in transport.calls if entry[1].endswith("/results/")][0][3]["items"][0]  # type: ignore[index]
    assert item["status"] == {"answer": "completed"}.get(case["is"], case["is"])
    assert item.get("error") == case.get("error")
    assert ("output" in item) is not isinstance(returned, Exception)
    status, error, _ = returned_status(returned)
    assert (status, error if status == "failed" else None) == (item["status"], case.get("error"))


@pytest.mark.parametrize("answer, status, error", [
    ({"output": None, "error": "model is down"}, "failed", "model is down"),
    ({"output": "part", "error": "model is down"}, "failed", "model is down"),
    ({"error": "model is down"}, "failed", "model is down"),
    ({"output": None, "error": RuntimeError("model is down")}, "failed", "RuntimeError: model is down"),
    ({"output": None, "error": {"code": 500}, "status": None}, "failed", '{"code":500}'),
    ({"output": None, "status": _State.CUT}, "failed", 'The task returned the status "in_progress".'),
    ({"output": None, "status": _Word.LATE}, "failed", 'The task returned the status "Timed out".'),
    ({"output": "yes", "status": _State.DONE, "error": "a warning"}, "completed", None),
    ({"output": "yes", "error": Decimal(0)}, "completed", None),
    ({"output": "yes", "error": np.float64("nan")}, "completed", None),
    ({"output": None, "status": "error"}, "failed", 'The task returned the status "error".'),
    ({"output": None, "status": "running"}, "failed", 'The task returned the status "running".'),
    ({"output": None, "status": "skipped"}, "skipped", None),
    ({"output": "yes", "status": "archived"}, "completed", None),
    ({"output": "yes", "status": "archived", "error": "model is down"}, "failed", "model is down"),
    ({"output": None, "error": "model is down", "status": "failed"}, "failed", "model is down"),
    ({"output": "yes", "error": "a warning", "status": "completed"}, "completed", None),
    ({"output": "yes", "error": None}, "completed", None),
    ({"output": "yes", "error": ""}, "completed", None),
    ({"output": "yes", "error": False}, "completed", None),
    ({"output": "yes"}, "completed", None),
], ids=str)
def test_run_local_reads_an_error_that_the_task_returns(answer, status, error) -> None:
    transport = _Transport()
    Experiments(transport).run_local("ds-1", lambda values: answer, wait=False)  # type: ignore[arg-type]
    item = [entry for entry in transport.calls if entry[1].endswith("/results/")][0][3]["items"][0]  # type: ignore[index]
    assert (item["status"], item.get("error")) == (status, error)


@pytest.mark.parametrize("answer", [
    {"status": "pending", "order_id": 5},
    {"status": "cancelled"},
    {"status": "failed", "reason": "card declined"},
    {"status": "failed", "reason": "card declined", "error": None},
], ids=str)
def test_run_local_keeps_a_status_of_the_answer_in_the_output(answer) -> None:
    transport = _Transport()
    Experiments(transport).run_local("ds-1", lambda values: answer, wait=False)  # type: ignore[arg-type]
    item = [entry for entry in transport.calls if entry[1].endswith("/results/")][0][3]["items"][0]  # type: ignore[index]
    assert (item["status"], item["output"], "error" in item) == ("completed", answer, False)


def test_run_local_uploads_numpy_and_missing_outputs() -> None:
    outputs = iter([np.int64(4), {"output": [np.float32(0.5), float("nan")], "latency_ms": np.float64(2.0)}])
    transport = _Transport()
    Experiments(transport).run_local("ds-1", lambda values: next(outputs), wait=False)  # type: ignore[arg-type]

    items = json.loads(json.dumps(transport.calls[-1][3], allow_nan=False))["items"]
    assert [item["output"] for item in items] == [4, [0.5, None]]
    assert items[1]["latency_ms"] == 2.0


def test_run_local_strips_local_score_fields_before_upload() -> None:
    transport = _Transport()

    Experiments(transport).run_local(
        "ds-1",
        lambda values: {"output": "ok", "score": 0.0, "scores": {"local": 0.0}, "passed": False},
        wait=False,
    )

    uploaded = transport.calls[-1][3]["items"]
    assert all(not any(key in item for key in ("score", "scores", "passed")) for item in uploaded)


class _Message(BaseModel):
    role: str
    at: datetime


@dataclass
class _Reply:
    id: str
    choices: list


def test_run_local_uploads_the_fields_of_an_answer_object() -> None:
    message = _Message(role="assistant", at=datetime(2026, 1, 2))
    outputs = iter([message, _Reply("cmpl-1", [message]), {"output": pd.NA}, [pd.NaT, pd.NA, None]])
    transport = _Transport()
    exps = Experiments(transport)  # type: ignore[arg-type]
    for _ in range(2):
        exps.run_local("ds-1", lambda values: next(outputs), wait=False)

    sent = [item["output"] for call in transport.calls if call[3] and "items" in call[3] for item in call[3]["items"] if "output" in item]
    fields = {"role": "assistant", "at": "2026-01-02T00:00:00"}
    assert json.loads(json.dumps(sent, allow_nan=False)) == [
        fields, {"id": "cmpl-1", "choices": [fields]}, None, [None, None, None],
    ]


@pytest.mark.parametrize("output", [{1, 2}, object(), b"x", datetime(2026, 1, 2), {(1, 2): 3}, [Enum("E", "A").A]], ids=type)
def test_run_local_refuses_an_output_that_json_cannot_hold(output) -> None:
    """A stored result cannot be changed, so its text is never stored in its place."""
    transport = _Transport()
    with pytest.raises(TypeError, match="is not JSON serializable"):
        Experiments(transport).run_local("ds-1", lambda values: {"output": output}, wait=False)  # type: ignore[arg-type]


def test_upload_results_allows_dataset_without_saved_version() -> None:
    transport = _Transport()
    exps = Experiments(transport)  # type: ignore[arg-type]
    result = exps.upload_results([{"row_id": "r-1", "output": "ok"}], dataset_id="ds-1")
    create = [entry for entry in transport.calls if entry[1] == "/model-hub/experiment-runs/"][0]
    assert (create[3] or {}).get("dataset_id") == "ds-1"
    assert "dataset_version_id" not in (create[3] or {})
    assert result["uploaded_count"] == 1


def test_upload_results_respects_explicit_dataset_version_id() -> None:
    transport = _Transport()
    exps = Experiments(transport)  # type: ignore[arg-type]
    result = exps.upload_results(
        [{"row_id": "r-1", "output": "ok"}],
        dataset_id="ds-1",
        dataset_version_id="ver-explicit",
    )
    create = [entry for entry in transport.calls if entry[1] == "/model-hub/experiment-runs/"][0]
    assert (create[3] or {}).get("dataset_version_id") == "ver-explicit"
    assert "dataset_id" not in (create[3] or {})
    assert result["uploaded_count"] == 1


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: BadRequestError(
            "400 HTTP 400",
            response=httpx.Response(400),
            body={"status": False, "result": {"dataset_version_id": ["This field is required."], "dataset_id": ["Unknown field."]}},
        ),
        lambda: ConflictError(
            "409 run plan contains an example outside the dataset version",
            response=httpx.Response(409),
            body={"status": False, "message": "run plan contains an example outside the dataset version"},
        ),
    ],
    ids=["400-missing-dataset-version-id", "409-outside-dataset-version"],
)
def test_upload_results_falls_back_to_live_snapshot_on_older_backend(error_factory) -> None:
    row_uuid_1 = "11111111-1111-4111-8111-111111111111"
    row_uuid_2 = "22222222-2222-4222-8222-222222222222"
    calls: list[tuple[str, str, Any, Any]] = []
    create_attempts = 0

    class _FallbackTransport:
        def raw(self, method: str, path: str, *, query=None, body=None, unwrap=None, options=None):
            nonlocal create_attempts
            calls.append((method, path, query, body))
            if method == "POST" and path == "/model-hub/experiment-runs/":
                create_attempts += 1
                if create_attempts == 1:
                    assert body["dataset_id"] == "ds-1"
                    assert "dataset_version_id" not in body
                    raise error_factory()
                assert body["dataset_version_id"] == "ver-captured-1"
                assert "dataset_id" not in body
                return {"result": {"run_id": "run-retried-1"}}
            if method == "GET" and path == "/model-hub/develops/ds-1/get-dataset-table/":
                page = int((query or {}).get("current_page_index", 0))
                if page == 0:
                    return {
                        "result": {
                            "column_config": [{"id": "c-q", "name": "question"}],
                            "table": [{"row_id": row_uuid_1, "c-q": {"cell_value": "q1"}}],
                            "metadata": {"has_more": True},
                        }
                    }
                return {
                    "result": {
                        "column_config": [{"id": "c-q", "name": "question"}],
                        "table": [{"row_id": row_uuid_2, "c-q": {"cell_value": "q2"}}],
                        "metadata": {"has_more": False},
                    }
                }
            if method == "POST" and path == "/model-hub/datasets/ds-1/versions/":
                assert [item["legacy_row_id"] for item in body["items"]] == [row_uuid_1, row_uuid_2]
                assert body["items"][0]["input"] == {"values": {"question": "q1"}}
                return {"result": {"id": "ver-captured-1"}}
            if method == "POST" and path == "/model-hub/experiment-runs/run-retried-1/results/":
                return {"result": {"accepted": len(body["items"])}}
            raise AssertionError(f"Unexpected call: {method} {path}")

    exps = Experiments(_FallbackTransport())  # type: ignore[arg-type]
    out = exps.upload_results(
        [{"row_id": row_uuid_1, "output": "a1"}, {"row_id": row_uuid_2, "output": "a2"}],
        dataset_id="ds-1",
        name="fallback-run",
    )
    assert out["run_id"] == "run-retried-1"
    assert out["uploaded_count"] == 2
    assert create_attempts == 2
    assert [f"{m} {p}" for m, p, _, _ in calls] == [
        "POST /model-hub/experiment-runs/",
        "GET /model-hub/develops/ds-1/get-dataset-table/",
        "GET /model-hub/develops/ds-1/get-dataset-table/",
        "POST /model-hub/datasets/ds-1/versions/",
        "POST /model-hub/experiment-runs/",
        "POST /model-hub/experiment-runs/run-retried-1/results/",
    ]


def test_upload_results_does_not_fallback_on_unrelated_400_or_explicit_version() -> None:
    class _Unrelated400Transport:
        def raw(self, method: str, path: str, *, query=None, body=None, unwrap=None, options=None):
            if path == "/model-hub/experiment-runs/":
                raise BadRequestError(
                    "400 invalid expected_items",
                    response=httpx.Response(400),
                    body={"status": False, "result": {"expected_items": ["Invalid item"]}},
                )
            raise AssertionError(f"Fallback must not run for unrelated 400: {method} {path}")

    exps = Experiments(_Unrelated400Transport())  # type: ignore[arg-type]
    with pytest.raises(BadRequestError):
        exps.upload_results([{"row_id": "r-1", "output": "a"}], dataset_id="ds-1")

    class _ExplicitVersion409Transport:
        def raw(self, method: str, path: str, *, query=None, body=None, unwrap=None, options=None):
            if path == "/model-hub/experiment-runs/":
                raise ConflictError(
                    "409 run plan contains an example outside the dataset version",
                    response=httpx.Response(409),
                    body={"message": "run plan contains an example outside the dataset version"},
                )
            raise AssertionError(f"Fallback must not override explicit dataset_version_id: {method} {path}")

    exps_explicit = Experiments(_ExplicitVersion409Transport())  # type: ignore[arg-type]
    with pytest.raises(ConflictError):
        exps_explicit.upload_results(
            [{"row_id": "r-1", "output": "a"}],
            dataset_id="ds-1",
            dataset_version_id="ver-pinned",
        )


def test_async_upload_results_auto_snapshot_and_fallback() -> None:
    async def _run() -> None:
        create_attempts = 0

        class _AsyncTransport:
            async def raw(self, method: str, path: str, *, query=None, body=None, unwrap=None, options=None):
                nonlocal create_attempts
                if method == "POST" and path == "/model-hub/experiment-runs/":
                    create_attempts += 1
                    if create_attempts == 1:
                        assert body["dataset_id"] == "ds-async"
                        assert "dataset_version_id" not in body
                        raise ConflictError(
                            "409 example outside the dataset version",
                            response=httpx.Response(409),
                            body={"message": "run plan contains an example outside the dataset version"},
                        )
                    assert body["dataset_version_id"] == "ver-async-1"
                    assert "dataset_id" not in body
                    return {"result": {"run_id": "run-async-1"}}
                if method == "GET" and path == "/model-hub/develops/ds-async/get-dataset-table/":
                    return {
                        "result": {
                            "column_config": [{"id": "c1", "name": "q"}],
                            "table": [{"row_id": "ext-row-1", "c1": {"cell_value": "hi"}}],
                            "metadata": {"has_more": False},
                        }
                    }
                if method == "POST" and path == "/model-hub/datasets/ds-async/versions/":
                    assert body["items"] == [{"input": {"values": {"q": "hi"}}, "external_id": "ext-row-1"}]
                    return {"result": {"version": {"id": "ver-async-1"}}}
                if method == "POST" and path == "/model-hub/experiment-runs/run-async-1/results/":
                    return {"result": {"accepted": 1}}
                raise AssertionError(f"Unexpected call: {method} {path}")

        exps = AsyncExperiments(_AsyncTransport())  # type: ignore[arg-type]
        out = await exps.upload_results(
            [{"row_id": "ext-row-1", "output": "ok"}],
            dataset_id="ds-async",
        )
        assert out["run_id"] == "run-async-1"
        assert create_attempts == 2

    asyncio.run(_run())
