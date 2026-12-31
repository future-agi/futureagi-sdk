"""Cells keep their value on the way to the server and back, and server data the SDK did not write stays readable."""

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from importlib.util import find_spec
from pathlib import PurePosixPath
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from pydantic import BaseModel

from fi.datasets import dataset as dataset_module
from fi.datasets.dataset import Dataset, DatasetResponseHandler
from fi.datasets.types import Cell, Column, DatasetConfig, DataTypeChoices, Row, SourceChoices
from fi.utils.errors import DatasetError, DatasetNotFoundError, DatasetValidationError
from fi.utils.types import ModelTypes

from .test_dataset_download_files import ID_A, ID_B, _dataset, workdir  # noqa: F401
from .test_dataset_download_values import _served


class _Speaker(Enum):
    BOT = "bot"


@dataclass
class _Message:
    role: str
    to: list


class _Model(BaseModel):
    role: str
    n: int


COLUMN = "33333333-3333-4333-8333-333333333333"
ROW = "44444444-4444-4444-8444-444444444444"


def _table(data_type="text", cells=("x",), *, name="value", origin="OTHERS", processing=None):
    """The server's answer for a dataset with one column; ``None`` in ``cells`` is a row without a cell."""
    result = {
        "column_config": [{"id": COLUMN, "name": name, "data_type": data_type, "origin_type": origin, "is_visible": True}],
        "table": [
            {"row_id": str(uuid.uuid4()), "order": i, **({} if cell is None else {COLUMN: {"cell_value": cell}})}
            for i, cell in enumerate(cells)
        ],
        "metadata": {"total_pages": 1},
    }
    if processing is not None:
        result["is_processing_data"] = processing
    return result


def _answer(monkeypatch, dataset, *results):
    """Answer the table requests of ``dataset`` with raw server results, in order; the last one repeats."""
    queue = list(results)

    def request(config, response_handler=None):
        result = queue.pop(0) if len(queue) > 1 else queue[0]
        response = SimpleNamespace(url=config.url, json=lambda: {"result": json.loads(json.dumps(result))})
        return DatasetResponseHandler._parse_success(response)

    monkeypatch.setattr(dataset, "request", request)
    return dataset


# ----------------------------------------------------------------- reading cells


_NEEDS_OPENPYXL = pytest.mark.skipif(find_spec("openpyxl") is None, reason="openpyxl is an optional dependency")
EXCEL = pytest.param({"file_path": "out.xlsx"}, marks=_NEEDS_OPENPYXL)
EXCEL_NAME = pytest.param("out.xlsx", marks=_NEEDS_OPENPYXL)


@pytest.mark.parametrize("kwargs", [{}, {"format": "csv"}, {"format": "json"}, EXCEL], ids=str)
def test_a_boolean_column_of_ones_and_zeros_keeps_its_values(monkeypatch, workdir, kwargs):  # noqa: F811
    dataset = _served(monkeypatch, {"label": DataTypeChoices.BOOLEAN}, [("1",), ("0",), ("true",), ("Failed",)])
    assert dataset.download(load_to_pandas=True, **kwargs)["label"].tolist() == [True, False, True, False]


@pytest.mark.parametrize("kwargs", [{}, {"format": "csv"}, {"format": "json"}, {"format": "jsonl"}, EXCEL], ids=str)
def test_an_evaluation_that_errored_is_a_missing_value_and_not_a_fail(monkeypatch, workdir, kwargs):  # noqa: F811
    for data_type, cells, values in (("boolean", ("Passed", "error", "Failed"), [True, False]), ("float", ("0.5", "error", "1"), [0.5, 1])):
        dataset = _answer(monkeypatch, _dataset(ID_A, "a"), _table(data_type, cells, origin="evaluation"))
        read = dataset.download(load_to_pandas=True, **kwargs)["value"]
        assert read.isna().tolist() == [False, True, False]
        assert read.dropna().tolist() == values


STOPPED = "Evaluation stopped by user"
WITHOUT_A_RESULT = {
    "broken": ("error", "error"),
    "stopped": (STOPPED, "error"),
    "stopped, with the value of an earlier run": (None, "error"),
    "runs again, with the value of an earlier run": (None, "running"),
    "runs again, in the words of a task": (None, "Running"),
    "runs again after a stop": (STOPPED, "running"),
    "skipped": ("N/A", "pass"),
    "skipped, without a status": ("N/A", None),
}


@pytest.mark.parametrize("kwargs", [{}, {"format": "csv"}, {"format": "json"}, {"format": "jsonl"}, EXCEL], ids=str)
@pytest.mark.parametrize("origin", ["evaluation", "experiment_evaluation", "optimisation_evaluation"])
@pytest.mark.parametrize("case", list(WITHOUT_A_RESULT))
def test_one_evaluation_without_a_result_is_empty_and_the_column_keeps_its_type(monkeypatch, workdir, case, origin, kwargs):  # noqa: F811
    text, status = WITHOUT_A_RESULT[case]
    for data_type, good, bad, values in (("boolean", "Passed", "Failed", [True, False]), ("float", "0.9", "0.25", [0.9, 0.25])):
        table = _table(data_type, (good, text or good, bad), origin=origin)
        for row, state in zip(table["table"], ("pass", status, "pass")):
            row[COLUMN]["status"] = state
        dataset = _answer(monkeypatch, _dataset(ID_A, "a"), table)

        read = dataset.download(load_to_pandas=True, **kwargs)["value"]
        assert read.isna().tolist() == [False, True, False]
        assert read.dropna().tolist() == values
        assert pd.api.types.is_bool_dtype(read.dtype) if data_type == "boolean" else read.dtype == "float64"
        if data_type == "boolean":
            assert not read.all() and (read == False).sum() == 1  # noqa: E712

        name = kwargs.get("file_path") or f"out.{kwargs.get('format', 'csv')}"
        dataset.download(name)
        assert [value if value is None else str(value) for value in _values(name)] == [str(values[0]), None, str(values[1])]


