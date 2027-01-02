"""``Dataset.download`` returns the rows of the dataset it was called on, and no
rows left in the working directory by an earlier download.
"""

import os
import json
import tempfile
import uuid

import pandas as pd
import pytest
import fi.datasets.dataset as dataset_module
from fi.datasets.dataset import Dataset
from fi.datasets.types import (
    Cell,
    Column,
    DatasetConfig,
    DatasetTable,
    DataTypeChoices,
    Row,
)
from fi.utils.errors import DatasetError
from fi.utils.types import ModelTypes

ID_A = uuid.UUID("aaaaaaaa-1111-1111-1111-111111111111")
ID_B = uuid.UUID("bbbbbbbb-2222-2222-2222-222222222222")


def _dataset(dataset_id, key):
    return Dataset(
        dataset_config=DatasetConfig(
            id=dataset_id, name="reviews", model_type=ModelTypes.GENERATIVE_LLM
        ),
        fi_api_key=f"key-{key}",
        fi_secret_key=f"secret-{key}",
        fi_base_url="http://api.test",
    )


def _page(dataset_id, markers, total_pages=1):
    column = Column(name="marker", data_type=DataTypeChoices.TEXT)
    rows = [
        Row(cells=[Cell(column_id=column.id, column_name="marker", value=marker)])
        for marker in markers
    ]
    return DatasetTable(
        id=dataset_id,
        columns=[column],
        rows=rows,
        metadata={"total_pages": total_pages},
    )


def _serve(monkeypatch, dataset, pages):
    """Answer the table requests of ``dataset`` with ``pages``, in order."""
    queue = list(pages)

    def request_with_retry(config, response_handler, max_retries=3):
        assert str(dataset.dataset_config.id) in config.url
        return queue.pop(0)

    monkeypatch.setattr(dataset, "request_with_retry", request_with_retry)
    return queue


@pytest.fixture
def workdir(monkeypatch, tmp_path):
    """One shared working directory, with temporary files kept apart from it."""
    work = tmp_path / "work"
    scratch = tmp_path / "scratch"
    work.mkdir()
    scratch.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    return work, scratch


def test_each_client_gets_only_its_own_rows_in_one_directory(monkeypatch, workdir):
    work, scratch = workdir
    first = _dataset(ID_A, "a")
    second = _dataset(ID_B, "b")
    _serve(monkeypatch, first, [_page(ID_A, ["only-A"])])
    remaining = _serve(
        monkeypatch, second, [_page(ID_B, ["only-B"]), _page(ID_B, ["only-B"])]
    )

    frame_a = first.download(load_to_pandas=True)
    frame_b = second.download(load_to_pandas=True)
    frame_b_again = second.download(load_to_pandas=True)

    assert frame_a["marker"].tolist() == ["only-A"]
    assert frame_b["marker"].tolist() == ["only-B"]
    assert frame_b_again["marker"].tolist() == ["only-B"]
    assert len(frame_b_again) == 1
    assert remaining == []
    assert list(work.iterdir()) == []
    assert list(scratch.iterdir()) == []


def test_pandas_download_ignores_a_file_with_the_default_name(monkeypatch, workdir):
    work, _ = workdir
    leftover = work / "reviews.csv"
    leftover.write_text("marker\nonly-A\n")
    dataset = _dataset(ID_B, "b")
    _serve(monkeypatch, dataset, [_page(ID_B, ["only-B"])])

    frame = dataset.download(load_to_pandas=True)

    assert frame["marker"].tolist() == ["only-B"]
    assert leftover.read_text() == "marker\nonly-A\n"


def test_download_to_a_named_file_replaces_its_contents(monkeypatch, workdir):
    work, _ = workdir
    target = work / "out.csv"
    target.write_text("marker\nold-row\n")
    dataset = _dataset(ID_B, "b")
    _serve(monkeypatch, dataset, [_page(ID_B, ["only-B"])])

    frame = dataset.download(file_path=str(target), load_to_pandas=True)

    assert frame["marker"].tolist() == ["only-B"]
    assert pd.read_csv(target)["marker"].tolist() == ["only-B"]


