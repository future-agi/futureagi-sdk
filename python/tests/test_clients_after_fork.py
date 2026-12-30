"""A client that was used before ``os.fork`` works in the child, on connections of its own."""

from __future__ import annotations

import json
import os
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fi.api.auth import APIKeyAuth
from fi.api.types import HttpMethod, RequestConfig
from fi.gateway import AgentCC
from fi.platform import Client

pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self.server.seen.append((self.path, self.client_address[1]))
        model = {"id": self.path.rsplit("/", 1)[-1], "object": "model", "created": 1, "owned_by": "synthetic"}
        body = json.dumps(model).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        pass


@pytest.fixture
def server():
    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as httpd:
        httpd.daemon_threads = True
        httpd.seen = []
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        yield httpd
        httpd.shutdown()


def _platform(url: str):
    client = Client(api_key="synthetic-key", secret_key="synthetic-secret", base_url=url)
    return lambda name: client.request("GET", f"/v1/models/{name}")["id"]


def _gateway(url: str):
    client = AgentCC(api_key="synthetic-key", base_url=url)
    return lambda name: client.models.retrieve(name).id


def _legacy(url: str):
    client = APIKeyAuth("synthetic-key", "synthetic-secret", url)
    return lambda name: client.request(RequestConfig(method=HttpMethod.GET, url=f"{url}/v1/models/{name}")).json()["id"]


def _in_child(fetch, name: str) -> str:
    reader, writer = os.pipe()
    pid = os.fork()
    if pid == 0:
        signal.alarm(10)  # a child that hangs ends, and the parent reads an empty answer
        try:
            answer = fetch(name)
        except BaseException as exc:
            answer = repr(exc)
        os.write(writer, answer.encode())
        os._exit(0)
    os.close(writer)
    with os.fdopen(reader) as pipe:
        answer = pipe.read()
    os.waitpid(pid, 0)
    return answer


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
@pytest.mark.parametrize("make", [_platform, _gateway, _legacy], ids=["platform", "gateway", "legacy"])
def test_a_client_used_before_a_fork_works_in_the_child(server, make) -> None:
    fetch = make(f"http://127.0.0.1:{server.server_address[1]}")
    assert fetch("before") == "before"
    assert _in_child(fetch, "child") == "child"
    assert fetch("after") == "after"

    ports = {path.rsplit("/", 1)[-1]: port for path, port in server.seen}
    assert ports["child"] != ports["before"]
    assert ports["after"] == ports["before"]
