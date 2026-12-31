"""A call by name works on the dataset that has the name now, and an empty name stands for no dataset.

The cases use a small server with datasets that are renamed, replaced and deleted between two calls of one
process, as people do in the app, and read which dataset each request was for.
"""

from __future__ import annotations

import json
import uuid
from enum import Enum
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from fi.datasets.dataset import Dataset, DatasetResponseHandler, LRUCache
from fi.datasets.types import DatasetConfig
from fi.utils.errors import DatasetError, DatasetNotFoundError, DatasetValidationError
from fi.utils.types import ModelTypes

FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"
KEYS = {"fi_api_key": "k", "fi_secret_key": "s", "fi_base_url": "http://api.test"}


class Server:
    """Datasets as ``{id: name}``, and the id of the dataset that each change or download was sent for."""

    def __init__(self, datasets: dict) -> None:
        self.datasets = dict(datasets)
        self.lookups = 0
        self.used: list = []

    def request(self, client, config, response_handler=None):
        url, params = config.url, dict(config.params or {})
        if url.endswith("get-datasets-names/"):
            self.lookups += 1
            wanted, left_out = params.get("search_text") or "", params.pop("excluded_dataset", [])
            result = {"datasets": [
                {"dataset_id": key, "name": name, "model_type": "GenerativeLLM"}
                for key, name in self.datasets.items() if wanted in name and key not in left_out
            ]}
            # doseq, as requests writes a query: the value of an enum and not its name.
            url += "?" + urlencode({key: "" if value is None else value for key, value in params.items()}, doseq=True)
            return DatasetResponseHandler._parse_success(self._answer(url, result))
        if config.method.value == "DELETE":
            self.used += config.json["dataset_ids"]
            for key in config.json["dataset_ids"]:
                del self.datasets[key]
            return {}
        dataset_id = next((part for part in url.split("/") if part in (FIRST, SECOND)), None)
        if dataset_id not in self.datasets:
            raise DatasetNotFoundError("gone")
        self.used.append(dataset_id)
        if "get-dataset-table" in url:
            return DatasetResponseHandler._parse_success(self._answer(url, self._table(dataset_id)))
        return {}

    def _table(self, dataset_id: str) -> dict:
        column = str(uuid.uuid4())
        return {
            "column_config": [{"id": column, "name": "from", "data_type": "text", "origin_type": "OTHERS", "is_visible": True}],
            "table": [{"row_id": str(uuid.uuid4()), "order": 0, column: {"cell_value": self.datasets[dataset_id]}}],
            "metadata": {"total_pages": 1},
        }

    @staticmethod
    def _answer(url: str, result: dict):
        return SimpleNamespace(url=url, json=lambda: {"result": json.loads(json.dumps(result))})


@pytest.fixture
def serve(monkeypatch, tmp_path):
    def start(datasets: dict) -> Server:
        server = Server(datasets)
        monkeypatch.setattr(Dataset, "request", lambda self, config, response_handler=None: server.request(self, config))
        return server

    monkeypatch.setattr(Dataset, "_dataset_instance_cache", LRUCache())
    monkeypatch.chdir(tmp_path)
    return start


CALLS = {
    "add_dataset_rows": lambda name: Dataset.add_dataset_rows(name, [{"cells": [{"column_name": "from", "value": "x"}]}], **KEYS),
    "add_dataset_columns": lambda name: Dataset.add_dataset_columns(name, [{"name": "new", "data_type": "text"}], **KEYS),
    "download_dataset": lambda name: Dataset.download_dataset(name, load_to_pandas=True, **KEYS),
    "delete_dataset": lambda name: Dataset.delete_dataset(name, **KEYS),
    "get_dataset_config().add_rows": lambda name: Dataset.get_dataset_config(name, **KEYS).add_rows(
        [{"cells": [{"column_name": "from", "value": "x"}]}]),
    "get_dataset_config().download": lambda name: Dataset.get_dataset_config(name, **KEYS).download("rows.csv"),
    "get_dataset_config().delete": lambda name: Dataset.get_dataset_config(name, **KEYS).delete(),
}
calls = pytest.mark.parametrize("call", list(CALLS))