def test_download_to_the_default_file_twice_keeps_one_copy(monkeypatch, workdir):
    work, _ = workdir
    dataset = _dataset(ID_B, "b")
    _serve(monkeypatch, dataset, [_page(ID_B, ["only-B"]), _page(ID_B, ["only-B"])])

    dataset.download()
    result = dataset.download()

    assert result is dataset
    assert dataset.file_path == "reviews.csv"
    assert pd.read_csv(work / "reviews.csv")["marker"].tolist() == ["only-B"]


def test_later_pages_add_rows_without_a_second_header(monkeypatch, workdir):
    dataset = _dataset(ID_A, "a")
    _serve(
        monkeypatch,
        dataset,
        [
            _page(ID_A, ["row-1", "row-2"], total_pages=2),
            _page(ID_A, ["row-3"], total_pages=2),
        ],
    )

    frame = dataset.download(load_to_pandas=True)

    assert frame["marker"].tolist() == ["row-1", "row-2", "row-3"]


def test_download_reads_every_page_of_a_dataset_with_more_than_ten_thousand_pages(
    monkeypatch, workdir
):
    work, _ = workdir
    total_pages = 10_002
    dataset = _dataset(ID_A, "a")
    page = _page(ID_A, ["row"], total_pages=total_pages)
    remaining = _serve(monkeypatch, dataset, [page] * total_pages)

    dataset.download(file_path=str(work / "out.jsonl"))

    assert remaining == []
    assert len((work / "out.jsonl").read_text().splitlines()) == total_pages


def _two_pages(dataset_id):
    return [
        _page(dataset_id, ["row-1", "row-2"], total_pages=2),
        _page(dataset_id, ["row-3"], total_pages=2),
    ]


def test_excel_download_of_two_pages_keeps_every_row(monkeypatch, workdir):
    """DataFrame.to_excel cannot append: the pages are collected and the workbook is written once,
    never read back. The Excel engine is replaced by an in-memory one, so the test needs no openpyxl."""
    work, _ = workdir
    target = work / "out.xlsx"
    target.write_text("an older file")
    written = []

    def to_excel(frame, path, index=True, **kwargs):
        assert index is False and kwargs == {}
        written.append(frame.reset_index(drop=True).copy())
        with open(path, "w") as handle:
            handle.write("xlsx")

    def read_excel(path, **kwargs):
        raise AssertionError("a download must not read the workbook back")

    monkeypatch.setattr(pd.DataFrame, "to_excel", to_excel)
    monkeypatch.setattr(pd, "read_excel", read_excel)
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _two_pages(ID_A))

    dataset.download(file_path=str(target))

    assert len(written) == 1
    assert written[0]["marker"].tolist() == ["row-1", "row-2", "row-3"]
    assert target.read_text() == "xlsx"


def test_excel_download_of_two_pages_with_openpyxl(monkeypatch, workdir):
    pytest.importorskip("openpyxl")
    work, _ = workdir
    target = work / "out.xlsx"
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _two_pages(ID_A))

    dataset.download(file_path=str(target))

    assert pd.read_excel(target)["marker"].tolist() == ["row-1", "row-2", "row-3"]


def test_json_download_of_two_pages_loads_one_row_per_record(monkeypatch, workdir):
    work, _ = workdir
    target = work / "out.json"
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _two_pages(ID_A))

    frame = dataset.download(file_path=str(target), load_to_pandas=True)

    assert frame["marker"].tolist() == ["row-1", "row-2", "row-3"]
    assert frame.shape == (3, 1)


def test_download_serializes_structured_cells_as_json_in_csv(monkeypatch, workdir):
    work, _ = workdir
    target = work / "structured.csv"
    column = Column(name="payload", data_type=DataTypeChoices.JSON)
    page = DatasetTable(
        id=ID_A,
        columns=[column],
        rows=[Row(cells=[Cell(column_id=column.id, column_name=column.name, value={"x": [1]})])],
        metadata={"total_pages": 1},
    )
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, [page])
    dataset.download(file_path=str(target))

    assert json.loads(pd.read_csv(target).iloc[0, 0]) == {"x": [1]}
    assert "{'x': [1]}" not in target.read_text()


