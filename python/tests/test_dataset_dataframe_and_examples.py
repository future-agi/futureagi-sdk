"""Tests for pandas DataFrame dataset creation and bounded dataset example retrieval."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pandas as pd
import pytest

from fi.datasets import Dataset
from fi.datasets.types import DatasetConfig, ModelTypes
from fi.platform.resources.datasets import (
    MAX_DATASET_EXAMPLES_LIMIT,
    AsyncDatasets,
    Datasets,
)
from fi.utils.errors import DatasetValidationError


class _CapturedUploadDataset(Dataset):
    def __init__(self, config: DatasetConfig) -> None:
        self.dataset_config = config
        self._base_url = "https://api.futureagi.test"
        self.captured: list[Any] = []

    def request_with_retry(self, config: Any, response_handler: Any, max_retries: int = 3) -> Any:
        del response_handler, max_retries
        self.captured.append(config)
        assert self.dataset_config is not None
        return DatasetConfig(
            id=uuid.UUID("12345678-1234-5678-1234-567812345678"),
            name=self.dataset_config.name,
            model_type=self.dataset_config.model_type,
        )


def test_dataset_create_accepts_dataframe_and_preserves_values_and_identity() -> None:
    df = pd.DataFrame(
        {
            "question": ["What is 2+2?", "Line1\nLine2"],
            "score": [1.0, 0.5],
            "active": [True, False],
            "meta": [{"tag": "math"}, None],
        },
        index=pd.Index(["row-a", "row-b"], name="row_id"),
    )
    cfg = DatasetConfig(name="df-upload-test", model_type=ModelTypes.GENERATIVE_LLM)
    ds = _CapturedUploadDataset(cfg)

    returned = ds.create(df)
    assert returned is ds
    assert ds.dataset_config is not None
    assert str(ds.dataset_config.id) == "12345678-1234-5678-1234-567812345678"
    assert len(ds.captured) == 1

    req = ds.captured[0]
    assert req.url.endswith("/model-hub/develops/create-dataset-from-local-file/")
    assert req.data == {"model_type": ModelTypes.GENERATIVE_LLM.value, "new_dataset_name": "df-upload-test"}
    filename, raw_bytes, content_type = req.files["file"]
    assert filename == "df-upload-test.jsonl"
    assert content_type == "application/x-ndjson"

    rows = [json.loads(line) for line in raw_bytes.decode("utf-8").splitlines() if line.strip()]
    assert rows == [
        {"row_id": "row-a", "question": "What is 2+2?", "score": 1.0, "active": True, "meta": {"tag": "math"}},
        {"row_id": "row-b", "question": "Line1\nLine2", "score": 0.5, "active": False, "meta": None},
    ]


def test_dataset_create_dataframe_validation_errors() -> None:
    cfg = DatasetConfig(name="df-bad", model_type=ModelTypes.GENERATIVE_LLM)
    ds = _CapturedUploadDataset(cfg)

    with pytest.raises(DatasetValidationError, match="at least one column"):
        ds.create(pd.DataFrame())

    with pytest.raises(DatasetValidationError, match="at least one row"):
        ds.create(pd.DataFrame(columns=["input", "output"]))

    dup_df = pd.DataFrame([[1, 2]], columns=["col", "col"])
    with pytest.raises(DatasetValidationError, match="duplicate column"):
        ds.create(dup_df)

    blank_df = pd.DataFrame([[1]], columns=["   "])
    with pytest.raises(DatasetValidationError, match="empty or whitespace-only"):
        ds.create(blank_df)

    with pytest.raises(DatasetValidationError, match="Unsupported source type"):
        ds.create(12345)  # type: ignore[arg-type]


class _StubSyncTransport:
    def __init__(self, handler: Any) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self._handler = handler

    def raw(self, method: str, path: str, *, query: Any = None, **kwargs: Any) -> Any:
        del kwargs
        self.calls.append((method, path, query))
        return self._handler(method, path, query)


class _StubAsyncTransport:
    def __init__(self, handler: Any) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self._handler = handler

    async def raw(self, method: str, path: str, *, query: Any = None, **kwargs: Any) -> Any:
        del kwargs
        self.calls.append((method, path, query))
        return self._handler(method, path, query)


def _sample_table_response() -> dict[str, Any]:
    return {
        "status": True,
        "result": {
            "dataset_config": {"id": "ds-prompt-1"},
            "column_config": [
                {"id": "col-q", "name": "question"},
                {"id": "col-a", "name": "answer"},
                {"id": "col-secret", "name": "internal_notes"},
            ],
            "table": [
                {
                    "row_id": "r-1",
                    "order": 0,
                    "col-q": {"cell_value": "Beta question with very long explanation"},
                    "col-a": {"cell_value": "B"},
                    "col-secret": {"cell_value": "do-not-expose"},
                },
                {
                    "row_id": "r-2",
                    "order": 1,
                    "col-q": {"cell_value": "Alpha question"},
                    "col-a": {"cell_value": "A"},
                    "col-secret": {"cell_value": "hidden"},
                },
                {
                    "row_id": "r-foreign",
                    "order": 2,
                    "dataset_id": "ds-other-workspace",
                    "col-q": {"cell_value": "leaked"},
                },
            ],
            "metadata": {"has_more": False},
        },
    }


def test_datasets_get_examples_selection_ordering_field_limits_and_isolation() -> None:
    transport = _StubSyncTransport(lambda m, p, q: _sample_table_response())
    datasets = Datasets(transport)  # type: ignore[arg-type]

    res = datasets.get_examples(
        "ds-prompt-1",
        limit=2,
        fields=["question", "answer"],
        order_by="question",
        order="asc",
        max_field_chars=14,
    )
    assert transport.calls[0][0] == "GET"
    assert transport.calls[0][1] == "/model-hub/develops/ds-prompt-1/get-dataset-table/"
    assert transport.calls[0][2]["sort"] == "question"
    assert res["dataset_id"] == "ds-prompt-1"
    assert res["columns"] == ["question", "answer"]
    assert res["total_returned"] == 2
    assert res["truncated_fields"] is True
    assert [ex["row_id"] for ex in res["examples"]] == ["r-2", "r-1"]
    assert res["examples"][0]["values"] == {"question": "Alpha question", "answer": "A"}
    assert res["examples"][1]["values"] == {"question": "Beta question ", "answer": "B"}

    selected = datasets.get_examples("ds-prompt-1", row_ids=["r-2"], fields=["answer"])
    assert [ex["row_id"] for ex in selected["examples"]] == ["r-2"]
    assert selected["examples"][0]["values"] == {"answer": "A"}


def test_datasets_get_examples_rejects_out_of_bounds_and_scope_mismatch_sync_and_async() -> None:
    def mismatched_handler(m: str, p: str, q: Any) -> dict[str, Any]:
        del m, p, q
        return {"result": {"dataset_config": {"id": "ds-wrong-workspace"}, "column_config": [], "table": []}}

    datasets = Datasets(_StubSyncTransport(mismatched_handler))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Dataset scope mismatch"):
        datasets.get_examples("ds-expected")

    with pytest.raises(ValueError, match="limit must be an integer"):
        datasets.get_examples("ds-expected", limit=0)

    with pytest.raises(ValueError, match="limit must be an integer"):
        datasets.get_examples("ds-expected", limit=MAX_DATASET_EXAMPLES_LIMIT + 1)

    with pytest.raises(ValueError, match="order must be"):
        datasets.get_examples("ds-expected", order="random")

    with pytest.raises(ValueError, match="max_field_chars"):
        datasets.get_examples("ds-expected", max_field_chars=0)

    async def _run_async() -> None:
        adatasets = AsyncDatasets(_StubAsyncTransport(lambda m, p, q: _sample_table_response()))  # type: ignore[arg-type]
        out = await adatasets.get_examples("ds-prompt-1", limit=1, fields=["question"], order="desc")
        assert out["total_returned"] == 1
        assert out["examples"][0]["row_id"] == "r-2"
        assert "internal_notes" not in out["examples"][0]["values"]

    asyncio.run(_run_async())