@calls
def test_a_call_by_name_works_on_the_dataset_that_has_the_name_now(serve, call):
    server = serve({FIRST: "daily"})
    Dataset.get_dataset_config("daily", **KEYS)
    server.datasets = {FIRST: "archive", SECOND: "daily"}  # renamed in the app, and a new one made

    result = CALLS[call]("daily")

    assert set(server.used) == {SECOND}
    assert FIRST in server.datasets
    if call == "download_dataset":
        assert result["from"].tolist() == ["daily"]


@calls
def test_a_renamed_dataset_is_not_found_under_its_old_name(serve, call):
    server = serve({FIRST: "weekly"})
    Dataset.get_dataset_config("weekly", **KEYS)
    server.datasets = {FIRST: "weekly-kept"}

    with pytest.raises(DatasetNotFoundError):
        CALLS[call]("weekly")

    assert server.used == []
    assert server.datasets == {FIRST: "weekly-kept"}


def test_a_dataset_that_was_made_again_is_found_at_once(serve):
    server = serve({FIRST: "daily"})
    Dataset.get_dataset_config("daily", **KEYS)
    server.datasets = {SECOND: "daily"}

    assert Dataset.download_dataset("daily", load_to_pandas=True, **KEYS)["from"].tolist() == ["daily"]


@pytest.mark.parametrize("name", [None, "", "  ", "\n"])
@calls
def test_an_empty_name_is_refused_also_with_one_dataset(serve, call, name):
    server = serve({FIRST: "the only one"})

    with pytest.raises(DatasetError, match="[Nn]ame must be provided"):
        CALLS[call](name)

    assert (server.lookups, server.used) == (0, [])


class _Names(str, Enum):
    DAILY = "daily"


@pytest.mark.parametrize("name", [["daily", "weekly"], ("daily",), {"daily"}, {"daily": 1}, iter(["daily"])], ids=lambda name: type(name).__name__)
@calls
def test_more_than_one_name_is_refused(serve, call, name):
    server = serve({FIRST: "daily", SECOND: "weekly"})

    with pytest.raises(DatasetError, match="Give one dataset name as text, not a "):
        CALLS[call](name)

    assert (server.lookups, server.used) == (0, [])


@calls
def test_a_name_from_an_enum_is_a_name(serve, call):
    server = serve({FIRST: "daily", SECOND: "weekly"})
    CALLS[call](_Names.DAILY)
    assert set(server.used) == {FIRST}


@pytest.mark.parametrize("excluded", [[object()], [None], [7], [["daily"]], SimpleNamespace(id=FIRST)], ids=["object", "None", "number", "list", "dataset"])
def test_an_excluded_dataset_is_an_id_or_a_name(serve, excluded):
    server = serve({FIRST: "daily"})
    with pytest.raises(DatasetValidationError, match="excluded_datasets takes IDs or names, not a"):
        Dataset.get_dataset_config("daily", excluded, **KEYS)
    assert server.lookups == 0


@pytest.mark.parametrize("excluded", [[FIRST], FIRST, [uuid.UUID(FIRST)], [FIRST.upper()], [FIRST.replace("-", "")],["daily"], [_Names.DAILY], (SECOND, FIRST)], ids=str)
def test_an_excluded_dataset_is_never_returned(serve, excluded):
    server = serve({FIRST: "daily"})
    with pytest.raises(DatasetNotFoundError):
        Dataset.get_dataset_config("daily", excluded, **KEYS).delete()
    assert server.datasets == {FIRST: "daily"}


def test_of_two_datasets_with_one_name_the_other_is_found(serve):
    """The server reads the IDs under ``excluded_dataset``, and leaves these datasets out."""
    serve({FIRST: "daily", SECOND: "daily"})
    assert str(Dataset.get_dataset_config("daily", [FIRST, "another"], **KEYS).dataset_config.id) == SECOND


def test_an_answer_to_a_lookup_without_a_name_is_no_dataset():
    answer = Server({FIRST: "the only one"})
    with pytest.raises(DatasetError, match="without a name"):
        answer.request(None, SimpleNamespace(url="http://api.test/model-hub/develops/get-datasets-names/", params={}, method=None))


def test_a_client_that_was_opened_keeps_its_dataset_after_a_rename(serve):
    server = serve({FIRST: "daily"})
    client = Dataset(DatasetConfig(name="daily", model_type=ModelTypes.GENERATIVE_LLM), **KEYS)
    server.datasets = {FIRST: "archive", SECOND: "daily"}

    client.add_rows([{"cells": [{"column_name": "from", "value": "x"}]}])

    assert server.used == [FIRST]