@pytest.mark.parametrize("fmt", ["json", "jsonl"])
def test_download_format_writes_requested_json_encoding(monkeypatch, workdir, fmt):
    work, _ = workdir
    target = work / f"structured.{fmt}"
    column = Column(name="payload", data_type=DataTypeChoices.JSON)
    page = DatasetTable(
        id=ID_A,
        columns=[column],
        rows=[Row(cells=[Cell(column_id=column.id, column_name=column.name, value={"x": [1]})])],
        metadata={"total_pages": 1},
    )
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, [page])

    dataset.download(file_path=str(target), format=fmt)
    if fmt == "json":
        payload = json.loads(target.read_text())
        assert payload == [{"payload": {"x": [1]}}]
    else:
        assert [json.loads(line) for line in target.read_text().splitlines()] == [{"payload": {"x": [1]}}]


def test_download_format_without_path_uses_requested_extension(monkeypatch, workdir):
    work, _ = workdir
    column = Column(name="payload", data_type=DataTypeChoices.TEXT)
    page = DatasetTable(
        id=ID_A,
        columns=[column],
        rows=[Row(cells=[Cell(column_id=column.id, column_name=column.name, value="ok")])],
        metadata={"total_pages": 1},
    )
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, [page])

    dataset.download(format="json")
    assert (work / "reviews.json").exists()


@pytest.mark.parametrize("fmt", ["json", "jsonl"])
def test_download_parses_json_and_array_cells_with_apostrophes_cleanly(monkeypatch, workdir, fmt):
    work, _ = workdir
    target = work / f"apostrophes.{fmt}"
    json_col = Column(name="meta", data_type=DataTypeChoices.JSON)
    arr_col = Column(name="tags", data_type=DataTypeChoices.ARRAY)
    legacy_col = Column(name="legacy", data_type=DataTypeChoices.JSON)
    page = DatasetTable(
        id=ID_A,
        columns=[json_col, arr_col, legacy_col],
        rows=[
            Row(
                cells=[
                    Cell(
                        column_id=json_col.id,
                        column_name="meta",
                        value='{"note": "it\'s working", "nested": {"ok": true}}',
                    ),
                    Cell(
                        column_id=arr_col.id,
                        column_name="tags",
                        value='["it\'s", "don\'t break"]',
                    ),
                    Cell(
                        column_id=legacy_col.id,
                        column_name="legacy",
                        value="{'single': \"it's still ok\"}",
                    ),
                ]
            )
        ],
        metadata={"total_pages": 1},
    )
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, [page])

    dataset.download(file_path=str(target), format=fmt)
    expected = [
        {
            "meta": {"note": "it's working", "nested": {"ok": True}},
            "tags": ["it's", "don't break"],
            "legacy": {"single": "it's still ok"},
        }
    ]
    if fmt == "json":
        assert json.loads(target.read_text()) == expected
    else:
        assert [json.loads(line) for line in target.read_text().splitlines()] == expected


def _structured_pages():
    """Two pages with JSON, array, text and datetime columns, as the server sends them (JSON text)."""
    columns = [
        Column(name="meta", data_type=DataTypeChoices.JSON),
        Column(name="tags", data_type=DataTypeChoices.ARRAY),
        Column(name="text", data_type=DataTypeChoices.TEXT),
        Column(name="created_at", data_type=DataTypeChoices.DATETIME),
    ]
    pages = [
        [('{"note": "it\'s ok", "nested": {"n": [1]}}', '["it\'s", "fine"]', '{"a": 1}', "2026-01-02T03:04:05")],
        [(None, "[]", "it's", None), ('"5"', None, "plain", None)],
    ]
    return [
        DatasetTable(
            id=ID_A,
            columns=order,
            rows=[
                Row(cells=[Cell(column_id=c.id, column_name=c.name, value=v) for c, v in zip(columns, row)])
                for row in rows
            ],
            metadata={"total_pages": len(pages)},
        )
        # The second page lists its columns in another order.
        for rows, order in zip(pages, [columns, columns[::-1]])
    ]