@pytest.mark.parametrize("kwargs", [{}, {"format": "json"}, {"parse_json": True}, EXCEL], ids=str)
@pytest.mark.parametrize("data_type,good", [("boolean", "Passed"), ("float", "0.9"), ("text", "good")])
def test_a_table_with_evaluations_without_a_result_comes_with_one_warning(monkeypatch, workdir, caplog, data_type, good, kwargs):  # noqa: F811
    """An empty cell of a row counts as true in an ``if`` with pandas 3."""
    table = _table(data_type, (good, STOPPED, good, good), origin="evaluation")
    for row, state in zip(table["table"], ("pass", "error", "running", "pass")):
        row[COLUMN]["status"] = state
    dataset = _answer(monkeypatch, _dataset(ID_A, "a"), table)
    dataset.download("out.csv")
    assert caplog.records == []

    dataset.download(load_to_pandas=True, **kwargs)
    [record] = [record for record in caplog.records if "without a result" in record.getMessage()]
    assert "evaluations without a result, of 4 rows: 'value' in 2." in record.getMessage()
    assert "Check .isna() before you use the values." in record.getMessage()


def test_a_table_without_a_missing_result_comes_without_a_warning(monkeypatch, workdir, caplog):  # noqa: F811
    for origin, cells in (("evaluation", ("Passed", "Failed")), ("OTHERS", ("true", ""))):
        _answer(monkeypatch, _dataset(ID_A, "a"), _table("boolean", cells, origin=origin)).download(load_to_pandas=True)
    assert caplog.records == []


@pytest.mark.parametrize("data_type", ["text", "array"])
def test_a_choice_of_an_evaluation_that_was_stopped_is_empty(monkeypatch, workdir, data_type):  # noqa: F811
    table = _table(data_type, ("good", STOPPED, "bad"), origin="evaluation")
    for row, state in zip(table["table"], ("pass", "error", "running")):
        row[COLUMN]["status"] = state
    _answer(monkeypatch, _dataset(ID_A, "a"), table).download("out.json")
    assert _values("out.json") == ["good", None, None]


def test_a_reason_and_the_cells_of_other_columns_keep_what_the_server_has(monkeypatch, workdir):  # noqa: F811
    for data_type, origin, text, status, value in (
        ("text", "evaluation_reason", STOPPED, "error", STOPPED),
        ("text", "evaluation", "N/A?", "pass", "N/A?"),
        ("boolean", "OTHERS", "true", "error", True),
        ("float", "run_prompt", "0.5", "error", 0.5),
    ):
        table = _table(data_type, (text,), origin=origin)
        table["table"][0][COLUMN]["status"] = status
        assert _answer(monkeypatch, _dataset(ID_A, "a"), table).download(load_to_pandas=True)["value"].tolist() == [value]


def test_json_download_writes_integers_as_numbers(monkeypatch, workdir):  # noqa: F811
    work, _ = workdir
    cells = [("7",), ("",), ("9007199254740993",)]
    _served(monkeypatch, {"count": DataTypeChoices.INTEGER}, cells).download("out.json")
    assert [row["count"] for row in json.loads((work / "out.json").read_text())] == [7, None, 9007199254740993]


def _values(name, column="value"):
    """The cells of ``column`` in a downloaded file, as the file has them."""
    if name.endswith(".xlsx"):
        read = pd.read_excel(name, dtype=object, keep_default_na=False)[column].tolist()
    elif name.endswith(".csv"):
        read = pd.read_csv(name, dtype=str, keep_default_na=False)[column].tolist()
    else:
        text = open(name).read()

        def refuse(constant):
            raise AssertionError(f"{constant} is not valid JSON")

        rows = [json.loads(line, parse_constant=refuse) for line in (text.splitlines() if name.endswith("l") else [text])]
        read = [row[column] for row in (rows if name.endswith("l") else rows[0])]
    return [None if value == "" else value for value in read]


NOT_EXACT = [
    ("integer", ["02134", "10001"]),
    ("integer", ["7", "seven"]),
    ("integer", ["7", "+4915112345678"]),
    ("integer", ["1234567890123456789", "99999999999999999999"]),
    ("float", ["1.5", "007.5"]),
    ("float", ["2.5", "1e400"]),
    ("float", ["+0.5", "+14155550100"]),
    ("float", ["1.5", "+02.5"]),
    ("float", ["1.5", "12345678901234567"]),
    ("float", ["1.5", "99999999999999999999"]),
    ("float", ["1.5", "1234567890123456789.0"]),
    ("boolean", ["true", "maybe"]),
    ("datetime", ["2024-01-02", "10:30"]),
    ("datetime", ["2024-01-02", "2024-13-45"]),
    ("datetime", ["2024-01-02", "2024-01-02 10:00 EST"]),
    ("json", ['{"id": 1}', '{"x": 99999999999999999999}']),
    ("json", ['{"id": 1}', '{"x": 1234567890123456789.0}']),
    ("json", ['{"id": 1}', '{"x": 1e400}']),
    ("json", ['{"id": 1}', '{"x": NaN}']),
    ("json", ['{"id": 1}', '{"x": 1, "x": 2}']),
    ("json", ['{"id": 1}', "{'x': 1e400}"]),
    ("array", ["[1]", "[99999999999999999999]"]),
]


