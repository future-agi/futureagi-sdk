"""A client that was used before ``os.fork`` works in the child, on connections of its own."""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from fi.api.auth import APIKeyAuth
from fi.api.types import HttpMethod, RequestConfig
from fi.gateway import AgentCC
from fi.platform import Client
from fi.utils import executor
from requests_futures.sessions import FuturesSession

pytestmark = [
    pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork"),
    pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning"),
]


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


def _ports(server) -> dict[str, int]:
    """The client port each request came from: one per connection."""
    return {path.rsplit("/", 1)[-1]: port for path, port in server.seen}


@pytest.mark.parametrize("make", [_platform, _gateway, _legacy], ids=["platform", "gateway", "legacy"])
def test_a_client_used_before_a_fork_works_in_the_child(server, make) -> None:
    fetch = make(f"http://127.0.0.1:{server.server_address[1]}")
    assert fetch("before") == "before"
    assert _in_child(fetch, "child") == "child"
    assert fetch("after") == "after"

    ports = _ports(server)
    assert ports["child"] != ports["before"]
    assert ports["after"] == ports["before"]


def _slowly(cls: type) -> type:
    """``cls``, taking a moment to make, so that other threads run while the first one makes it."""

    class Slow(cls):
        def __init__(self, *args, **kwargs) -> None:
            time.sleep(0.3)
            super().__init__(*args, **kwargs)

    return Slow


@pytest.mark.parametrize("make", [_platform, _gateway, _legacy], ids=["platform", "gateway", "legacy"])
def test_threads_that_start_together_in_the_child_use_its_own_connections(server, monkeypatch, make) -> None:
    fetch = make(f"http://127.0.0.1:{server.server_address[1]}")
    assert fetch("before") == "before"
    monkeypatch.setattr(httpx, "Client", _slowly(httpx.Client))
    monkeypatch.setattr(executor, "ThreadPoolExecutor", _slowly(executor.ThreadPoolExecutor))
    names = ["child-0", "child-1", "child-2", "child-3"]

    def fetch_together(_name: str) -> str:
        with ThreadPoolExecutor(len(names)) as pool:
            started = [pool.submit(lambda name, wait: time.sleep(wait) or fetch(name), n, i / 20) for i, n in enumerate(names)]
            return ",".join(future.result() for future in started)

    assert _in_child(fetch_together, "") == ",".join(names)
    ports = _ports(server)
    assert ports["before"] not in [ports[name] for name in names]


@pytest.mark.parametrize("used", [True, False], ids=["used-before", "first-used-in-the-child"])
def test_a_client_made_by_with_options_follows_its_parent_into_the_child(server, used) -> None:
    parent = AgentCC(api_key="synthetic-key", base_url=f"http://127.0.0.1:{server.server_address[1]}")
    assert parent.models.retrieve("before").id == "before"
    derived = parent.with_options(max_retries=0)
    if used:
        assert derived.models.retrieve("derived").id == "derived"
    second = derived.with_options(max_retries=1)

    def fetch(_name: str) -> str:
        return ",".join(
            client.models.retrieve(name).id for client, name in [(second, "second"), (derived, "child"), (parent, "parent")]
        )

    assert _in_child(fetch, "") == "second,child,parent"
    ports = _ports(server)
    assert ports["second"] == ports["child"] == ports["parent"] != ports["before"]
    assert derived.models.retrieve("after").id == "after"
    assert _ports(server)["after"] == ports["before"]


def test_a_session_passed_in_is_left_as_it_is(server) -> None:
    class Inline(Executor):
        def submit(self, fn, *args, **kwargs):
            future = Future()
            future.set_result(fn(*args, **kwargs))
            return future

    def close() -> None:
        raise NotImplementedError

    session = FuturesSession(executor=Inline())
    for adapter in session.adapters.values():
        adapter.close = close
    url = f"http://127.0.0.1:{server.server_address[1]}"
    client = APIKeyAuth("synthetic-key", "synthetic-secret", url, session=session)
    config = RequestConfig(method=HttpMethod.GET, url=f"{url}/v1/models/child", retry_attempts=1)

    assert _in_child(lambda _name: client.request(config).json()["id"], "") == "child"
