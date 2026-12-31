"""File path arguments of KnowledgeBase.create_kb and update_kb."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fi.kb.client import KnowledgeBase
from fi.utils.errors import FileNotFoundException, SDKException


@pytest.fixture
def client() -> KnowledgeBase:
    return KnowledgeBase(
        fi_api_key="synthetic-api",
        fi_secret_key="synthetic-secret",
        fi_base_url="https://example.test",
    )


def test_a_single_file_path_is_accepted(client, tmp_path):
    path = tmp_path / "notes.md"
    path.write_text("# Notes\n", encoding="utf-8")
    for given in (str(path), path, [str(path)], [path], (path,)):
        assert client._check_file_paths(given) == [str(path)]


def test_a_directory_skips_hidden_files(client, tmp_path):
    (tmp_path / ".DS_Store").write_bytes(b"\0")
    with pytest.raises(FileNotFoundException, match="contains no files"):
        client._check_file_paths(str(tmp_path))
    (tmp_path / "notes.md").write_text("# Notes\n", encoding="utf-8")
    assert client._check_file_paths(str(tmp_path)) == [str(tmp_path / "notes.md")]


def test_update_error_names_the_cause(client, tmp_path, monkeypatch):
    monkeypatch.setattr(client, "_find_kb", lambda name: SimpleNamespace(id="kb-1", name=name))
    missing = str(tmp_path / "missing.md")
    with pytest.raises(SDKException) as raised:
        client.update_kb("docs", file_paths=missing)
    assert missing in str(raised.value)
    assert "not a valid file or directory" in str(raised.value)

    with pytest.raises(SDKException, match="Unsupported type for file_paths"):
        client.update_kb("docs", file_paths=42)