@pytest.mark.parametrize("name", ["out.csv", "out.json", "out.jsonl", EXCEL_NAME, None])
@pytest.mark.parametrize("order", ["one page", "last page", "first page"])
@pytest.mark.parametrize("data_type,cells", NOT_EXACT, ids=str)
def test_a_column_with_a_cell_that_would_change_stays_text(monkeypatch, workdir, data_type, cells, order, name):  # noqa: F811
    """One cell that a number, date or object cannot hold exactly keeps the whole column as text, on every page."""
    if order == "first page":
        cells = cells[::-1]
    pages = [["", *cells]] if order == "one page" else [[cells[0], ""], [cells[1]]]
    tables = [{**_table(data_type, page), "metadata": {"total_pages": len(pages)}} for page in pages]
    dataset = _answer(monkeypatch, _dataset(ID_A, "a"), *tables)
    if name is None:
        frame = dataset.download(load_to_pandas=True)
        read = [None if pd.isna(value) else str(value) for value in frame["value"]]
    else:
        dataset.download(name)
        read = _values(name)
    assert read == [cell or None for page in pages for cell in page]


@pytest.mark.parametrize("name", ["out.json", "out.jsonl", EXCEL_NAME])
def test_a_column_where_every_cell_keeps_its_value_is_typed(monkeypatch, workdir, name):  # noqa: F811
    for data_type, cells, values in (
        ("integer", ["7", "-1", "-0", "999999999999999"], [7, -1, 0, 999999999999999]),
        ("float", ["1", "1.0", "0.85", "12.50", "0.90", "1e3", ".5", "1e-05", "0.10000000000000001"], [1, 1, 0.85, 12.5, 0.9, 1000, 0.5, 1e-05, 0.1]),
        ("float", ["+0.05", "-0.2", "+1e3", "+.5", "0.33333333333333333333", "99999.99999999999999999999", "1e23", "100000000000000000000"],
         [0.05, -0.2, 1000, 0.5, 1 / 3, 1e5, 1e23, 1e20]),
        ("json", ['{"rate": 0.33333333333333333333}', "{'rate': 0.66666666666666666667}"], [{"rate": 1 / 3}, {"rate": 2 / 3}]),
        ("boolean", ["true", "0"], [True, False]),
    ):
        if name.endswith(".xlsx") and data_type == "json":
            continue  # a cell of a sheet holds the text of an object
        _answer(monkeypatch, _dataset(ID_A, "a"), _table(data_type, cells)).download(name)
        # An Excel file has 16 digits of a float.
        assert _values(name) == (values if data_type != "float" else pytest.approx(values, rel=1e-15, abs=0))
        assert not any(isinstance(value, str) for value in _values(name))


@pytest.mark.parametrize("kwargs", [{}, {"format": "json"}, {"format": "jsonl"}, EXCEL], ids=str)
@pytest.mark.parametrize("data_type", ["float", "text"])
@pytest.mark.parametrize("cells", [
    ["1.00000000000000000000", "0.66666666666666666667", "0.33333333333333333333"],
    ["100.0000000000000000", "900.0000000000000000", "0.13333333333333333333"],
    ["+0.12", "-0.05", "+0.30"],
], ids=["pass rate", "latency", "signed change"])
def test_a_column_of_decimals_can_be_averaged_sorted_and_filtered(monkeypatch, workdir, cells, data_type, kwargs):  # noqa: F811
    frame = _answer(monkeypatch, _dataset(ID_A, "a"), _table(data_type, cells)).download(load_to_pandas=True, **kwargs)
    column, numbers = frame["value"], [float(cell) for cell in cells]
    if "file_path" in kwargs and data_type == "text":
        return  # read_excel keeps the text of a text column, as in 0.9.0
    close = pytest.approx(numbers, rel=1e-15, abs=0) if "file_path" in kwargs else numbers
    assert column.dtype == "float64" and column.tolist() == close
    assert column.mean() == pytest.approx(sum(numbers) / 3)
    assert (column * 2).tolist() == pytest.approx([number * 2 for number in numbers], rel=1e-15, abs=0)
    assert frame["value"].sort_values().index.tolist() == sorted(range(3), key=numbers.__getitem__)
    assert column[column < 0.7].index.tolist() == [row for row, number in enumerate(numbers) if number < 0.7]


@pytest.mark.parametrize("kwargs", [{}, {"format": "json"}, {"format": "jsonl"}, EXCEL], ids=str)
@pytest.mark.parametrize("data_type,cells,read", [
    ("integer", ["+14155550100", "+442071838750"], None),
    ("integer", ["02134", "94105"], None),
    ("integer", ["1234567890123456789", "1234567890123456788"], [1234567890123456789, 1234567890123456788]),
    ("integer", ["1234567890123456789012345", "7"], None),
    ("integer", ["+5", "-3"], None),
], ids=["phone", "postal code", "long id", "longer id", "signed integer"])
def test_a_column_of_codes_keeps_every_character(monkeypatch, workdir, data_type, cells, read, kwargs):  # noqa: F811
    column = _answer(monkeypatch, _dataset(ID_A, "a"), _table(data_type, cells)).download(load_to_pandas=True, **kwargs)["value"]
    assert column.tolist() == (read or cells)
    assert column[column == (read or cells)[0]].tolist() == [(read or cells)[0]]


@pytest.mark.parametrize("name", ["out.json", "out.jsonl"])
def test_an_object_keeps_every_digit_of_its_numbers(monkeypatch, workdir, name):  # noqa: F811
    cells = ['{"id": 1234567890123456789, "x": 0.1, "price": 1.50}', "{'id': 9007199254740993, 'ok': True}"]
    _answer(monkeypatch, _dataset(ID_A, "a"), _table("json", cells)).download(name)
    assert _values(name) == [
        {"id": 1234567890123456789, "x": 0.1, "price": 1.5}, {"id": 9007199254740993, "ok": True},
    ]


@pytest.mark.parametrize("kwargs", [{}, {"format": "json"}, {"format": "jsonl"}, EXCEL], ids=str)
def test_a_persona_keeps_its_text(monkeypatch, workdir, kwargs):  # noqa: F811
    persona = '{"id": 1234567890123456789, "x": 1.10}'
    dataset = _answer(monkeypatch, _dataset(ID_A, "a"), _table("persona", [persona]))
    assert dataset.download(load_to_pandas=True, **kwargs)["value"].tolist() == [persona]


