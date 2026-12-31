"""Datetimes, text and structured cells keep their value in every download format."""

import json
import warnings
from datetime import date, datetime

import pandas as pd
import pytest

from fi.datasets.types import Cell, Column, DatasetTable, DataTypeChoices, Row, _json_records, _write_excel

from .test_dataset_download_files import ID_A, _dataset, _serve, workdir  # noqa: F401

LITERALS = ["NaN", "None", "null", "", "NA", "007", "plain"]


def _pages(types, *pages):
    columns = [Column(name=name, data_type=data_type) for name, data_type in types.items()]
    return [
        DatasetTable(
            id=ID_A,
            columns=columns,
            rows=[Row(cells=[Cell(column_id=c.id, value=v) for c, v in zip(columns, row)]) for row in rows],
            metadata={"total_pages": len(pages)},
        )
        for rows in pages
    ]


def _served(monkeypatch, types, *pages):
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _pages(types, *pages))
    return dataset


# ----------------------------------------------------------------- datetimes in JSON

DATETIMES = {"when": DataTypeChoices.DATETIME, "created_at": DataTypeChoices.DATETIME}
DATETIME_PAGES = (
    [("2026-03-02T10:00:05", "2026-03-02T10:00:05.250000"), ("", None)],
    [("2026-03-03T10:00:05.5", "2026-03-03T00:00:00")],
)


@pytest.mark.parametrize("fmt", ["json", "jsonl"])
@pytest.mark.parametrize("by_path", [True, False], ids=["path", "format"])
def test_json_download_writes_datetimes_as_iso_text(monkeypatch, workdir, fmt, by_path):  # noqa: F811
    work, _ = workdir
    dataset = _served(monkeypatch, DATETIMES, *DATETIME_PAGES)

    if by_path:
        dataset.download(str(work / f"reviews.{fmt}"))
    else:
        dataset.download(format=fmt)

    text = (work / f"reviews.{fmt}").read_text()
    records = json.loads(text) if fmt == "json" else [json.loads(line) for line in text.splitlines()]
    assert records == [
        {"when": "2026-03-02T10:00:05", "created_at": "2026-03-02T10:00:05.250000"},
        {"when": None, "created_at": None},
        {"when": "2026-03-03T10:00:05.500000", "created_at": "2026-03-03T00:00:00"},
    ]


@pytest.mark.parametrize("fmt", ["json", "jsonl"])
def test_json_pandas_download_returns_datetimes_whatever_the_column_name(monkeypatch, workdir, fmt):  # noqa: F811
    frame = _served(monkeypatch, DATETIMES, *DATETIME_PAGES).download(load_to_pandas=True, format=fmt)

    for name in DATETIMES:
        assert pd.api.types.is_datetime64_any_dtype(frame[name])
        assert frame[name].isna().tolist() == [False, True, False]
    assert frame["when"][2] == pd.Timestamp("2026-03-03T10:00:05.5")
    assert frame["created_at"][0] == pd.Timestamp("2026-03-02T10:00:05.25")


@pytest.mark.parametrize("extension", ["json", "jsonl"])
def test_table_json_files_write_datetimes(tmp_path, extension):
    target = tmp_path / f"table.{extension}"
    _pages(DATETIMES, *DATETIME_PAGES)[0].to_file(str(target))

    first = json.loads(target.read_text().splitlines()[0])
    first = first[0] if extension == "json" else first
    assert first["when"] == "2026-03-02T10:00:05"


def test_json_records_encodes_every_date_type_and_missing_marker():
    values = [pd.Timestamp("2026-01-02T03:04:05Z"), datetime(2026, 1, 2), date(2026, 1, 2), pd.NaT, pd.NA, float("nan"), None]
    frame = pd.DataFrame({"v": pd.Series(values, dtype=object)})

    assert [record["v"] for record in _json_records(frame)] == [
        "2026-01-02T03:04:05+00:00", "2026-01-02T00:00:00", "2026-01-02", None, None, None, None,
    ]


# ----------------------------------------------------------------- text that looks missing