@pytest.mark.parametrize("kwargs", [{}, {"file_path": "out.csv"}], ids=["frame", "path"])
def test_default_pandas_download_returns_json_and_array_cells_as_text(monkeypatch, workdir, kwargs):
    """The text of 0.9.0, which code reads with ast.literal_eval. A cell with an apostrophe is the stored text."""
    dataset = _dataset(ID_A, "a")
    columns = [Column(name="meta", data_type=DataTypeChoices.JSON), Column(name="tags", data_type=DataTypeChoices.ARRAY)]
    rows = [('{"a": [1], "b": null}', '["x", "y"]'), (None, None), ('{"note": "it\'s ok"}', "[]")]
    _serve(monkeypatch, dataset, [DatasetTable(
        id=ID_A, columns=columns, metadata={"total_pages": 1},
        rows=[Row(cells=[Cell(column_id=c.id, value=v) for c, v in zip(columns, row)]) for row in rows],
    )])

    frame = dataset.download(load_to_pandas=True, **kwargs)

    assert frame["meta"].tolist()[::2] == ["{'a': [1], 'b': None}", '{"note": "it\'s ok"}']
    assert frame["tags"].tolist()[::2] == ["['x', 'y']", "[]"]
    assert frame.isna().sum().tolist() == [1, 1] and isinstance(frame["meta"][1], float)


def test_pandas_download_with_parse_json_returns_objects(monkeypatch, workdir):
    work, scratch = workdir
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _structured_pages())

    frame = dataset.download(load_to_pandas=True, parse_json=True)

    assert list(frame.columns) == ["meta", "tags", "text", "created_at"]
    assert frame["meta"].tolist() == [{"note": "it's ok", "nested": {"n": [1]}}, None, "5"]
    assert frame["tags"].tolist() == [["it's", "fine"], [], None]
    # Other columns load as before: JSON-looking text stays text, and datetimes do not fail.
    assert frame["text"].tolist() == ['{"a": 1}', "it's", "plain"]
    assert frame["created_at"][0] == "2026-01-02 03:04:05"
    assert list(work.iterdir()) == []
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("kwargs", [{"format": "csv"}, {"file_path": "out.csv"}], ids=["format", "path"])
def test_a_csv_file_holds_json_text(monkeypatch, workdir, kwargs):
    work, _ = workdir
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _structured_pages())

    frames = [dataset.download(load_to_pandas=True, **kwargs)]
    if "file_path" in kwargs:
        frames = [pd.read_csv(work / "out.csv")]

    for frame in frames:
        assert isinstance(frame["meta"][0], str) and isinstance(frame["tags"][0], str)
        assert json.loads(frame["meta"][0]) == {"note": "it's ok", "nested": {"n": [1]}}
        assert json.loads(frame["tags"][0]) == ["it's", "fine"]


@pytest.mark.parametrize("names", [["meta", "tags"], []], ids=["columns", "no-columns"])
def test_default_pandas_download_of_an_empty_dataset(monkeypatch, workdir, names):
    types = {"meta": DataTypeChoices.JSON, "tags": DataTypeChoices.ARRAY}
    page = DatasetTable(
        id=ID_A,
        columns=[Column(name=name, data_type=types[name]) for name in names],
        rows=[],
        metadata={"total_pages": 0},
    )
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, [page])

    frame = dataset.download(load_to_pandas=True)

    assert len(frame) == 0
    assert list(frame.columns) == names


# ----------------------------------------------------------------- missing cells


def _sparse_table(total=100, filled=2):
    """A dataset while a run-prompt column fills up: only the first rows have its cell."""
    columns = [Column(name=n, data_type=DataTypeChoices.TEXT) for n in ("question", "answer", "llm_out")]
    return DatasetTable(
        id=ID_A,
        columns=columns,
        rows=[
            Row(
                cells=[
                    Cell(column_id=c.id, column_name=c.name, value=f"{c.name}-{i}")
                    for c in (columns if i < filled else columns[:2])
                ]
            )
            for i in range(total)
        ],
        metadata={"total_pages": 1},
    )