@_NEEDS_OPENPYXL
def test_excel_gets_long_integers_as_text(monkeypatch, workdir):  # noqa: F811
    dataset = _answer(monkeypatch, _dataset(ID_A, "a"), _table("integer", ["1234567890123456789", "5"]))
    frame = dataset.download("out.xlsx", load_to_pandas=True)
    assert _values("out.xlsx") == ["1234567890123456789", "5"]
    # Read back by the SDK they are integers again.
    assert frame["value"].tolist() == [1234567890123456789, 5]


@pytest.mark.parametrize("data_type,cells,values", [
    ("json", ['{"id": 1}', "no answer"], [{"id": 1}, "no answer"]),
    ("array", ["[1]", "no answer"], [[1], "no answer"]),
])
def test_a_text_that_is_no_json_leaves_the_other_objects_alone(monkeypatch, workdir, data_type, cells, values):  # noqa: F811
    dataset = _answer(monkeypatch, _dataset(ID_A, "a"), _table(data_type, cells))
    dataset.download("out.json")
    assert _values("out.json") == values
    assert dataset.download(load_to_pandas=True, parse_json=True)["value"].tolist() == values
    assert dataset.download(load_to_pandas=True)["value"].tolist() == [str(value) for value in values]


@pytest.mark.parametrize("name", ["out.csv", "out.json", "out.jsonl", EXCEL_NAME])
@pytest.mark.parametrize("codes", [("02134", "10001"), ("+14155550100", "7"), ("1_000", "2")], ids=str)
def test_an_integer_column_keeps_text_that_a_number_cannot_hold(monkeypatch, workdir, codes, name):  # noqa: F811
    """The server types a column as integer when int() takes every value, and keeps the text as uploaded."""
    work, _ = workdir
    dataset = _served(monkeypatch, {"zip": DataTypeChoices.INTEGER}, [(code,) for code in codes])
    dataset.download(name)
    if name.endswith(".xlsx"):
        read = pd.read_excel(work / name, dtype=str)["zip"].tolist()
    elif name.endswith(".csv"):
        read = pd.read_csv(work / name, dtype=str)["zip"].tolist()
    else:
        text = (work / name).read_text()
        rows = json.loads(text) if name.endswith(".json") else [json.loads(line) for line in text.splitlines()]
        assert rows[0]["zip"] == codes[0]
        read = [str(row["zip"]) for row in rows]
    assert read == list(codes)


@pytest.mark.parametrize("kwargs", [{}, {"format": "json"}, {"format": "jsonl"}, EXCEL], ids=str)
def test_pandas_download_keeps_integers_as_the_server_has_them(monkeypatch, workdir, kwargs):  # noqa: F811
    types = {name: DataTypeChoices.INTEGER for name in ("zip", "count", "big")}
    cells = [("02134", "1", "9007199254740993"), ("10001", "2", None)]
    frame = _served(monkeypatch, types, cells).download(load_to_pandas=True, **kwargs)
    assert frame["zip"].tolist() == ["02134", "10001"]
    assert frame["count"].tolist() == [1, 2]
    assert frame["big"].tolist()[0] == 9007199254740993
    assert frame["big"].isna().tolist() == [False, True]


@pytest.mark.parametrize("kwargs", [{}, {"format": "csv"}, {"format": "json"}, {"format": "jsonl"}], ids=str)
@pytest.mark.parametrize("data_type", ["integer", "text"])
@pytest.mark.parametrize("pages", [1, 2])
def test_hashes_of_64_bits_load_as_unsigned_integers(monkeypatch, workdir, data_type, pages, kwargs):  # noqa: F811
    """As in 0.9.0, whose JSON way rounded them."""

    def load(*cells):
        parts = [list(cells)] if pages == 1 else [list(cells[:1]), list(cells[1:])]
        tables = [{**_table(data_type, part), "metadata": {"total_pages": pages}} for part in parts]
        return _answer(monkeypatch, _dataset(ID_A, "a"), *tables).download(load_to_pandas=True, **kwargs)["value"]

    for cells in (["12345678901234567890", "42", "9876543210987654321"], ["0", "18446744073709551615"], ["7", "9223372036854775808"]):
        column = load(*cells)
        assert column.dtype == "uint64" and column.tolist() == [int(cell) for cell in cells]
        assert column[column == int(cells[1])].index.tolist() == [1]
    # The JSON reader of pandas 2 rounds these too.
    for cells in (["9223372036854775807", "42"], ["1234567890123456789", "-9223372036854775808"]):
        column = load(*cells)
        assert column.dtype == "int64" and column.tolist() == [int(cell) for cell in cells]
    # The whole column is text when a number cannot hold one of the cells, or pandas has no unsigned column for them.
    for other in ("-1", "042", "+42", "-0", "abc", "18446744073709551617"):
        assert load("12345678901234567890", other).tolist() == ["12345678901234567890", other]
    column = load("12345678901234567890", "", "42")
    assert column.tolist()[::2] == ["12345678901234567890", "42"] and (pd.isna(column[1]) or column[1] == "")


@pytest.mark.parametrize("other", ["hello", "5"])
@pytest.mark.parametrize("kwargs", [{}, {"format": "csv"}, {"format": "json"}], ids=str)
@pytest.mark.parametrize("data_type", [DataTypeChoices.TEXT, DataTypeChoices.OTHERS])
def test_pandas_download_keeps_007_next_to_a_missing_cell(monkeypatch, workdir, other, kwargs, data_type):  # noqa: F811
    dataset = _served(monkeypatch, {"note": data_type}, [("nan",), (other,), ("007",)])
    note = dataset.download(load_to_pandas=True, **kwargs)["note"]
    assert note.tolist()[1:] == [other, "007"]
    # read_json keeps the text "nan" next to words, as in 0.9.0.
    assert note[0] == "nan" if kwargs == {"format": "json"} and other == "hello" else pd.isna(note[0])