@pytest.mark.parametrize(
    "kwargs", [{}, {"format": "csv"}, {"file_path": "out.csv"}, {"format": "json"}, {"format": "jsonl"}], ids=str
)
def test_pandas_download_reads_the_marks_of_a_missing_cell_as_pandas_does(monkeypatch, workdir, kwargs):  # noqa: F811
    """As in 0.9.0: read_csv takes them for missing cells, and read_json keeps them next to words."""
    types = {"text": DataTypeChoices.TEXT, "count": DataTypeChoices.INTEGER}
    dataset = _served(monkeypatch, types, [(text, "1") for text in LITERALS], [(None, "")])

    frame = dataset.download(load_to_pandas=True, **kwargs)

    kept = LITERALS if "json" in str(kwargs) else ["007", "plain"]
    assert frame["text"].dropna().tolist() == kept
    assert frame["text"].isna().tolist() == [text not in kept for text in LITERALS] + [True]
    # A typed column still reads "" as missing.
    assert frame["count"].isna().tolist() == [False] * len(LITERALS) + [True]


@pytest.mark.parametrize("mark", ["", "NaN", "N/A", "NA", "null", "None", None])
def test_numbers_with_missing_cells_load_as_numbers(monkeypatch, workdir, mark):  # noqa: F811
    served = {"score": DataTypeChoices.TEXT}, [("1",), ("0",)], [(mark,)]

    score = _served(monkeypatch, *served).download(load_to_pandas=True)["score"]
    assert score.mean() == 0.5 and score.isna().tolist() == [False, False, True]
    _served(monkeypatch, *served).download("out.json")
    assert [row["score"] for row in json.loads((workdir[0] / "out.json").read_text())] == ["1", "0", mark]


@pytest.mark.parametrize("fmt", ["csv", "json", "jsonl", "xlsx"])
def test_pandas_download_uses_nothing_that_pandas_will_remove(monkeypatch, workdir, fmt):  # noqa: F811
    """A program may turn warnings into errors, and an argument that pandas removes would end each download."""
    if fmt == "xlsx":
        pytest.importorskip("openpyxl")
    kinds = DataTypeChoices
    types = {
        "score": kinds.FLOAT, "whole": kinds.FLOAT, "timestamp": kinds.INTEGER, "text": kinds.TEXT, "digits": kinds.TEXT,
        "flag": kinds.BOOLEAN, "created_at": kinds.DATETIME, "tags": kinds.ARRAY,
    }
    rows = [
        ("0.12345678901234568", "1", "1767225600", "a", "7", "true", "2026-03-02T10:00:05", "[1]"),
        ("2.5", "2", "1767225601", None, "8", None, None, None),
    ]
    dataset = _served(monkeypatch, types, rows)
    where = {"file_path": "out.xlsx"} if fmt == "xlsx" else {"format": fmt}

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        frame = dataset.download(load_to_pandas=True, parse_json=True, **where)

    # Excel keeps 15 digits.
    assert frame["score"].tolist() == [0.1234567890123457 if fmt == "xlsx" else 0.12345678901234568, 2.5]
    assert frame["whole"].tolist() == [1, 2]
    for name, values in {"timestamp": [1767225600, 1767225601], "digits": [7, 8]}.items():
        assert (frame[name].dtype, frame[name].tolist()) == ("int64", values)
    assert frame["text"][0] == "a" and pd.isna(frame["text"][1])
    assert frame["flag"].dtype == "boolean" and bool(frame["flag"][0]) and frame["flag"][1] is pd.NA
    assert frame["created_at"][0] in (pd.Timestamp("2026-03-02T10:00:05"), "2026-03-02 10:00:05")
    assert frame["tags"].tolist() == [[1], None]


@pytest.mark.parametrize("fmt", ["csv", "json", "jsonl", "xlsx"])
@pytest.mark.parametrize("names", [("1", "1.0"), ("0.5", "0.50"), ("1", "01")], ids=str)
def test_names_that_are_the_same_number_keep_their_columns(monkeypatch, workdir, names, fmt):  # noqa: F811
    """read_json reads such names as one number, so the frame has two columns of one name."""
    if fmt == "xlsx":
        pytest.importorskip("openpyxl")
    types = dict(zip(names, (DataTypeChoices.INTEGER, DataTypeChoices.FLOAT)))

    frame = _served(monkeypatch, types, [("5", "0.5"), ("6", None)]).download(f"out.{fmt}", load_to_pandas=True)

    assert frame.shape == (2, 2)
    assert frame.iloc[:, 0].tolist() == [5, 6]
    assert frame.iloc[0, 1] == 0.5 and pd.isna(frame.iloc[1, 1])


