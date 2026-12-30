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


def test_default_pandas_download_returns_json_and_array_cells_as_objects(monkeypatch, workdir):
    work, scratch = workdir
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _structured_pages())

    frame = dataset.download(load_to_pandas=True)

    assert list(frame.columns) == ["meta", "tags", "text", "created_at"]
    assert frame["meta"].tolist() == [{"note": "it's ok", "nested": {"n": [1]}}, None, "5"]
    assert frame["tags"].tolist() == [["it's", "fine"], [], None]
    # Other columns load as before: JSON-looking text stays text, and datetimes do not fail.
    assert frame["text"].tolist() == ['{"a": 1}', "it's", "plain"]
    assert frame["created_at"][0] == "2026-01-02 03:04:05"
    assert list(work.iterdir()) == []
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("kwargs", [{"format": "csv"}, {"file_path": "out.csv"}], ids=["format", "path"])
def test_explicit_csv_pandas_download_keeps_json_text(monkeypatch, workdir, kwargs):
    work, _ = workdir
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _structured_pages())

    frames = [dataset.download(load_to_pandas=True, **kwargs)]
    if "file_path" in kwargs:
        frames.append(pd.read_csv(work / "out.csv"))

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