@pytest.mark.parametrize("data_type", ["text", "float", "boolean"])
def test_a_price_a_score_or_a_flag_with_an_empty_cell_loads_as_in_the_released_version(monkeypatch, workdir, data_type):  # noqa: F811
    """The server types a column with an empty cell as text. 0.9.0 loads its numbers and booleans as such."""
    if data_type != "boolean":
        dataset = _answer(monkeypatch, _dataset(ID_A, "a"), _table(data_type, ["12.50", "9.99", "", "3.00", "1e3"]))
        for kwargs in ({}, {"format": "csv"}):
            price = dataset.download(load_to_pandas=True, **kwargs)["value"]
            assert price.dtype == "float64" and price.isna().tolist() == [False, False, True, False, False]
            assert (price.max(), price.sort_values().index[0]) == (1000, 3)
        return
    flags = _answer(monkeypatch, _dataset(ID_A, "a"), _table("text", ["true", "false", "", "TRUE"]))
    frame = flags.download(load_to_pandas=True)
    assert frame.index[frame["value"] == False].tolist() == [1]  # noqa: E712 - as a user writes it
    assert frame.index[frame["value"] == True].tolist() == [0, 3]  # noqa: E712


@pytest.mark.parametrize(("texts", "days", "note"), [
    (["12/31/2024", "03/04/2024", "2024/1/5"], ["2024-12-31", "2024-03-04", "2024-01-05"],
     "Column 'value': '03/04/2024' is read with the month first, as 2024-03-04."),
    (["31/12/2024", "03/04/2024"], ["2024-12-31", "2024-03-04"],
     "Column 'value': '03/04/2024' is read with the month first, as 2024-03-04, and '31/12/2024' with the day first."),
    (["2024-01-02T10:00:00Z", "2024-01-03 10:00:00"], ["2024-01-02", "2024-01-03"],
     "Column 'value': some dates have a time zone and some do not, such as '2024-01-03 10:00:00', which is read as UTC. "
     "All are given in UTC."),
    (["12/31/2024", "2024-01-02 03:04:05", "05/05/2024"], ["2024-12-31", "2024-01-02", "2024-05-05"], None),
])
def test_dates_load_as_in_the_released_version_with_one_warning(monkeypatch, workdir, caplog, texts, days, note):  # noqa: F811
    pages = [{**_table("datetime", [text]), "metadata": {"total_pages": len(texts)}} for text in texts]
    for tables in (pages, [_table("datetime", texts)]):
        caplog.clear()
        dataset = _answer(monkeypatch, _dataset(ID_A, "a"), *tables)
        with caplog.at_level(logging.WARNING):
            read = dataset.download(load_to_pandas=True)["value"]
        assert [str(value)[:10] for value in read] == days
        assert [record.getMessage() for record in caplog.records] == ([note] if note else [])
    if "Z" not in texts[0]:
        frame = _answer(monkeypatch, _dataset(ID_A, "a"), _table("datetime", texts)).download(load_to_pandas=True, format="json")
        assert frame["value"].dt.strftime("%Y-%m-%d").tolist() == days


INDIA = ["2026-01-01 00:30+05:30", "", "2026-01-02T10:00:00+05:30"]
MIXED = ["2026-01-01 00:30+05:30", "", "2026-01-02T10:00:00+01:00"]


@pytest.mark.parametrize("split", [False, True], ids=["one-page", "a-page-per-row"])
@pytest.mark.parametrize(
    ("texts", "csv", "excel", "note"),
    [
        (INDIA, ["2026-01-01 00:30:00+05:30", "2026-01-02 10:00:00+05:30"], ["2026-01-01 00:30:00", "2026-01-02 10:00:00"], None),
        (MIXED, ["2025-12-31 19:00:00+00:00", "2026-01-02 09:00:00+00:00"], ["2025-12-31 19:00:00", "2026-01-02 09:00:00"],
         "Column 'value': the dates have different time zones. All are given in UTC."),
    ],
    ids=["one-zone", "several-zones"],
)
def test_dates_keep_their_time_zone_when_they_have_the_same_one(monkeypatch, workdir, caplog, texts, csv, excel, note, split):  # noqa: F811
    """A change to UTC moves a row to another day."""
    parts = [[text] for text in texts] if split else [texts]
    pages = [{**_table("datetime", part), "metadata": {"total_pages": len(parts)}} for part in parts]

    def download(*args, **kwargs):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            result = _answer(monkeypatch, _dataset(ID_A, "a"), *pages).download(*args, **kwargs)
        assert [record.getMessage() for record in caplog.records] == ([note] if note else [])
        return result

    download("out.csv")
    assert _values("out.csv")[::2] == csv
    for name in ("out.json", "out.jsonl"):
        download(name)
        assert _values(name) == [csv[0].replace(" ", "T"), None, csv[1].replace(" ", "T")]
    assert download(load_to_pandas=True)["value"].dropna().tolist() == csv
    assert [str(value) for value in download(load_to_pandas=True, format="json")["value"].dropna()] == csv
    if find_spec("openpyxl"):
        download("out.xlsx")
        assert [str(value) for value in pd.read_excel("out.xlsx")["value"].dropna()] == excel


@pytest.mark.parametrize("fmt", ["json", "jsonl"])
def test_a_very_small_number_loads(monkeypatch, workdir, fmt):  # noqa: F811
    types = {"p": DataTypeChoices.FLOAT, "note": DataTypeChoices.TEXT, "ok": DataTypeChoices.BOOLEAN, "n": DataTypeChoices.TEXT}
    cells = [("1e-310", "007", "true", "5"), ("5e-324", "x", "", "2"),("0.30000000000000004", "", "false", "1.50")]
    frame = _served(monkeypatch, types, cells).download(load_to_pandas=True, format=fmt)
    assert frame["p"].tolist() == [1e-310, 5e-324, 0.30000000000000004]
    assert frame["note"].tolist()[:2] == ["007", "x"]
    assert frame["ok"].tolist()[::2] == [True, False] and frame["ok"].isna()[1]
    assert frame["n"].tolist() == [5, 2, 1.5]


