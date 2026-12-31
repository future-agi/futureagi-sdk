"""The hand-written clients limit the time to open a connection separately from the wait for the answer, and never the
time to send a body."""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests
from fi.api import auth
from fi.api.auth import HttpClient
from fi.api.types import HttpMethod, RequestConfig
from fi.datasets import Dataset, dataset
from fi.kb import KnowledgeBase
from fi.prompt import Prompt
from requests import Response

LIMIT = 0.5
PAUSE = 1.5
# Larger than what the socket buffers of both ends hold, so that sending it waits for the server to read.
BODY = b"x" * 24_000_000


@pytest.mark.parametrize(
    "client, request_timeout, expected",
    [
        ({}, None, (10, 200)),
        ({}, 300, (10, 300)),
        ({"timeout": 60}, 300, (10, 300)),
        ({"timeout": 2.5}, None, (2.5, 2.5)),
        ({"timeout": (30, 60)}, None, (30, 60)),
        ({"timeout": (30, 60)}, 300, (30, 300)),
        ({"timeout": (30, 60)}, 5, (5, 5)),
        ({"timeout": (None, 60)}, 300, (300, 300)),
        ({"timeout": None}, None, None),
        ({"timeout": None}, 300, (300, 300)),
    ],
)
def test_connect_limit_is_separate_from_the_answer_limit(monkeypatch, client, request_timeout, expected):
    seen = []

    def send(self, request, **kwargs):
        seen.append(kwargs["timeout"])
        response = Response()
        response.status_code = 200
        response.request = request
        response.url = request.url
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    config = RequestConfig(method=HttpMethod.GET, url="https://api.example.com/x/", timeout=request_timeout)
    HttpClient(base_url="https://api.example.com", **client).request(config)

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


class _Lookups(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.server.received.append(self.path.split("?")[0].strip("/"))
        dataset = {"dataset_id": "00000000-0000-4000-8000-000000000003", "name": "d", "model_type": "GenerativeLLM"}
        template = {"id": "00000000-0000-4000-8000-000000000004", "name": "t", "version": "v1"}
        body = json.dumps({"status": True, "result": {"datasets": [dataset], **template}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        pass


KEYS = {"fi_api_key": "synthetic-key", "fi_secret_key": "synthetic-secret"}
LOOKUPS = {
    "dataset": lambda **options: Dataset.get_dataset_config("d", **options),
    "prompt-list": lambda **options: Prompt.list_templates(**options),
    "prompt-by-name": lambda **options: Prompt.get_template_by_name("t", ttl_sec=0, **options),
    "prompt-labels": lambda **options: Prompt.get_template_labels(template_name="t", **options),
    "prompt-instance": lambda **options: Prompt(**options).list_labels(),
}


@pytest.mark.skipif(sys.platform != "linux", reason="a full accept queue ignores new connections only on Linux")
@pytest.mark.parametrize("own_limit", [True, False], ids=["own-pair", "default"])
def test_a_client_with_its_own_connect_limit_reaches_a_host_that_opens_slowly(monkeypatch, own_limit):
    """The host opens connections after about three seconds, when every attempt with the default limit is over."""
    monkeypatch.setattr(auth, "MAX_CONNECT_TIMEOUT", 0.2)
    for module in (auth, dataset):  # retries follow at once
        monkeypatch.setattr(module, "time", SimpleNamespace(**{**vars(time), "sleep": lambda _seconds: None}))
    options = {**KEYS, "timeout": (30, 60)} if own_limit else KEYS
    results = {}

    def look_up(name, url):
        try:
            results[name] = LOOKUPS[name](fi_base_url=url, **options)
        except Exception as exc:
            results[name] = exc

    waiting = [socket.socket() for _ in range(4)]
    with ThreadingHTTPServer(("127.0.0.1", 0), _Lookups) as httpd:
        httpd.daemon_threads = True
        httpd.received = []
        httpd.socket.listen(0)
        for connection in waiting:
            connection.setblocking(False)
            connection.connect_ex(httpd.server_address)
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        threads = [threading.Thread(target=look_up, args=(name, url)) for name in LOOKUPS]
        for thread in threads:
            thread.start()
        time.sleep(2.5)
        for connection in waiting:
            connection.close()
        httpd.socket.listen(64)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        for thread in threads:
            thread.join(20)
        httpd.shutdown()
    failed = {name: result for name, result in results.items() if isinstance(result, Exception)}
    assert set(results) == set(LOOKUPS)
    assert set(failed) == (set() if own_limit else set(LOOKUPS)), failed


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
