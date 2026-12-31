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

    def request_with_retry(
        self, config: Any, response_handler: Any, max_retries: int = 3
    ) -> Any:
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
    assert req.data == {
        "model_type": ModelTypes.GENERATIVE_LLM.value,
        "new_dataset_name": "df-upload-test",
    }
    filename, raw_bytes, content_type = req.files["file"]
    assert filename == "df-upload-test.jsonl"
    assert content_type == "application/x-ndjson"

    rows = [
        json.loads(line)
        for line in raw_bytes.decode("utf-8").splitlines()
        if line.strip()
    ]
    assert rows == [
        {
            "row_id": "row-a",
            "question": "What is 2+2?",
            "score": 1.0,
            "active": True,
            "meta": {"tag": "math"},
        },
        {
            "row_id": "row-b",
            "question": "Line1\nLine2",
            "score": 0.5,
            "active": False,
            "meta": None,
        },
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

    async def raw(
        self, method: str, path: str, *, query: Any = None, **kwargs: Any
    ) -> Any:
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
    # The column's id is looked up first. The rows then keep the order of the server.
    assert transport.calls[0][2] == {"column_config_only": "true"}
    assert json.loads(transport.calls[1][2]["sort"]) == [{"column_id": "col-q", "type": "ascending"}]
    assert res["dataset_id"] == "ds-prompt-1"
    assert res["columns"] == ["question", "answer"]
    assert res["total_returned"] == 2
    assert res["truncated_fields"] is True
    assert [ex["row_id"] for ex in res["examples"]] == ["r-1", "r-2"]
    assert res["examples"][0]["values"] == {"question": "Beta question ", "answer": "B"}
    assert res["examples"][1]["values"] == {"question": "Alpha question", "answer": "A"}

    newest_first = datasets.get_examples("ds-prompt-1", order_by="order", order="desc")
    assert [ex["row_id"] for ex in newest_first["examples"]] == ["r-2", "r-1"]
    assert "sort" not in transport.calls[-1][2]
    with pytest.raises(ValueError, match="'missing' is not in the dataset"):
        datasets.get_examples("ds-prompt-1", order_by="missing")

    selected = datasets.get_examples("ds-prompt-1", row_ids=["r-2"], fields=["answer"])
    assert [ex["row_id"] for ex in selected["examples"]] == ["r-2"]
    assert selected["examples"][0]["values"] == {"answer": "A"}


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("origin", ["evaluation", "experiment_evaluation", "optimisation_evaluation"])
@pytest.mark.parametrize("data_type,value,status,expected", [
    ("boolean", "Passed", "pass", "Passed"),
    ("boolean", "Failed", None, "Failed"),
    ("boolean", "Passed", "error", None),  # stopped: the value of an earlier run
    ("boolean", "Passed", "running", None),
    ("boolean", "Evaluation stopped by user", "error", None),
    ("boolean", "N/A", "pass", None),
    ("float", "0.9", "running", None),
    ("float", "error", None, None),
    ("text", "N/A", "pass", "N/A"),  # a choice
    ("text", "good", "error", None),
])
def test_datasets_get_examples_gives_no_value_for_an_evaluation_without_a_result(
    data_type, value, status, expected, origin, is_async
) -> None:
    columns = [("score", origin), ("score-reason", "evaluation_reason"), ("own", "OTHERS")]
    cell = {"cell_value": value, "status": status}
    answer = {"result": {
        "column_config": [{"id": name, "name": name, "origin_type": source, "data_type": data_type} for name, source in columns],
        "table": [{"row_id": "r-1", "order": 0, **{name: cell for name, _ in columns}}],
        "metadata": {"has_more": False},
    }}
    transport = (_StubAsyncTransport if is_async else _StubSyncTransport)(lambda method, path, query: answer)
    if is_async:
        found = asyncio.run(AsyncDatasets(transport).get_examples("ds-1"))  # type: ignore[arg-type]
    else:
        found = Datasets(transport).get_examples("ds-1")  # type: ignore[arg-type]
    # The reason says what happened, and a column of the user stays as it is.
    assert found["examples"][0]["values"] == {"score": expected, "score-reason": value, "own": value}


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("order_by", ["order", "row_id"])
def test_datasets_get_examples_orders_the_whole_dataset(order_by, is_async) -> None:
    rows = [{"row_id": f"r-{i:04d}", "order": i, "col-q": {"cell_value": str(i)}} for i in range(500)]

    def answer(method, path, query):
        size = query.get("page_size", 1)  # the lookup of the columns has no page
        start = query.get("current_page_index", 0) * size
        return {"result": {
            "column_config": [{"id": "col-q", "name": "question"}],
            "table": rows[start : start + size],
            "metadata": {"has_more": start + size < len(rows), "total_pages": -(-len(rows) // size)},
        }}

    def examples(offset):
        call = {"order_by": order_by, "order": "desc", "limit": 20, "offset": offset}
        if is_async:
            return asyncio.run(AsyncDatasets(_StubAsyncTransport(answer)).get_examples("ds-1", **call))  # type: ignore[arg-type]
        return Datasets(_StubSyncTransport(answer)).get_examples("ds-1", **call)  # type: ignore[arg-type]

    assert [row["order"] for row in examples(0)["examples"]] == list(range(499, 479, -1))
    last = examples(480)
    assert [row["order"] for row in last["examples"]] == list(range(19, -1, -1))
    assert (examples(0)["has_more"], last["has_more"]) == (True, False)


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("name", ["id", "order", "row_id"])
def test_datasets_get_examples_orders_by_a_column_with_the_name_of_a_row_key(name, is_async) -> None:
    column = "0f0e0d0c-0b0a-4908-8706-050403020100"
    rows = [{"row_id": f"r-{9 - i}", "order": 9 - i, column: {"cell_value": str(i)}} for i in range(3)]
    transport = (_StubAsyncTransport if is_async else _StubSyncTransport)(lambda m, p, q: {
        "result": {"column_config": [{"id": column, "name": name}], "table": rows, "metadata": {"has_more": False}}})

    def examples(order_by):
        if is_async:
            return asyncio.run(AsyncDatasets(transport).get_examples("ds-1", order_by=order_by))  # type: ignore[arg-type]
        return Datasets(transport).get_examples("ds-1", order_by=order_by)  # type: ignore[arg-type]

    for order_by in (name, column, column.upper()):
        assert [row["values"][name] for row in examples(order_by)["examples"]] == ["0", "1", "2"]
        assert json.loads(transport.calls[-1][2]["sort"]) == [{"column_id": column, "type": "ascending"}]
    with pytest.raises(ValueError, match="'1f0e0d0c-0b0a-4908-8706-050403020100' is not in the dataset"):
        examples("1f0e0d0c-0b0a-4908-8706-050403020100")


def test_datasets_get_examples_json_encodes_search_query() -> None:
    transport = _StubSyncTransport(lambda m, p, q: _sample_table_response())
    datasets = Datasets(transport)  # type: ignore[arg-type]

    datasets.get_examples("ds-prompt-1", search="beta6")
    assert json.loads(transport.calls[0][2]["search"]) == {"key": "beta6", "type": ["text"]}

    datasets.get_examples("ds-prompt-1", search={"key": "France", "type": ["text", "json"]})
    assert json.loads(transport.calls[1][2]["search"]) == {"key": "France", "type": ["text", "json"]}

    async def _run_async() -> None:
        atransport = _StubAsyncTransport(lambda m, p, q: _sample_table_response())
        adatasets = AsyncDatasets(atransport)  # type: ignore[arg-type]
        await adatasets.get_examples("ds-prompt-1", search="beta6")
        assert json.loads(atransport.calls[0][2]["search"]) == {"key": "beta6", "type": ["text"]}
        await adatasets.get_examples("ds-prompt-1", order_by="question", order="desc")
        assert json.loads(atransport.calls[-1][2]["sort"]) == [{"column_id": "col-q", "type": "descending"}]

    asyncio.run(_run_async())


def test_rows_of_a_waited_column_give_the_value_and_the_cell() -> None:
    cell = {"cell_value": "Paris", "status": "pass"}
    transport = _StubSyncTransport(
        lambda m, p, q: {"result": {"column_id": "c-1"}} if m == "POST" else {
            "result": {
                "column_config": [{"id": "c-1", "name": "answer", "status": "Completed"}],
                "table": [{"row_id": "r-1", "order": 0, "c-1": cell}, {"row_id": "r-2", "order": 1}],
                "metadata": {"has_more": False},
            }
        }
    )
    datasets = Datasets(transport)  # type: ignore[arg-type]

    waited = datasets.run_prompt("ds-1", name="answer", model="m", messages=[{"role": "user", "content": "x"}], wait=True)

    assert [(row["row_id"], row["output"], row.get("cell")) for row in waited["rows"]] == [
        ("r-1", "Paris", cell),
        ("r-2", None, None),
    ]


def test_datasets_get_examples_rejects_out_of_bounds_and_scope_mismatch_sync_and_async() -> (
    None
):
    def mismatched_handler(m: str, p: str, q: Any) -> dict[str, Any]:
        del m, p, q
        return {
            "result": {
                "dataset_config": {"id": "ds-wrong-workspace"},
                "column_config": [],
                "table": [],
            }
        }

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
        adatasets = AsyncDatasets(
            _StubAsyncTransport(lambda m, p, q: _sample_table_response())
        )  # type: ignore[arg-type]
        out = await adatasets.get_examples(
            "ds-prompt-1", limit=1, fields=["question"], order="desc"
        )
        assert out["total_returned"] == 1
        assert out["examples"][0]["row_id"] == "r-2"
        assert "internal_notes" not in out["examples"][0]["values"]

    asyncio.run(_run_async())


def _paginated_table_handler(
    dataset_id: str,
    total_rows: int,
    server_page_cap: int,
    *,
    bad_scope_page: int | None = None,
) -> Any:
    all_rows = [
        {
            "row_id": f"r-{i}",
            "order": i,
            "col-q": {"cell_value": f"Question {i:04d}"},
            "col-a": {"cell_value": f"Answer {i:04d}"},
        }
        for i in range(total_rows)
    ]

    def _handle(method: str, path: str, query: Any) -> dict[str, Any]:
        del method, path
        page_index = int((query or {}).get("current_page_index", 0))
        req_page_size = int((query or {}).get("page_size", server_page_cap))
        effective_size = min(req_page_size, server_page_cap)
        start = page_index * effective_size
        end = start + effective_size
        page_rows = all_rows[start:end]
        has_more = end < total_rows
        resp_ds_id = (
            "ds-foreign-page"
            if bad_scope_page is not None and page_index == bad_scope_page
            else dataset_id
        )
        return {
            "status": True,
            "result": {
                "dataset_config": {"id": resp_ds_id},
                "column_config": [
                    {"id": "col-q", "name": "question"},
                    {"id": "col-a", "name": "answer"},
                ],
                "table": page_rows,
                "metadata": {"has_more": has_more},
            },
        }

    return _handle


def test_datasets_get_examples_offset_pagination_edge_cases_and_multipage_sync() -> (
    None
):
    # 1. total=2, limit=20, offset=20 -> [] (must NOT repeat first page)
    ds_two = Datasets(
        _StubSyncTransport(
            _paginated_table_handler("ds-2", total_rows=2, server_page_cap=200)
        )
    )  # type: ignore[arg-type]
    empty_page = ds_two.get_examples("ds-2", limit=20, offset=20)
    assert empty_page["examples"] == []
    assert empty_page["total_returned"] == 0
    assert empty_page["offset"] == 20
    assert empty_page["has_more"] is False

    # 2. total=5: offset=0, offset=2, offset=4, offset=5
    ds_five = Datasets(
        _StubSyncTransport(
            _paginated_table_handler("ds-5", total_rows=5, server_page_cap=200)
        )
    )  # type: ignore[arg-type]
    page0 = ds_five.get_examples("ds-5", limit=2, offset=0)
    assert [r["row_id"] for r in page0["examples"]] == ["r-0", "r-1"]
    assert page0["total_returned"] == 2
    assert page0["has_more"] is True

    page1 = ds_five.get_examples("ds-5", limit=2, offset=2)
    assert [r["row_id"] for r in page1["examples"]] == ["r-2", "r-3"]
    assert page1["total_returned"] == 2
    assert page1["has_more"] is True

    page2 = ds_five.get_examples("ds-5", limit=2, offset=4)
    assert [r["row_id"] for r in page2["examples"]] == ["r-4"]
    assert page2["total_returned"] == 1
    assert page2["has_more"] is False

    page3 = ds_five.get_examples("ds-5", limit=2, offset=5)
    assert page3["examples"] == []
    assert page3["total_returned"] == 0
    assert page3["has_more"] is False

    # 3. Multi-page server pagination when offset spans multiple server pages (server cap=2, total=7)
    transport_mp = _StubSyncTransport(
        _paginated_table_handler("ds-mp", total_rows=7, server_page_cap=2)
    )
    ds_mp = Datasets(transport_mp)  # type: ignore[arg-type]
    mid = ds_mp.get_examples("ds-mp", limit=2, offset=3)
    assert [r["row_id"] for r in mid["examples"]] == ["r-3", "r-4"]
    assert mid["total_returned"] == 2
    assert mid["has_more"] is True
    # Needed rows 0..4 => fetched pages 0, 1, 2 (stopped before page 3)
    assert [c[2]["current_page_index"] for c in transport_mp.calls] == [0, 1, 2]

    # 4. Offset beyond MAX_DATASET_EXAMPLES_LIMIT (server cap=200, total=250, offset=210, limit=20)
    transport_big = _StubSyncTransport(
        _paginated_table_handler("ds-big", total_rows=250, server_page_cap=200)
    )
    ds_big = Datasets(transport_big)  # type: ignore[arg-type]
    deep = ds_big.get_examples("ds-big", limit=20, offset=210)
    assert [r["row_id"] for r in deep["examples"]] == [
        f"r-{i}" for i in range(210, 230)
    ]
    assert deep["total_returned"] == 20
    assert deep["has_more"] is True
    assert [c[2]["current_page_index"] for c in transport_big.calls] == [0, 1]

    # 5. Offset past end across multiple server pages -> []
    transport_past = _StubSyncTransport(
        _paginated_table_handler("ds-past", total_rows=5, server_page_cap=2)
    )
    ds_past = Datasets(transport_past)  # type: ignore[arg-type]
    past = ds_past.get_examples("ds-past", limit=2, offset=10)
    assert past["examples"] == []
    assert past["total_returned"] == 0
    assert past["has_more"] is False
    assert [c[2]["current_page_index"] for c in transport_past.calls] == [0, 1, 2]

    # 6. Scope mismatch on a subsequent server page fails closed
    ds_bad = Datasets(
        _StubSyncTransport(
            _paginated_table_handler(
                "ds-scope", total_rows=6, server_page_cap=2, bad_scope_page=1
            )
        )
    )  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Dataset scope mismatch"):
        ds_bad.get_examples("ds-scope", limit=2, offset=2)


def test_datasets_get_examples_offset_pagination_async() -> None:
    async def _run() -> None:
        # total=2, limit=20, offset=20 -> []
        ads_two = AsyncDatasets(
            _StubAsyncTransport(
                _paginated_table_handler("ds-a2", total_rows=2, server_page_cap=200)
            )
        )  # type: ignore[arg-type]
        empty = await ads_two.get_examples("ds-a2", limit=20, offset=20)
        assert empty["examples"] == []
        assert empty["total_returned"] == 0
        assert empty["has_more"] is False

        # Multi-page offset across server cap=200
        transport = _StubAsyncTransport(
            _paginated_table_handler("ds-abig", total_rows=230, server_page_cap=200)
        )
        ads_big = AsyncDatasets(transport)  # type: ignore[arg-type]
        out = await ads_big.get_examples("ds-abig", limit=15, offset=210)
        assert [r["row_id"] for r in out["examples"]] == [
            f"r-{i}" for i in range(210, 225)
        ]
        assert out["total_returned"] == 15
        assert out["has_more"] is True
        assert [c[2]["current_page_index"] for c in transport.calls] == [0, 1]

    asyncio.run(_run())
