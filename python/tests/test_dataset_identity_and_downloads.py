"""Offline regressions for dataset row metadata, Hugging Face imports, pagination, and CSV appends."""

from __future__ import annotations

import json
import socket
from unittest.mock import Mock
from uuid import UUID

import pandas as pd
import pytest
from fi.api.types import HttpMethod
from fi.datasets.dataset import Dataset, DatasetResponseHandler, LRUCache
from fi.datasets.types import (
    Cell,
    Column,
    DatasetConfig,
    DatasetTable,
    HuggingfaceDatasetConfig,
    Row,
)
from fi.utils.errors import DatasetNotFoundError
from requests import Response

DATASET_ID = UUID(int=1)
COLUMN_ID = UUID(int=2)
BOOLEAN_COLUMN_ID = UUID(int=3)
BASE_URL = "https://datasets.invalid"


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setenv("FI_API_KEY", "synthetic-api")
    monkeypatch.setenv("FI_SECRET_KEY", "synthetic-secret")
    monkeypatch.setenv("FI_BASE_URL", BASE_URL)
    monkeypatch.setenv("FI_LOGIN_FILE", str(tmp_path / "no-login.json"))
    monkeypatch.delenv("FI_EXTRA_HEADERS", raising=False)
    monkeypatch.setattr(Dataset, "_dataset_instance_cache", LRUCache())

    def refuse(*args, **kwargs):
        raise AssertionError("Network access is not allowed in dataset unit tests")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(Dataset, "request", refuse)


def dataset_config(name="shared", dataset_id=DATASET_ID):
    return DatasetConfig(id=dataset_id, name=name, model_type="GenerativeLLM")


def table(values, metadata, reverse_columns=False):
    columns = [
        Column(id=COLUMN_ID, name="number", data_type="integer"),
        Column(id=BOOLEAN_COLUMN_ID, name="enabled", data_type="boolean"),
    ]
    if reverse_columns:
        columns.reverse()
    rows = [
        Row(
            id=UUID(int=100 + value),
            cells=[
                Cell(column_id=COLUMN_ID, value=value),
                Cell(column_id=BOOLEAN_COLUMN_ID, value="true" if value % 2 else "false"),
            ],
        )
        for value in values
    ]
    return DatasetTable(id=DATASET_ID, columns=columns, rows=rows, metadata=metadata)


def download_client(pages):
    client = Dataset(dataset_config=dataset_config(), session=Mock())
    seen = []

    def request(config, response_handler):
        assert response_handler is DatasetResponseHandler
        assert config.method == HttpMethod.GET
        page = config.params["current_page_index"]
        seen.append(page)
        assert page < len(pages), "Download requested a page after pagination had ended"
        return pages[page]

    client.request = Mock(side_effect=request)
    return client, seen


@pytest.mark.parametrize(
    "metadata",
    [
        {"total_pages": 5, "has_more": False},
        {"totalPages": 5, "hasMore": False},
        {"total_pages": 0},
    ],
)
def test_download_honors_terminal_pagination_metadata(tmp_path, metadata):
    client, seen = download_client([table([1], metadata)])
    frame = client.download(str(tmp_path / "last.csv"), load_to_pandas=True)
    assert frame["number"].tolist() == [1]
    assert seen == [0]


def test_table_csv_append_keeps_header_order(tmp_path):
    path = tmp_path / "append.csv"
    path.touch()
    table([1], {}).to_csv(str(path))
    table([2], {}, reverse_columns=True).to_csv(str(path))
    frame = pd.read_csv(path)
    assert list(frame.columns) == ["number", "enabled"]
    assert frame.to_dict("list") == {"number": [1, 2], "enabled": [True, False]}


def test_table_csv_append_rejects_different_columns(tmp_path):
    path = tmp_path / "append.csv"
    path.write_text("different\noriginal\n")
    with pytest.raises(ValueError, match="columns"):
        table([1], {}).to_csv(str(path))
    assert path.read_text() == "different\noriginal\n"


def table_response(row_metadata, camel=False):
    response = Response()
    response.status_code = 200
    response.url = f"{BASE_URL}/model-hub/develops/{DATASET_ID}/get-dataset-table/"
    row = {
        "rowId" if camel else "row_id": str(UUID(int=100)),
        "order": 7,
        str(COLUMN_ID): {"cellValue" if camel else "cell_value": 42},
        "rowMeta" if camel else "row_meta": row_metadata,
    }
    response._content = json.dumps(
        {
            "result": {
                "column_config": [
                    {
                        "id": str(COLUMN_ID),
                        "name": "number",
                        "data_type": "integer",
                        "origin_type": "OTHERS",
                        "is_frozen": False,
                        "is_visible": True,
                    }
                ],
                "table": [row],
                "metadata": {"total_pages": 1},
            }
        }
    ).encode()
    return response