def test_to_df_gives_every_row_a_value_in_a_partly_filled_column():
    frame = _sparse_table().to_df()

    assert frame.shape == (100, 3)
    assert frame["question"].tolist() == [f"question-{i}" for i in range(100)]
    assert frame["llm_out"].tolist() == ["llm_out-0", "llm_out-1"] + [None] * 98


def test_to_df_keeps_values_on_their_row_when_the_gap_is_in_the_middle():
    a, b = (Column(name=n, data_type=DataTypeChoices.INTEGER) for n in "ab")
    rows = [
        Row(cells=[Cell(column_id=c.id, value=v) for c, v in cells])
        for cells in ([(a, 1)], [(b, 20), (a, 2)], [(b, 30)])
    ]
    frame = DatasetTable(id=ID_A, columns=[a, b], rows=rows).to_df()

    assert frame["a"].tolist() == [1, 2, None]
    assert frame["b"].tolist() == [None, 20, 30]


def test_to_df_names_the_column_a_cell_refers_to_when_it_is_unknown():
    column = Column(name="a", data_type=DataTypeChoices.TEXT)
    table = DatasetTable(id=ID_A, columns=[column], rows=[Row(cells=[Cell(column_id=ID_B, value="x")])])

    with pytest.raises(ValueError, match=f"Column not found for cell {ID_B}"):
        table.to_df()


def test_to_df_refuses_two_columns_with_one_name():
    columns = [Column(name="a", data_type=DataTypeChoices.TEXT) for _ in range(2)]
    row = Row(cells=[Cell(column_id=c.id, value="x") for c in columns])

    with pytest.raises(ValueError, match="more than one column with the same name"):
        DatasetTable(id=ID_A, columns=columns, rows=[row]).to_df()


@pytest.mark.parametrize("extension", ["csv", "json", "jsonl", "xlsx"])
def test_partly_filled_column_downloads_to_every_file_type(monkeypatch, workdir, extension):
    if extension == "xlsx":
        pytest.importorskip("openpyxl")
    work, _ = workdir
    target = work / f"sparse.{extension}"
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, [_sparse_table()])

    dataset.download(file_path=str(target))

    read = {
        "csv": pd.read_csv,
        "json": pd.read_json,
        "jsonl": lambda path: pd.read_json(path, lines=True),
        "xlsx": pd.read_excel,
    }[extension]
    frame = read(target)
    assert len(frame) == 100
    assert frame["llm_out"].dropna().tolist() == ["llm_out-0", "llm_out-1"]


_MISSING_TYPES = {
    "text": DataTypeChoices.TEXT,
    "count": DataTypeChoices.INTEGER,
    "score": DataTypeChoices.FLOAT,
    "ok": DataTypeChoices.BOOLEAN,
    "at": DataTypeChoices.DATETIME,
    "meta": DataTypeChoices.JSON,
    "tags": DataTypeChoices.ARRAY,
}


def _missing_pages(*names):
    """Two pages of text cells, as the server sends them: ``""`` or ``None`` for an unset cell."""
    names = names or tuple(_MISSING_TYPES)
    columns = [Column(name=n, data_type=_MISSING_TYPES[n]) for n in names]
    full = {
        "text": "it's",
        "count": "42",
        "score": "0.5",
        "ok": "true",
        "at": "2026-01-02T03:04:05",
        "meta": '{"note": "it\'s ok"}',
        "tags": '["it\'s", "fine"]',
    }
    pages = [
        [full, {**dict.fromkeys(full, ""), "text": "empty"}],
        [{**full, "ok": "false"}, {**dict.fromkeys(full), "text": "unset"}],
    ]
    return [
        DatasetTable(
            id=ID_A,
            columns=columns,
            rows=[
                Row(cells=[Cell(column_id=c.id, column_name=c.name, value=row[c.name]) for c in columns])
                for row in rows
            ],
            metadata={"total_pages": len(pages)},
        )
        for rows in pages
    ]


