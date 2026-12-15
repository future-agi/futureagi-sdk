import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

from fi.kb import KnowledgeBase

IDS = {
    "A": "00000000-0000-4000-8000-000000000001",
    "B": "00000000-0000-4000-8000-000000000002",
}
KB_PATH = "/model-hub/knowledge-base/"


@pytest.fixture
def kb_site():
    writes = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, result):
            body = json.dumps({"status": True, "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path != KB_PATH + "list/":
                self.send_error(404)
                return
            name = parse_qs(url.query)["search"][0]
            self.reply({"table_data": [{"name": name, "id": IDS[name]}]})

        def record_write(self):
            if self.path != KB_PATH:
                self.send_error(404)
                return
            body = self.rfile.read(int(self.headers["Content-Length"]))
            writes.append((self.command, self.headers.get_content_type(), body))
            self.reply({"kb_id": IDS["A"], "kb_name": "A"} if self.command == "POST" else {})

        do_POST = do_PATCH = record_write

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        client = KnowledgeBase(
            fi_api_key="fixture-key",
            fi_secret_key="fixture-secret",
            fi_base_url=f"http://127.0.0.1:{server.server_port}",
        )
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield client, writes
        finally:
            client.close()
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(("prior_upload", "target"), [("create", "B"), ("update", "A"), (None, "B")])
def test_rename_sends_only_target_id_and_name(kb_site, tmp_path, prior_upload, target):
    client, writes = kb_site
    if prior_upload:
        path = tmp_path / "notes.txt"
        path.write_text("fixture notes")
        if prior_upload == "create":
            client.create_kb(name="A", file_paths=[str(path)])
        else:
            client.update_kb(kb_name="A", file_paths=[str(path)])
        (upload,) = writes
        assert upload[1] == "multipart/form-data"
        assert b'name="file"; filename="notes.txt"' in upload[2]
        writes.clear()

    new_name = target + "2"
    assert client.update_kb(kb_name=target, new_name=new_name) is client
    ((method, content_type, body),) = writes
    assert (method, content_type) == ("PATCH", "application/json")
    assert json.loads(body) == {"kb_id": IDS[target], "name": new_name}