@pytest.mark.parametrize("fmt", ["csv", "json", "jsonl", "xlsx"])
@pytest.mark.parametrize("parse_json", [False, True])
@pytest.mark.parametrize(
    "names",
    [
        ("2024-01-01", "2024-01-01 00:00", "2024-01-02", "2024-01-03"),
        ("2024-01", "2024-02", "2024-03", "2024-04"),
        ("2024-01", "2024-01-15", "2024", "2024-02"),
        ("1", "2", "3", "4"),
        ("1", "1.0", "01", "0.5"),
    ],
    ids=str,
)
def test_names_that_are_not_text_for_pandas_keep_their_columns(monkeypatch, workdir, names, parse_json, fmt):  # noqa: F811
    """read_json reads such names as numbers or dates: "1" is not found, and "2024-01" finds every day of the month."""
    if fmt == "xlsx":
        pytest.importorskip("openpyxl")
    kinds = DataTypeChoices
    types = dict(zip(names, (kinds.TEXT, kinds.BOOLEAN, kinds.DATETIME, kinds.ARRAY)))
    rows = [("007", "true", "2026-03-02T10:00:05", "[1]"), ("8", None, None, "[2]")]

    frame = _served(monkeypatch, types, rows).download(f"out.{fmt}", load_to_pandas=True, parse_json=parse_json)

    assert frame.shape == (2, 4)
    assert frame.iloc[:, 0].tolist() == ["007", "8"]
    assert frame.iloc[:, 1].dtype == "boolean" and bool(frame.iloc[0, 1]) and frame.iloc[1, 1] is pd.NA
    assert str(frame.iloc[0, 2]).replace("T", " ") == "2026-03-02 10:00:05" and pd.isna(frame.iloc[1, 2])
    parsed = parse_json or fmt.startswith("json")
    assert frame.iloc[:, 3].tolist() == ([[1], [2]] if parsed else ["[1]", "[2]"])
    # The names stay as pandas reads them.
    assert any(isinstance(name, str) for name in frame.columns) != fmt.startswith("json")


@pytest.mark.parametrize("fmt", ["csv", "json", "jsonl", "xlsx"])
@pytest.mark.parametrize("parse_json", [False, True])
@pytest.mark.parametrize("filled", [(0,), (1,), (3,), (0, 3), ()], ids=str)
def test_empty_rows_stay_in_the_frame(monkeypatch, workdir, filled, parse_json, fmt):  # noqa: F811
    """read_excel leaves out the empty rows at the end of a sheet."""
    if fmt == "xlsx":
        pytest.importorskip("openpyxl")
    kinds = DataTypeChoices
    types = {"text": kinds.TEXT, "count": kinds.INTEGER, "tags": kinds.ARRAY, "meta": kinds.JSON}
    rows = [("007", "5", "[1]", '{"a": 1}') if i in filled else (None,) * 4 for i in range(4)]

    frame = _served(monkeypatch, types, rows).download(f"out.{fmt}", load_to_pandas=True, parse_json=parse_json)

    assert list(frame.columns) == list(types) and frame.index.tolist() == [0, 1, 2, 3]
    for name in types:
        assert frame[name].notna().tolist() == [i in filled for i in range(4)]
    assert frame["text"].dropna().tolist() == ["007"] * len(filled)
    assert frame["count"].dropna().tolist() == [5] * len(filled)
    if parse_json:
        assert frame["tags"].tolist() == [[1] if i in filled else None for i in range(4)]
        assert frame["meta"].tolist() == [{"a": 1} if i in filled else None for i in range(4)]


def test_text_columns_that_lost_nothing_load_as_before(monkeypatch, workdir):  # noqa: F811
    types = {"numbers": DataTypeChoices.TEXT, "gaps": DataTypeChoices.TEXT}
    frame = _served(monkeypatch, types, [("1", "2"), ("3", None)]).download(load_to_pandas=True)

    assert frame["numbers"].tolist() == [1, 3]
    assert frame["gaps"][0] == 2 and pd.isna(frame["gaps"][1])


# ----------------------------------------------------------------- Excel

