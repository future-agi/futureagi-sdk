"""The hand-written clients limit the time to open a connection separately from the wait for the answer, and never the
time to send a body."""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from fi.api import auth
from fi.api.auth import HttpClient
from fi.api.types import HttpMethod, RequestConfig
from fi.kb import KnowledgeBase
from requests import Response

LIMIT = 0.5
PAUSE = 1.5
# Larger than what the socket buffers of both ends hold, so that sending it waits for the server to read.
BODY = b"x" * 24_000_000


@pytest.mark.parametrize(
    "client_timeout, request_timeout, expected",
    [
        (None, None, (10, 200)),
        (None, 300, (10, 300)),
        (2.5, None, (2.5, 2.5)),
        ((30, 60), None, (30, 60)),
    ],
    ids=["default", "long-request", "shorter-than-the-connect-limit", "own-pair"],
)
def test_connect_limit_is_separate_from_the_answer_limit(monkeypatch, client_timeout, request_timeout, expected):
    seen = []

    def send(self, request, **kwargs):
        seen.append(kwargs["timeout"])
        response = Response()
        response.status_code = 200
        response.request = request
        response.url = request.url
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    options = {} if client_timeout is None else {"timeout": client_timeout}
    client = HttpClient(base_url="https://api.example.com", **options)

    client.request(RequestConfig(method=HttpMethod.GET, url="https://api.example.com/x/", timeout=request_timeout))

    assert seen == [expected]


class _SlowReader(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        time.sleep(PAUSE)
        left = int(self.headers["Content-Length"])
        while left:
            left -= len(self.rfile.read(min(left, 1 << 20)))
        self.server.received.append(int(self.headers["Content-Length"]))
        kb = {"kb_id": "00000000-0000-4000-8000-000000000003", "kb_name": "Slow", "detail": "created", "file_ids": []}
        body = json.dumps({"status": True, "result": kb}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        pass


@pytest.fixture
def slow_server(monkeypatch):
    monkeypatch.setattr(auth, "MAX_CONNECT_TIMEOUT", LIMIT)
    with ThreadingHTTPServer(("127.0.0.1", 0), _SlowReader) as httpd:
        httpd.daemon_threads = True
        httpd.received = []
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        yield httpd
        httpd.shutdown()


@pytest.mark.parametrize("kind", ["files", "data", "json"])
def test_a_body_may_take_longer_than_the_connect_limit(slow_server, kind):
    url = f"http://127.0.0.1:{slow_server.server_address[1]}"
    body = {
        "files": {"files": {"file": ("rows.csv", BODY)}},
        "data": {"data": {"rows": BODY}},
        "json": {"json_body": {"rows": BODY.decode()}},
    }[kind]

    response = HttpClient(base_url=url).request(RequestConfig(method=HttpMethod.POST, url=url, retry_attempts=1, **body))

    assert response.status_code == 200
    assert len(slow_server.received) == 1 and slow_server.received[0] >= len(BODY)


def test_a_knowledge_base_upload_may_take_longer_than_the_connect_limit(slow_server, tmp_path):
    path = tmp_path / "large.txt"
    path.write_bytes(BODY)
    url = f"http://127.0.0.1:{slow_server.server_address[1]}"
    client = KnowledgeBase(fi_api_key="synthetic-key", fi_secret_key="synthetic-secret", fi_base_url=url)

    client.create_kb("Slow", [str(path)])

    assert client.kb.name == "Slow"
    assert len(slow_server.received) == 1 and slow_server.received[0] >= len(BODY)


@pytest.mark.skipif(sys.platform != "linux", reason="a full accept queue ignores new connections only on Linux")
def test_a_connection_that_never_opens_stops_at_the_connect_limit(monkeypatch):
    monkeypatch.setattr(auth, "MAX_CONNECT_TIMEOUT", LIMIT)
    waiting = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(0)
        address = listener.getsockname()
        try:
            for _ in range(4):
                waiting.append(socket.socket())
                waiting[-1].setblocking(False)
                waiting[-1].connect_ex(address)
            url = f"http://127.0.0.1:{address[1]}/"
            started = time.monotonic()
            with pytest.raises(requests.ConnectTimeout):
                HttpClient(base_url=url, timeout=20).request(
                    RequestConfig(method=HttpMethod.GET, url=url, retry_attempts=1)
                )
            assert LIMIT <= time.monotonic() - started < 10
        finally:
            for connection in waiting:
                connection.close()