@pytest.mark.parametrize("texts", [["007", "42"], ["1e400", "2"], ["2024-01-02", "2024-01-03"]], ids=str)
@pytest.mark.parametrize("kwargs", [{}, {"format": "json"}, {"format": "jsonl"}, EXCEL], ids=str)
@pytest.mark.parametrize("name", ["code", "created_at"])
def test_pandas_download_keeps_text_that_reads_as_another_type(monkeypatch, workdir, texts, kwargs, name):  # noqa: F811
    dataset = _served(monkeypatch, {name: DataTypeChoices.TEXT}, [(text,) for text in texts])
    assert dataset.download(load_to_pandas=True, **kwargs)[name].tolist() == texts


def test_json_pandas_download_keeps_a_number_column_named_like_a_date(monkeypatch, workdir):  # noqa: F811
    dataset = _served(monkeypatch, {"timestamp": DataTypeChoices.INTEGER}, [("1700000000",)])
    assert dataset.download(load_to_pandas=True, format="json")["timestamp"].tolist() == [1700000000]


def test_pandas_download_keeps_every_digit_of_a_float(monkeypatch, workdir):  # noqa: F811
    values = [0.30000000000000004, 1 / 7, 1e-300]
    for kwargs in ({}, {"format": "json"}):
        dataset = _served(monkeypatch, {"score": DataTypeChoices.FLOAT}, [(repr(value),) for value in values])
        assert dataset.download(load_to_pandas=True, **kwargs)["score"].tolist() == values


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (_table(cells=["x" * 70_000]), ["x" * 70_000]),
        (_table(cells=["x", None]), ["x", None]),
        (_table(name="n" * 300), ["x"]),
        (_table("document", ["https://files.test/a.pdf"]), ["https://files.test/a.pdf"]),
        (_table("a_later_type", origin="a_later_source"), ["x"]),
    ],
    ids=["long-cell", "row-without-cells", "long-column-name", "document", "unknown-type"],
)
def test_a_dataset_the_server_accepted_can_be_downloaded(monkeypatch, workdir, result, expected):  # noqa: F811
    work, _ = workdir
    _answer(monkeypatch, _dataset(ID_A, "a"), result).download("out.json")
    assert [list(row.values())[0] for row in json.loads((work / "out.json").read_text())] == expected


def test_limits_still_hold_for_new_values():
    for build in (
        lambda: Cell(value="x" * 65_536),
        lambda: Row(cells=[]),
        lambda: Column(name="n" * 256, data_type=DataTypeChoices.TEXT),
    ):
        with pytest.raises(ValueError):
            build()


def test_star_import_leaves_the_time_module_alone():
    names = {}
    exec("import time\nfrom fi.datasets.types import *", names)
    assert callable(names["time"].monotonic)


def test_column_choices_cover_the_server():
    assert {"images", "document", "persona", "others"} <= {choice.value for choice in DataTypeChoices}
    assert SourceChoices("eval_playground") is SourceChoices.EVAL_PLAYGROUND


# ----------------------------------------------------------------- an import that is still running


def test_download_waits_for_the_import_of_the_file(monkeypatch, workdir):  # noqa: F811
    waits = []
    monkeypatch.setattr(dataset_module.time, "sleep", waits.append)
    unfinished = [_table(cells=[], processing=True), _table(cells=[None], processing=True)]
    dataset = _answer(monkeypatch, _dataset(ID_A, "a"), *unfinished, _table(processing=False))

    assert dataset.download(load_to_pandas=True)["value"].tolist() == ["x"]
    assert len(waits) == 2


def test_download_warns_when_the_import_does_not_finish(monkeypatch, workdir, caplog):  # noqa: F811
    monkeypatch.setattr(dataset_module, "IMPORT_TIMEOUT", 0)
    dataset = _answer(monkeypatch, _dataset(ID_A, "a"), _table(processing=True))

    with caplog.at_level(logging.WARNING):
        assert dataset.download(load_to_pandas=True)["value"].tolist() == ["x"]
    assert "still importing dataset 'reviews'" in caplog.text


