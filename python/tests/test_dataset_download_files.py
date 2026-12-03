"""``Dataset.download`` returns the rows of the dataset it was called on, and no
rows left in the working directory by an earlier download.
"""

import tempfile
import uuid

import pandas as pd
import pytest
from fi.datasets.dataset import Dataset
from fi.datasets.types import (
    Cell,
    Column,
    DatasetConfig,
    DatasetTable,
    DataTypeChoices,
    Row,
)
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
    """DataFrame.to_excel cannot append; the second page is written after the first page's rows.
    The Excel engine is replaced by an in-memory one, so the test needs no openpyxl."""
    work, _ = workdir
    target = work / "out.xlsx"
    target.write_text("an older file")
    sheets = {}

    def to_excel(frame, path, index=True, **kwargs):
        assert index is False and kwargs == {}
        sheets[str(path)] = frame.reset_index(drop=True).copy()
        with open(path, "w") as handle:
            handle.write("xlsx")

    monkeypatch.setattr(pd.DataFrame, "to_excel", to_excel)
    monkeypatch.setattr(pd, "read_excel", lambda path, **kwargs: sheets[str(path)].copy())
    dataset = _dataset(ID_A, "a")
    _serve(monkeypatch, dataset, _two_pages(ID_A))

    dataset.download(file_path=str(target))

    assert sheets[str(target)]["marker"].tolist() == ["row-1", "row-2", "row-3"]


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