def test_to_df_reads_empty_cells_as_missing():
    frame = _missing_pages()[0].to_df()

    assert frame["ok"].dtype == "boolean"
    assert frame["ok"][0] == True  # noqa: E712
    assert frame["ok"][1] is pd.NA
    assert frame["count"].tolist() == [42, None]
    assert frame["score"][0] == 0.5 and pd.isna(frame["score"][1])
    assert frame["at"][0] == pd.Timestamp("2026-01-02T03:04:05") and frame["at"][1] is pd.NaT
    assert frame["meta"].tolist() == [{"note": "it's ok"}, None]
    assert frame["tags"].tolist() == [["it's", "fine"], None]


def test_to_df_keeps_empty_text():
    column = Column(name="text", data_type=DataTypeChoices.TEXT)
    rows = [Row(cells=[Cell(column_id=column.id, value=v)]) for v in ("", "x")]

    assert DatasetTable(id=ID_A, columns=[column], rows=rows).to_df()["text"].tolist() == ["", "x"]


def _assert_missing_booleans(cells):
    assert cells.isna().tolist() == [False, True, False, True]
    assert cells.dtype == "boolean"
    assert cells.dropna().tolist() == [True, False]


def test_default_pandas_download_keeps_missing_cells_missing(monkeypatch, workdir):
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _missing_pages())

    frame = dataset.download(load_to_pandas=True, parse_json=True)

    assert frame["text"].tolist() == ["it's", "empty", "it's", "unset"]
    _assert_missing_booleans(frame["ok"])
    for name, value in (("count", 42), ("score", 0.5)):
        assert frame[name].isna().tolist() == [False, True, False, True]
        assert frame[name].dropna().tolist() == [value, value]
    assert frame["at"].isna().tolist() == [False, True, False, True]
    assert frame["meta"].tolist() == [{"note": "it's ok"}, None, {"note": "it's ok"}, None]
    assert frame["tags"].tolist() == [["it's", "fine"], None, ["it's", "fine"], None]


@pytest.mark.parametrize("fmt", ["json", "jsonl"])
def test_json_pandas_download_keeps_missing_cells_missing(monkeypatch, workdir, fmt):
    work, _ = workdir
    target = work / f"out.{fmt}"
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _missing_pages("text", "count", "score", "ok", "meta", "tags"))

    frame = dataset.download(file_path=str(target), format=fmt, load_to_pandas=True)

    # pandas reads [true, null, false, null] as [1.0, nan, 0.0, nan].
    _assert_missing_booleans(frame["ok"])
    assert frame["meta"].tolist() == [{"note": "it's ok"}, None, {"note": "it's ok"}, None]
    assert frame["tags"].tolist() == [["it's", "fine"], None, ["it's", "fine"], None]

    def no_constants(name):
        raise AssertionError(f"{name} is not JSON")

    text = target.read_text()
    records = [
        json.loads(line, parse_constant=no_constants)
        for line in (text.splitlines() if fmt == "jsonl" else [text])
    ]
    records = records if fmt == "jsonl" else records[0]
    missing = {"count": None, "score": None, "ok": None, "meta": None, "tags": None}
    assert records[1] == {"text": "empty", **missing}
    assert records[3] == {"text": "unset", **missing}
    assert [records[0]["ok"], records[2]["ok"]] == [True, False]


@pytest.mark.parametrize("extension", ["json", "jsonl"])
def test_table_json_files_write_missing_cells_as_null(tmp_path, extension):
    target = tmp_path / f"table.{extension}"
    _missing_pages("ok", "score", "text")[0].to_file(str(target))

    text = target.read_text()
    records = json.loads(text) if extension == "json" else [json.loads(x) for x in text.splitlines()]
    assert records == [
        {"ok": True, "score": 0.5, "text": "it's"},
        {"ok": None, "score": None, "text": "empty"},
    ]


@pytest.mark.parametrize("kwargs", [{"parse_json": True}, {"format": "csv"}, {"format": "json"}, {"format": "jsonl"}])
def test_pandas_download_of_columns_with_no_value_at_all(monkeypatch, workdir, kwargs):
    columns = [Column(name=n, data_type=_MISSING_TYPES[n]) for n in ("text", "ok", "meta", "tags")]
    page = DatasetTable(
        id=ID_A,
        columns=columns,
        rows=[Row(cells=[Cell(column_id=c.id, value="x" if c.name == "text" else "") for c in columns])],
        metadata={"total_pages": 1},
    )
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, [page])

    frame = dataset.download(load_to_pandas=True, **kwargs)

    assert frame["ok"].tolist() == [pd.NA]
    assert frame["meta"].tolist() == [None]
    assert frame["tags"].tolist() == [None]