@pytest.mark.parametrize(
    "row_metadata",
    [
        {"split_ids": []},
        {"split_ids": [str(UUID(int=10))]},
        {"source": {"type": "import", "name": "synthetic-source"}},
        {"split_ids": [], "source": {"type": "import"}},
    ],
)
@pytest.mark.parametrize("camel", [False, True])
def test_parser_ignores_reserved_row_metadata(row_metadata, camel):
    parsed = DatasetResponseHandler.parse(table_response(row_metadata, camel))
    assert len(parsed.rows) == 1
    assert parsed.rows[0].order == 7
    assert len(parsed.rows[0].cells) == 1
    assert parsed.rows[0].cells[0].column_id == COLUMN_ID
    assert parsed.rows[0].cells[0].value == 42
    assert parsed.to_df().to_dict("list") == {"number": [42]}


@pytest.mark.parametrize("operation", ["download", "get_column_id", "add_evaluation"])
def test_row_metadata_does_not_block_dataset_operations(tmp_path, operation):
    client = Dataset(dataset_config=dataset_config(), session=Mock())
    calls = []

    def request(config, response_handler):
        calls.append(config)
        if config.url.endswith("get-evals/"):
            return [
                {
                    "name": "quality",
                    "eval_id": 0,
                    "id": str(UUID(int=20)),
                    "config": {"required_keys": ["output"]},
                }
            ]
        if config.method == HttpMethod.POST:
            assert config.json["config"]["mapping"] == {"output": str(COLUMN_ID)}
            return {"result": "created"}
        return response_handler.parse(
            table_response({"split_ids": [], "source": {"type": "import"}})
        )

    client.request = Mock(side_effect=request)
    if operation == "download":
        frame = client.download(str(tmp_path / "metadata.csv"), load_to_pandas=True)
        assert frame["number"].tolist() == [42]
    elif operation == "get_column_id":
        assert client.get_column_id("number") == str(COLUMN_ID)
    else:
        assert (
            client.add_evaluation(
                "score", "quality", {"output": "number"}, "synthetic-model"
            )
            is client
        )
        assert calls[-1].method == HttpMethod.POST


@pytest.mark.parametrize(
    ("source", "optional"),
    [
        (
            HuggingfaceDatasetConfig(name="synthetic/data"),
            {
                "huggingface_dataset_split": "train",
                "huggingface_dataset_config": "default",
            },
        ),
        (
            HuggingfaceDatasetConfig(
                name="synthetic/data", subset="subset", split="test", num_rows=10
            ),
            {
                "huggingface_dataset_split": "test",
                "huggingface_dataset_config": "subset",
                "num_rows": 10,
            },
        ),
        (HuggingfaceDatasetConfig(name="synthetic/data", subset=None, split=None), {}),
    ],
)
def test_huggingface_create_sends_the_supported_name_field(
    monkeypatch, source, optional
):
    posts = []

    def request(client, config, response_handler):
        if config.method == HttpMethod.GET:
            raise DatasetNotFoundError("Synthetic dataset does not exist yet")
        assert config.method == HttpMethod.POST
        assert (
            config.url
            == f"{BASE_URL}/model-hub/develops/create-dataset-from-huggingface/"
        )
        posts.append(config)
        assert config.data == {
            "name": "imported",
            "huggingface_dataset_name": "synthetic/data",
            "model_type": "GenerativeLLM",
            **optional,
        }
        response = Response()
        response.status_code = 200
        response.url = config.url
        response._content = json.dumps(
            {
                "result": {
                    "dataset_id": str(DATASET_ID),
                    "dataset_name": "imported",
                    "dataset_model_type": "GenerativeLLM",
                }
            }
        ).encode()
        return response_handler.parse(response)

    monkeypatch.setattr(Dataset, "request", request)
    created = Dataset.create_dataset(
        dataset_config("imported", None), source=source, session=Mock()
    )
    assert created.dataset_config.id == DATASET_ID
    assert created.dataset_config.name == "imported"
    assert len(posts) == 1