def test_an_import_that_never_finishes_is_waited_for_once(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(dataset_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(dataset_module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    dataset = _answer(monkeypatch, _dataset(ID_A, "a"), _table(name=" question", processing=True))

    assert dataset._with_column_ids("{{question}} {{ question}}") == f"{{{{{COLUMN}}}}} {{{{{COLUMN}}}}}"
    assert dataset.get_column_id("other") is None
    assert clock[0] == dataset_module.IMPORT_TIMEOUT


# ----------------------------------------------------------------- Excel


@pytest.mark.parametrize("engine", ["openpyxl", "xlsxwriter"])
def test_excel_download_says_when_a_cell_cannot_hold_the_text(monkeypatch, workdir, caplog, engine):  # noqa: F811
    pytest.importorskip("openpyxl")
    if engine == "xlsxwriter":
        pytest.importorskip("xlsxwriter")
    types = {"log": DataTypeChoices.TEXT, "long": DataTypeChoices.TEXT, "ok": DataTypeChoices.TEXT}
    dataset = _served(monkeypatch, types, [("a\x1b[31mb\tc", "x" * 40_000, "fine")])

    with caplog.at_level(logging.WARNING), pd.option_context("io.excel.xlsx.writer", engine):
        dataset.download("out.xlsx")

    row = pd.read_excel("out.xlsx").iloc[0]
    assert (row["log"], len(row["long"]), row["ok"]) == ("a[31mb\tc", 32_767, "fine")
    assert "Text was shortened in: log, long." in caplog.text


def test_xls_download_is_refused_before_any_request():
    with pytest.raises(ValueError, match="Use .xlsx"):
        _dataset(ID_A, "a").download("out.xls")


def test_download_takes_a_path_object(monkeypatch, workdir):  # noqa: F811
    work, _ = workdir
    _served(monkeypatch, {"text": DataTypeChoices.TEXT}, [("a",)]).download(work / "out.csv")
    assert (work / "out.csv").read_text().split() == ["text", "a"]


# ----------------------------------------------------------------- sending cells


def _sent(monkeypatch, call):
    dataset = _dataset(ID_A, "a")
    sent = []

    def request_with_retry(config, response_handler, max_retries=3):
        sent.append(config)
        return DatasetConfig(id=ID_A, name="reviews", model_type=ModelTypes.GENERATIVE_LLM)

    monkeypatch.setattr(dataset, "request_with_retry", request_with_retry)
    call(dataset)
    return sent


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (np.int64(5), 5),
        (np.float32(0.5), 0.5),
        (np.bool_(True), True),
        (np.array([1, 2]), [1, 2]),
        (np.datetime64("2024-01-02T03:04:05", "ns"), "2024-01-02T03:04:05"),
        (datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc), "2024-01-02T03:04:05+00:00"),
        (date(2024, 1, 2), "2024-01-02"),
        (pd.Timestamp("2024-01-02T03:04:05+05:30"), "2024-01-02T03:04:05+05:30"),
        (timedelta(hours=1), "P0DT1H0M0S"),
        (float("nan"), None),
        (float("inf"), None),
        (pd.NA, None),
        (pd.NaT, None),
        (uuid.UUID(int=5), str(uuid.UUID(int=5))),
        (Decimal("1.10"), "1.10"),
        ({"a": [np.int64(1), float("nan")]}, {"a": [1, None]}),
        (np.float32(0.1), 0.1),
        (np.array([1.5, float("nan")]), [1.5, None]),
        (_Message("user", [_Speaker.BOT]), {"role": "user", "to": ["bot"]}),
        (_Model(role="user", n=1), {"role": "user", "n": 1}),
        (_Speaker.BOT, "bot"),
        (PurePosixPath("a/b"), "a/b"),
        ("text", "text"),
        (None, None),
    ],
    ids=str,
)
def test_add_rows_sends_a_value_that_json_can_hold(monkeypatch, value, expected):
    rows = [Row(cells=[Cell(column_name="c", value=value)])]
    [config] = _sent(monkeypatch, lambda dataset: dataset.add_rows(rows))
    sent = json.loads(json.dumps(config.json, allow_nan=False))["rows"][0]["cells"][0]["value"]
    assert (sent, type(sent)) == (expected, type(expected))


def _uploaded_rows(monkeypatch, frame):
    dataset = _dataset(ID_A, "a")
    dataset.dataset_config.id = None
    sent = []

    def request_with_retry(config, response_handler, max_retries=3):
        sent.append(config.files["file"][1])
        return DatasetConfig(id=ID_A, name="reviews", model_type=ModelTypes.GENERATIVE_LLM)

    monkeypatch.setattr(dataset, "request_with_retry", request_with_retry)
    dataset.create(frame)
    # str.splitlines() also ends a line at U+2028, as some JSON Lines readers do.
    return [json.loads(line) for line in sent[0].decode("utf-8").splitlines()]


def test_a_value_without_a_text_form_is_refused_with_its_column(monkeypatch):
    with pytest.raises(TypeError, match="Column 'c': A cell cannot hold a value of type object"):
        _sent(monkeypatch, lambda dataset: dataset.add_rows([Row(cells=[Cell(column_name="c", value=object())])]))
    loop = _Plain()
    loop.nested = loop
    with pytest.raises(DatasetValidationError, match="Column 'msg': A cell cannot hold a value of type _Plain"):
        _uploaded_rows(monkeypatch, pd.DataFrame({"msg": [loop]}))
    items = []
    items.append(items)
    with pytest.raises(DatasetValidationError, match="Column 'msg': A cell holds a value that contains itself"):
        _uploaded_rows(monkeypatch, pd.DataFrame({"msg": [{"a": items}]}))


@pytest.mark.parametrize("value", ["cut \ud83d", "\ude00 end", ["a", "\ud83d"], {"\ud83d": 1}], ids=ascii)
def test_half_a_character_is_refused_with_its_column_before_the_upload(monkeypatch, value):
    with pytest.raises(DatasetValidationError, match="Column 'msg': A text holds one half of a character"):
        _uploaded_rows(monkeypatch, pd.DataFrame({"msg": pd.Series(["ok", value], dtype=object)}))
    with pytest.raises(DatasetValidationError, match="Column 'msg': A text holds one half of a character"):
        _sent(monkeypatch, lambda dataset: dataset.add_rows([Row(cells=[Cell(column_name="msg", value=value)])]))


class _Plain:
    kind = "class attribute"

    def __init__(self):
        self.a = 1
        self.nested = _Message("user", [_Speaker.BOT])
        self._hidden = 2

    @property
    def double(self):
        return self.a * 2

    @property
    def broken(self):
        raise RuntimeError("not now")

    def method(self):
        return None


class _WithToDict:
    def toDict(self):
        return {"n": np.int64(1)}


@pytest.mark.parametrize("value", [_Plain(), _WithToDict(), _Message("user", ["a"]), _Speaker.BOT, 1 + 2j, object()], ids=repr)
def test_dataframe_upload_sends_the_fields_that_pandas_finds_in_an_object(monkeypatch, value):
    frame = pd.DataFrame({"c": pd.Series([value, value], dtype=object)})
    expected = [json.loads(line) for line in frame.to_json(orient="records", lines=True).splitlines()]
    assert _uploaded_rows(monkeypatch, frame) == expected