def test_pandas_download_keeps_plain_bool_for_a_complete_column(monkeypatch, workdir):
    column = Column(name="ok", data_type=DataTypeChoices.BOOLEAN)
    rows = [Row(cells=[Cell(column_id=column.id, value=v)]) for v in ("true", "false", "Passed", True)]
    page = DatasetTable(id=ID_A, columns=[column], rows=rows, metadata={"total_pages": 1})
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, [page])

    frame = dataset.download(load_to_pandas=True)

    assert frame["ok"].dtype == bool
    assert frame["ok"].tolist() == [True, False, True, True]


def test_csv_download_does_not_write_integers_as_floats_next_to_a_missing_cell(monkeypatch, workdir):
    work, _ = workdir
    target = work / "out.csv"
    text, count = _MISSING_TYPES["text"], _MISSING_TYPES["count"]
    columns = [Column(name="text", data_type=text), Column(name="count", data_type=count)]
    rows = [
        Row(cells=[Cell(column_id=c.id, value=v) for c, v in zip(columns, row)])
        for row in (("a", 42), ("b", ""))
    ]
    page = DatasetTable(id=ID_A, columns=columns, rows=rows, metadata={"total_pages": 1})
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, [page])

    dataset.download(file_path=str(target))

    assert target.read_text().splitlines() == ["text,count", "a,42", "b,"]


# ----------------------------------------------------------------- staged writes


def _table(dataset_id, columns, rows, total_pages=1):
    """A page whose columns come in the order given; ``rows`` are tuples in that order."""
    defined = [Column(name=name, data_type=DataTypeChoices.TEXT) for name in columns]
    return DatasetTable(
        id=dataset_id,
        columns=defined,
        rows=[
            Row(cells=[Cell(column_id=c.id, column_name=c.name, value=v) for c, v in zip(defined, row)])
            for row in rows
        ],
        metadata={"total_pages": total_pages},
    )


def _serve_then_fail(monkeypatch, dataset, pages, error):
    """Serve ``pages``, then raise ``error`` on the next request."""
    queue = list(pages)

    def request_with_retry(config, response_handler, max_retries=3):
        if not queue:
            raise error
        return queue.pop(0)

    monkeypatch.setattr(dataset, "request_with_retry", request_with_retry)


@pytest.mark.parametrize("name", ["out.csv", "out.json", "out.xlsx"])
@pytest.mark.parametrize("error", [ConnectionError("connection dropped"), KeyboardInterrupt()], ids=["network", "interrupt"])
def test_a_failed_download_leaves_the_old_file_byte_identical(monkeypatch, workdir, name, error):
    """(a) A failure after page 1 never opens the target, and (c) the staged file is gone."""
    work, scratch = workdir
    target = work / name
    old = b"the previous download\n\x00\xff"
    target.write_bytes(old)
    dataset = _dataset(ID_A, "a")
    _serve_then_fail(monkeypatch, dataset, [_page(ID_A, ["row-1"], total_pages=3)], error)

    with pytest.raises(type(error)):
        dataset.download(file_path=str(target))

    assert target.read_bytes() == old
    assert sorted(path.name for path in work.iterdir()) == [name]
    assert list(scratch.iterdir()) == []


def test_a_failed_first_download_creates_no_file(monkeypatch, workdir):
    work, scratch = workdir
    dataset = _dataset(ID_A, "a")
    _serve_then_fail(monkeypatch, dataset, [_page(ID_A, ["row-1"], total_pages=2)], ConnectionError("dropped"))

    with pytest.raises(ConnectionError):
        dataset.download(file_path=str(work / "out.csv"))

    assert list(work.iterdir()) == []
    assert list(scratch.iterdir()) == []


