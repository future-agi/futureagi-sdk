"""Tests for exact-name matching on KnowledgeBase by-name operations."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from fi.kb import KnowledgeBase
from fi.kb.types import KnowledgeBaseConfig
from fi.utils.errors import InvalidAuthError, SDKException

KB_PATH = "/model-hub/knowledge-base/"
KB_LIST_PATH = "/model-hub/knowledge-base/list/"
KB_FILES_PATH = "/model-hub/knowledge-base/files/"


def _make_kb_server(records: list[dict[str, str]]):
    writes: list[tuple[str, str, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, result):
            body = json.dumps({"status": True, "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path != KB_LIST_PATH:
                self.send_error(404)
                return
            query = parse_qs(url.query).get("search", [""])[0]
            # Mimic backend substring search (case-insensitive contains).
            matched = [row for row in records if query.lower() in row["name"].lower()]
            refused = [row["status"] for row in matched if "status" in row]
            if refused:
                self.send_error(refused[0])
                return
            self._reply({"table_data": matched})

        def _record_write(self):
            if self.path not in (KB_PATH, KB_FILES_PATH):
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode())
            writes.append((self.command, self.path, payload))
            self._reply({})

        do_PATCH = do_DELETE = _record_write

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    return server, thread, base_url, writes


@pytest.fixture
def kb_server():
    servers = []

    def start(records: list[dict[str, str]]):
        server, thread, base_url, writes = _make_kb_server(records)
        servers.append((server, thread))
        client = KnowledgeBase(
            fi_api_key="fixture-key",
            fi_secret_key="fixture-secret",
            fi_base_url=base_url,
        )
        return client, base_url, writes

    try:
        yield start
    finally:
        for server, thread in servers:
            server.shutdown()
            server.server_close()
            thread.join()


def test_substring_only_match_fails_without_writing_or_deleting(kb_server):
    records = [
        {"id": "00000000-0000-4000-8000-000000000001", "name": "docs-prod"},
        {"id": "00000000-0000-4000-8000-000000000002", "name": "my-docs"},
        {"id": "00000000-0000-4000-8000-000000000003", "name": "Docs"},
    ]
    client, base_url, writes = kb_server(records)

    with pytest.raises(SDKException, match="not found"):
        KnowledgeBase(
            kb_name="docs",
            fi_api_key="fixture-key",
            fi_secret_key="fixture-secret",
            fi_base_url=base_url,
        )

    with pytest.raises(SDKException, match="not found"):
        client.delete_kb(kb_names="docs")

    with pytest.raises(SDKException, match="not found"):
        client.update_kb(kb_name="docs", new_name="docs-renamed")

    with pytest.raises(SDKException, match="not found"):
        client.delete_files_from_kb(file_names=["a.txt"], kb_name="docs")

    assert writes == []


def test_exact_match_selected_even_when_substring_match_is_first(kb_server):
    exact_id = "00000000-0000-4000-8000-000000000002"
    records = [
        {"id": "00000000-0000-4000-8000-000000000001", "name": "docs-prod"},
        {"id": exact_id, "name": "docs"},
        {"id": "00000000-0000-4000-8000-000000000003", "name": "docs-staging"},
    ]
    client, base_url, writes = kb_server(records)

    init_client = KnowledgeBase(
        kb_name="docs",
        fi_api_key="fixture-key",
        fi_secret_key="fixture-secret",
        fi_base_url=base_url,
    )
    assert init_client.kb is not None
    assert str(init_client.kb.id) == exact_id
    assert init_client.kb.name == "docs"

    client.update_kb(kb_name="docs", new_name="docs-v2")
    assert writes[-1] == ("PATCH", KB_PATH, {"kb_id": exact_id, "name": "docs-v2"})

    client.delete_files_from_kb(file_names=["notes.txt"], kb_name="docs")
    assert writes[-1] == ("DELETE", KB_FILES_PATH, {"file_names": ["notes.txt"], "kb_id": exact_id})

    client.delete_kb(kb_names="docs")
    assert writes[-1] == ("DELETE", KB_PATH, {"kb_ids": [exact_id]})


def test_duplicate_exact_names_fail_without_writing_or_deleting(kb_server):
    records = [
        {"id": "00000000-0000-4000-8000-000000000001", "name": "docs"},
        {"id": "00000000-0000-4000-8000-000000000002", "name": "docs"},
    ]
    client, base_url, writes = kb_server(records)

    with pytest.raises(SDKException, match="Multiple Knowledge Bases found"):
        KnowledgeBase(
            kb_name="docs",
            fi_api_key="fixture-key",
            fi_secret_key="fixture-secret",
            fi_base_url=base_url,
        )

    with pytest.raises(SDKException, match="Multiple Knowledge Bases found"):
        client.delete_kb(kb_names="docs")

    with pytest.raises(SDKException, match="Multiple Knowledge Bases found"):
        client.update_kb(kb_name="docs", new_name="docs-v2")

    with pytest.raises(SDKException, match="Multiple Knowledge Bases found"):
        client.delete_files_from_kb(file_names=["notes.txt"], kb_name="docs")

    assert writes == []


RECORDS = [
    {"id": "00000000-0000-4000-8000-000000000001", "name": "alpha"},
    {"id": "00000000-0000-4000-8000-000000000002", "name": "beta-prod"},
    {"id": "00000000-0000-4000-8000-000000000003", "name": "dup"},
    {"id": "00000000-0000-4000-8000-000000000004", "name": "dup"},
    {"id": "00000000-0000-4000-8000-000000000005", "name": "omega"},
]


@pytest.mark.parametrize("names", [["alpha", "gone", "omega", "beta"], ["gone", "beta", "alpha", "omega"]])
def test_delete_kb_leaves_out_a_missing_name_with_a_warning(kb_server, caplog, names):
    client, _base_url, writes = kb_server(RECORDS)

    assert client.delete_kb(kb_names=names) is client

    assert writes == [("DELETE", KB_PATH, {"kb_ids": [RECORDS[0]["id"], RECORDS[4]["id"]]})]
    # "beta" is a part of a name that exists, which is not enough.
    warned = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert len(warned) == 2
    assert any("'gone'" in message for message in warned) and any("'beta'" in message for message in warned)


@pytest.mark.parametrize("ids", [None, RECORDS[0]["id"]])
def test_delete_kb_deletes_nothing_when_no_name_exists(kb_server, ids):
    client, _base_url, writes = kb_server(RECORDS)

    with pytest.raises(SDKException, match="None of the provided Knowledge Base names"):
        client.delete_kb(kb_names=["gone", "beta"], kb_ids=ids)
    with pytest.raises(SDKException, match="'gone' not found"):
        client.delete_kb(kb_names=["gone"], kb_ids=ids)
    assert writes == []


@pytest.mark.parametrize("target", [
    {"kb_ids": []}, {"kb_ids": ""}, {"kb_ids": " "}, {"kb_ids": [""]}, {"kb_ids": [None]}, {"kb_ids": [RECORDS[4]["id"], ""]},
    {"kb_names": []}, {"kb_names": ()}, {"kb_names": ""}, {"kb_names": [""]}, {"kb_names": ["omega", " "]},
    {"kb_ids": [], "kb_names": []}, {"kb_ids": "", "kb_names": None}, {"kb_ids": None, "kb_names": []},
    {"kb_ids": None}, {"kb_names": None}, {"kb_ids": None, "kb_names": None},
], ids=str)
def test_delete_kb_with_an_empty_target_sends_nothing(kb_server, monkeypatch, target):
    client, _base_url, writes = kb_server(RECORDS)
    client.kb = opened = KnowledgeBaseConfig(id=RECORDS[0]["id"], name="alpha")

    def no_request(*args, **kwargs):
        raise AssertionError("a request was sent")

    with monkeypatch.context() as patched:
        patched.setattr(client, "request", no_request)
        with pytest.raises(SDKException, match="No Knowledge Base was given to delete.*Nothing was deleted"):
            client.delete_kb(**target)
    assert writes == []
    assert client.kb is opened


def test_delete_kb_without_an_argument_deletes_the_open_one(kb_server):
    client, _base_url, writes = kb_server(RECORDS)
    client.kb = KnowledgeBaseConfig(id=RECORDS[0]["id"], name="alpha")

    client.delete_kb()
    assert writes == [("DELETE", KB_PATH, {"kb_ids": [RECORDS[0]["id"]]})]
    assert client.kb is None


@pytest.mark.parametrize("target", [
    {"kb_names": "omega", "kb_ids": []}, {"kb_names": [], "kb_ids": RECORDS[4]["id"]},
    {"kb_names": "omega", "kb_ids": None}, {"kb_names": None, "kb_ids": [RECORDS[4]["id"]]},
], ids=str)
def test_delete_kb_with_one_empty_target_deletes_only_the_other(kb_server, target):
    client, _base_url, writes = kb_server(RECORDS)
    client.kb = opened = KnowledgeBaseConfig(id=RECORDS[0]["id"], name="alpha")

    client.delete_kb(**target)
    assert writes == [("DELETE", KB_PATH, {"kb_ids": [RECORDS[4]["id"]]})]
    assert client.kb is opened


def test_a_name_is_looked_up_among_all_matches(kb_server):
    """The server lists every match in one answer. A match far down counts as much as the first."""
    rows = [{"id": f"00000000-0000-4000-8000-{i:012d}", "name": f"docs-{i}"} for i in range(250)]
    client, _base_url, writes = kb_server([{**rows[0], "name": "docs"}, *rows[1:], {**rows[0], "name": "docs-last"}])
    client.delete_kb(kb_names="docs-last")
    assert len(writes) == 1

    client, _base_url, writes = kb_server([{**rows[0], "name": "docs"}, *rows[1:-1], {**rows[-1], "name": "docs"}])
    with pytest.raises(SDKException, match="Multiple Knowledge Bases found"):
        client.delete_kb(kb_names="docs")
    assert writes == []


def test_delete_kb_batch_aborts_when_a_name_is_ambiguous(kb_server):
    client, _base_url, writes = kb_server(RECORDS)

    with pytest.raises(SDKException, match="Multiple Knowledge Bases found"):
        client.delete_kb(kb_names=["alpha", "gone", "dup"])

    assert writes == []


@pytest.mark.parametrize("status, error", [(401, InvalidAuthError), (403, InvalidAuthError), (500, SDKException)])
def test_delete_kb_batch_aborts_when_a_name_cannot_be_looked_up(kb_server, status, error):
    client, _base_url, writes = kb_server([*RECORDS, {"id": "", "name": "refused", "status": status}])

    with pytest.raises(error) as caught:
        client.delete_kb(kb_names=["alpha", "gone", "refused"])

    assert "not found" not in str(caught.value)
    assert writes == []
