"""A Knowledge Base looked up by name has the status the server reports, not a default."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from fi.kb import KnowledgeBase

KB_ID = "00000000-0000-4000-8000-000000000001"
KB_PATH = "/model-hub/knowledge-base/"


class _Site:
    """The three routes, with the answers of the server: only the file listing and PATCH have a status."""

    def __init__(self):
        self.status = "Completed"
        self.files_code = 200
        self.requests = []


@pytest.fixture
def site():
    site = _Site()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, result, code=200):
            body = json.dumps({"status": code == 200, "result": result}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def handle_any(self):
            path = self.path.split("?")[0]
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            site.requests.append((self.command, path))
            if (self.command, path) == ("GET", KB_PATH + "list/"):
                self.reply({"table_data": [{"id": KB_ID, "name": "docs"}]})
            elif (self.command, path) == ("POST", KB_PATH + "files/"):
                assert json.loads(body)["kb_id"] == KB_ID
                self.reply({"table_data": [], "status": site.status, "total_rows": 0}, site.files_code)
            elif (self.command, path) == ("PATCH", KB_PATH):
                self.reply({"id": KB_ID, "name": "docs", "files": [], "status": site.status})
            else:
                self.reply("deleted")

        do_GET = do_POST = do_PATCH = do_DELETE = handle_any

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    site.base = f"http://127.0.0.1:{server.server_port}"
    yield site
    server.shutdown()
    server.server_close()
    thread.join()


def _client(site, **kwargs):
    return KnowledgeBase(fi_api_key="fixture-key", fi_secret_key="fixture-secret", fi_base_url=site.base, **kwargs)


@pytest.mark.parametrize("status", ["Completed", "Processing", "PartialCompleted", "Failed", "Deleting"])
def test_lookup_by_name_reports_the_server_status(site, status):
    site.status = status

    assert _client(site, kb_name="docs").kb.status == status


def test_each_lookup_reads_the_status_again(site):
    site.status = "Processing"
    client = _client(site, kb_name="docs")
    assert client.kb.status == "Processing"

    site.status = "Completed"
    assert client._get_kb_from_name("docs").status == "Completed"


def test_a_status_that_cannot_be_read_is_unknown_and_does_not_fail_the_lookup(site):
    site.files_code = 500

    kb = _client(site, kb_name="docs").kb

    assert (str(kb.id), kb.name, kb.status) == (KB_ID, "docs", "Unknown")


def test_update_reports_the_status_of_the_reply_and_processing_after_an_upload(site, tmp_path):
    client = _client(site)
    assert client.update_kb("docs", new_name="docs").kb.status == "Completed"

    notes = tmp_path / "notes.txt"
    notes.write_text("notes")
    assert client.update_kb("docs", file_paths=str(notes)).kb.status == "Processing"


def test_delete_by_name_does_not_ask_for_the_status(site):
    _client(site).delete_kb(kb_names="docs")

    assert site.requests == [("GET", KB_PATH + "list/"), ("DELETE", KB_PATH)]