def test_a_serialisation_failure_leaves_the_old_file_byte_identical(monkeypatch, workdir):
    """(b) The JSON is written to the staged file; a failure there never opens the target."""
    work, scratch = workdir
    target = work / "out.json"
    old = b'[{"marker": "old-row"}]'
    target.write_bytes(old)
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _two_pages(ID_A))

    def dump(*args, **kwargs):
        raise TypeError("Object of type Timestamp is not JSON serializable")

    monkeypatch.setattr(dataset_module.json, "dump", dump)

    with pytest.raises(TypeError, match="not JSON serializable"):
        dataset.download(file_path=str(target))

    monkeypatch.undo()
    assert target.read_bytes() == old
    assert list(scratch.iterdir()) == []


def test_the_staged_file_is_private_and_removed_after_success(monkeypatch, workdir):
    """(c) The staged file is a 0600 temporary file in the temp directory, gone once the download returns."""
    work, scratch = workdir
    target = work / "out.csv"
    seen = []
    real_copy = dataset_module.shutil.copyfileobj

    def copyfileobj(source, destination, *args, **kwargs):
        seen.append((os.path.dirname(source.name), os.stat(source.name).st_mode & 0o777))
        return real_copy(source, destination, *args, **kwargs)

    monkeypatch.setattr(dataset_module.shutil, "copyfileobj", copyfileobj)
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _two_pages(ID_A))

    dataset.download(file_path=str(target))

    assert pd.read_csv(target)["marker"].tolist() == ["row-1", "row-2", "row-3"]
    assert [directory for directory, _ in seen] == [str(scratch)]
    if os.name != "nt":
        assert [mode for _, mode in seen] == [0o600]
    assert list(scratch.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_a_symlinked_target_is_written_through_and_the_link_survives(monkeypatch, workdir):
    """(d) The bytes go into the file the link points to, in place: same inode, link kept."""
    work, _ = workdir
    real = work / "export.csv"
    real.write_text("marker\nold-row\n")
    inode = real.stat().st_ino
    link = work / "latest.csv"
    link.symlink_to(real.name)
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _two_pages(ID_A))

    dataset.download(file_path=str(link))

    assert link.is_symlink()
    assert real.stat().st_ino == inode
    assert pd.read_csv(real)["marker"].tolist() == ["row-1", "row-2", "row-3"]


def test_csv_pages_with_columns_in_another_order_stay_aligned(monkeypatch, workdir):
    work, _ = workdir
    target = work / "out.csv"
    dataset = _dataset(ID_A, "a")
    _serve(
        monkeypatch,
        dataset,
        [
            _table(ID_A, ["question", "answer"], [("q1", "a1")], total_pages=2),
            _table(ID_A, ["answer", "question"], [("a2", "q2")], total_pages=2),
        ],
    )

    dataset.download(file_path=str(target))

    frame = pd.read_csv(target)
    assert list(frame.columns) == ["question", "answer"]
    assert frame.values.tolist() == [["q1", "a1"], ["q2", "a2"]]


def test_a_page_with_other_columns_raises_and_keeps_the_old_file(monkeypatch, workdir):
    """(e) A different column set stops the download with a DatasetError naming the page."""
    work, scratch = workdir
    target = work / "out.csv"
    target.write_text("marker\nold-row\n")
    dataset = _dataset(ID_A, "a")
    _serve(
        monkeypatch,
        dataset,
        [
            _table(ID_A, ["question"], [("q1",)], total_pages=2),
            _table(ID_A, ["answer"], [("a2",)], total_pages=2),
        ],
    )

    with pytest.raises(DatasetError, match="Page 2 of the dataset has different columns"):
        dataset.download(file_path=str(target))

    assert target.read_text() == "marker\nold-row\n"
    assert list(scratch.iterdir()) == []


def test_a_file_named_only_by_its_extension_still_downloads(monkeypatch, workdir):
    """The format is chosen by the end of the path, as DatasetTable.to_file chooses it."""
    work, _ = workdir
    target = work / ".csv"
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _two_pages(ID_A))

    dataset.download(file_path=str(target))

    assert pd.read_csv(target)["marker"].tolist() == ["row-1", "row-2", "row-3"]