EXCEL_TYPES = {
    "text": DataTypeChoices.TEXT,
    "meta": DataTypeChoices.JSON,
    "tags": DataTypeChoices.ARRAY,
    "score": DataTypeChoices.FLOAT,
}
FORMULAS = ["=1+1", '=HYPERLINK("http://x.test","y")', "+1+1", "-1+1", "@SUM(A1)", "#REF!", "plain"]
META = {"a": 1, "s": "it's \"é\" 🚀", "n": [None, True]}


def _excel_page():
    return [(text, json.dumps(META), '["it\'s", 1]', "0.5") for text in FORMULAS]


@pytest.mark.parametrize("through", ["download", "table"])
def test_excel_stores_formula_like_text_as_text_and_structures_as_json(monkeypatch, workdir, through):  # noqa: F811
    openpyxl = pytest.importorskip("openpyxl")
    work, _ = workdir
    target = work / "out.xlsx"
    if through == "download":
        _served(monkeypatch, EXCEL_TYPES, _excel_page()[:3], _excel_page()[3:]).download(str(target))
    else:
        _pages(EXCEL_TYPES, _excel_page())[0].to_file(str(target))

    for data_only in (True, False):
        sheet = openpyxl.load_workbook(target, data_only=data_only).active
        cells = [row[0] for row in sheet.iter_rows(min_row=2)]
        assert [cell.value for cell in cells] == FORMULAS
        assert {cell.data_type for cell in cells} == {"s"}
    frame = pd.read_excel(target, keep_default_na=False)
    assert frame["text"].tolist() == FORMULAS
    assert [json.loads(cell) for cell in frame["meta"]] == [META] * len(FORMULAS)
    assert [json.loads(cell) for cell in frame["tags"]] == [["it's", 1]] * len(FORMULAS)
    assert "🚀" in frame["meta"][0]
    assert frame["score"].tolist() == [0.5] * len(FORMULAS)


def test_excel_stores_a_formula_like_column_name_as_text(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    target = tmp_path / "out.xlsx"
    _write_excel(pd.DataFrame({"=1+1": ["x"]}), str(target))

    header = openpyxl.load_workbook(target).active["A1"]
    assert (header.value, header.data_type) == ("=1+1", "s")


def test_excel_with_xlsxwriter_stores_formula_like_text_as_text(tmp_path):
    pytest.importorskip("xlsxwriter")
    openpyxl = pytest.importorskip("openpyxl")
    target = tmp_path / "out.xlsx"
    _write_excel(pd.DataFrame({"text": ["=1+1"]}), str(target))

    cell = openpyxl.load_workbook(target).active["A2"]
    assert (cell.value, cell.data_type) == ("=1+1", "s")


def test_excel_of_a_dataset_without_columns(tmp_path):
    pytest.importorskip("openpyxl")
    target = tmp_path / "out.xlsx"
    _write_excel(pd.DataFrame(), str(target))

    assert pd.read_excel(target).empty


@pytest.mark.parametrize("through", ["download", "table"])
def test_excel_writes_tz_aware_datetimes_converted_to_utc_naive(monkeypatch, workdir, through):  # noqa: F811
    pytest.importorskip("openpyxl")
    work, _ = workdir
    target = work / "tz.xlsx"
    types = {
        "when": DataTypeChoices.DATETIME,
        "text": DataTypeChoices.TEXT,
        "meta": DataTypeChoices.JSON,
    }
    rows = [
        ("2026-03-01T10:11:12+00:00", "=1+1", '{"k": 1}'),
        ("2026-03-01T15:41:12+05:30", "plain", '{"k": 2}'),
        ("", "empty-dt", "{}"),
    ]
    if through == "download":
        _served(monkeypatch, types, rows).download(str(target))
    else:
        _pages(types, rows)[0].to_file(str(target))

    frame = pd.read_excel(target, keep_default_na=False)
    assert len(frame) == 3
    assert pd.Timestamp(frame["when"][0]) == pd.Timestamp("2026-03-01 10:11:12")
    assert pd.Timestamp(frame["when"][1]) == pd.Timestamp("2026-03-01 10:11:12")
    assert frame["when"][2] == "" or pd.isna(frame["when"][2])
    assert frame["text"][0] == "=1+1"
    assert json.loads(frame["meta"][0]) == {"k": 1}