def test_dataframe_upload_sends_the_fields_of_a_model(monkeypatch):
    assert _uploaded_rows(monkeypatch, pd.DataFrame({"msg": [_Model(role="user", n=1)]})) == [{"msg": {"role": "user", "n": 1}}]


def test_dataframe_upload_is_not_larger_than_its_text(monkeypatch):
    text = "日本語" * 1000
    vector = np.linspace(0, 1, 500, dtype=np.float32)
    dataset, sent = _dataset(ID_A, "a"), []
    dataset.dataset_config.id = None

    def request_with_retry(config, response_handler, max_retries=3):
        sent.append(config.files["file"][1])
        return DatasetConfig(id=ID_A, name="reviews", model_type=ModelTypes.GENERATIVE_LLM)

    monkeypatch.setattr(dataset, "request_with_retry", request_with_retry)
    dataset.create(pd.DataFrame({"t": [text, "\U0001f600"], "v": [vector, vector]}))
    first, second = sent[0].decode("utf-8").splitlines()
    assert json.loads(first)["t"] == text and json.loads(second)["t"] == "\U0001f600"
    assert np.array_equal(np.array(json.loads(first)["v"], dtype=np.float32), vector)
    assert len(first.encode()) < len(text.encode()) + 500 * 14


def test_dataframe_upload_keeps_every_digit_and_every_character(monkeypatch):
    values = [1e-12, 0.30000000000000004, 1 / 7]
    texts = ["line\u2028separator", "next\u0085line", "日本 🎉"]
    rows = _uploaded_rows(monkeypatch, pd.DataFrame({"p": values, "t": texts}))
    assert [row["p"] for row in rows] == values
    assert [row["t"] for row in rows] == texts


def test_dataframe_upload_keeps_nullable_integers_and_dates(monkeypatch):
    frame = pd.DataFrame(
        {
            "n": pd.array([1, None], dtype="Int64"),
            "when": [pd.Timestamp("2024-01-02T03:04:05+05:30"), pd.NaT],
            "f": [float("inf"), 1.5],
            "o": [{"a": np.int64(1)}, np.array([1])],
        }
    )
    assert _uploaded_rows(monkeypatch, frame) == [
        {"n": 1, "when": "2024-01-02T03:04:05+05:30", "f": None, "o": {"a": 1}},
        {"n": None, "when": None, "f": 1.5, "o": [1]},
    ]


# ----------------------------------------------------------------- run prompt


def _run_prompt_dataset(monkeypatch):
    dataset = _dataset(ID_A, "a")
    sent = []
    ids = {"question": "id-q", "context": "id-c"}
    monkeypatch.setattr(dataset, "get_column_id", ids.get)
    monkeypatch.setattr(dataset, "request_with_retry", lambda config, response_handler: sent.append(config.json))
    return dataset, sent


def test_add_run_prompt_leaves_the_messages_for_the_next_model(monkeypatch):
    dataset, sent = _run_prompt_dataset(monkeypatch)
    messages = [
        {"role": "system", "content": "Use {{context}}"},
        {"role": "user", "content": [{"type": "text", "text": "{{ question }}"}, "plain"]},
    ]
    before = json.loads(json.dumps(messages))

    for model in ("model-a", "model-b"):
        dataset.add_run_prompt(name=model, model=model, messages=messages)

    assert messages == before
    assert [body["config"]["messages"] for body in sent] == [
        [
            {"role": "system", "content": [{"type": "text", "text": "Use {{id-c}}"}]},
            {"role": "user", "content": [{"type": "text", "text": "{{id-q}}"}, {"type": "text", "text": "plain"}]},
        ]
    ] * 2


def test_add_run_prompt_names_a_column_that_does_not_exist(monkeypatch):
    dataset, _ = _run_prompt_dataset(monkeypatch)
    with pytest.raises(DatasetError, match=r"'\{\{missing\}\}' not found"):
        dataset.add_run_prompt(name="a", model="m", messages=[{"role": "user", "content": "{{missing}}"}])


# ----------------------------------------------------------------- lookups by name


@pytest.fixture
def names(monkeypatch):
    """A server with one dataset named ``reviews``; ``ids["reviews"]`` is its current id."""
    monkeypatch.setattr(Dataset, "_dataset_instance_cache", dataset_module.LRUCache())
    ids = {"reviews": ID_A}

    def request(self, config, response_handler=None):
        if config.url.endswith("get-datasets-names/"):
            if "reviews" not in ids:
                raise DatasetNotFoundError("none")
            return DatasetConfig(id=ids["reviews"], name="reviews", model_type=ModelTypes.GENERATIVE_LLM)
        if str(config.method.value) == "DELETE":
            ids.pop("reviews", None)
            return {}
        if str(ids.get("reviews")) not in config.url:
            raise DatasetNotFoundError("gone")
        return DatasetResponseHandler._parse_success(
            SimpleNamespace(url=config.url, json=lambda: {"result": _table()})
        )

    monkeypatch.setattr(Dataset, "request", request)
    return ids


KEYS = {"fi_api_key": "k", "fi_secret_key": "s", "fi_base_url": "http://api.test"}


def test_a_dataset_deleted_through_another_client_is_looked_up_again(names, workdir):  # noqa: F811
    Dataset.get_dataset_config("reviews", **KEYS)
    Dataset(DatasetConfig(name="reviews", model_type=ModelTypes.GENERATIVE_LLM), **KEYS).delete()
    names["reviews"] = ID_B

    assert str(Dataset.get_dataset_config("reviews", **KEYS).dataset_config.id) == str(ID_B)


def test_a_dataset_the_server_no_longer_has_is_looked_up_again(names, workdir):  # noqa: F811
    Dataset.get_dataset_config("reviews", **KEYS)
    names["reviews"] = ID_B

    assert len(Dataset.download_dataset("reviews", load_to_pandas=True, **KEYS)) == 1
