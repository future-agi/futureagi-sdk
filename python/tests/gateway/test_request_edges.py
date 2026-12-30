"""Query defaults, ids in paths, lost connections and answers that are not the gateway's."""

from __future__ import annotations

import asyncio
import gzip
import json
import pickle
import socketserver
import threading
import traceback

import httpx
import pytest
from fi.gateway import (
    AgentCC,
    AgentCCError,
    APIConnectionError,
    APIStatusError,
    AsyncAgentCC,
    ConnectionLostError,
    NotFoundError,
)

BASE = "https://gateway.example.invalid"
KEY = "sk-agentcc-synthetic"
MESSAGES = [{"role": "user", "content": "Hello"}]


def _sync(handler, call, **options):
    return call(AgentCC(api_key=KEY, base_url=BASE, http_client=httpx.Client(transport=httpx.MockTransport(handler)), **options))


def _async(handler, call, **options):
    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return await call(AsyncAgentCC(api_key=KEY, base_url=BASE, http_client=http, **options))

    return asyncio.run(run())


BOTH = pytest.mark.parametrize("run", [_sync, _async], ids=["sync", "async"])


def _models(client):
    return client.models.list()


def _chat(client):
    return client.chat.completions.create(model="m", messages=MESSAGES)


def _stream(client):
    return client.chat.completions.create(model="m", messages=MESSAGES, stream=True)


@BOTH
def test_default_and_extra_query_are_sent(run) -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json={"object": "list", "data": []})

    run(handler, _models, default_query={"api-version": "1"})
    run(handler, lambda client: client.with_options(extra_query={"region": "eu"}).models.list(), default_query={"api-version": "1"})
    assert [dict(url.params) for url in seen] == [{"api-version": "1"}, {"api-version": "1", "region": "eu"}]


@BOTH
def test_a_call_with_a_query_of_its_own_keeps_it(run) -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json={"object": "list", "data": []})

    defaults = {"default_query": {"api-version": "1", "purpose": "default"}}
    run(handler, lambda client: client.files.list(purpose="batch"), **defaults)
    run(handler, lambda client: client.with_options(extra_query={"region": "eu"}).files.list(purpose="batch"), **defaults)
    run(handler, lambda client: client.files.list(purpose="batch"))
    expected = {"api-version": "1", "purpose": "batch"}
    assert [dict(url.params) for url in seen] == [expected, {**expected, "region": "eu"}, {"purpose": "batch"}]


@BOTH
@pytest.mark.parametrize("call", [_models, _chat, _stream], ids=["models", "chat", "stream"])
@pytest.mark.parametrize(
    "error, raised",
    [
        (httpx.ReadError, ConnectionLostError),
        (httpx.WriteError, ConnectionLostError),
        (httpx.RemoteProtocolError, ConnectionLostError),
        (httpx.UnsupportedProtocol, APIConnectionError),
        (httpx.ProxyError, APIConnectionError),
    ],
)
def test_a_lost_connection_is_an_sdk_error_and_is_not_sent_again(run, call, error, raised) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        raise error("synthetic failure", request=request)

    with pytest.raises(raised, match="synthetic failure"):
        run(handler, call)
    assert len(sent) == 1
    # Callers release a budget, or send again, on an APIConnectionError.
    assert issubclass(raised, APIConnectionError) == (error in (httpx.UnsupportedProtocol, httpx.ProxyError))


@pytest.fixture
def closing_server():
    """Reads one request, then closes the connection without an answer."""

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            self.server.received.append(self.request.recv(65536))

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        server.received = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server
        server.shutdown()


def _call(cls, call, **options):
    """``call`` on a client with its own connections."""
    if cls is AgentCC:
        return call(AgentCC(**options))

    async def run():
        async with AsyncAgentCC(**options) as client:
            return await call(client)

    return asyncio.run(run())


OWN = pytest.mark.parametrize("cls", [AgentCC, AsyncAgentCC], ids=["sync", "async"])


@OWN
@pytest.mark.parametrize("call", [_chat, _stream], ids=["chat", "stream"])
def test_a_connection_closed_by_the_server_is_a_lost_connection(closing_server, cls, call) -> None:
    url = f"http://127.0.0.1:{closing_server.server_address[1]}"
    with pytest.raises(httpx.TransportError) as caught:  # what earlier releases raised
        _call(cls, call, api_key=KEY, base_url=url)
    assert len(closing_server.received) == 1
    for error in (caught.value, pickle.loads(pickle.dumps(caught.value))):
        assert type(error) is ConnectionLostError and isinstance(error, AgentCCError)
        assert (error.request.method, str(error.request.url)) == ("POST", f"{url}/v1/chat/completions")
    assert KEY.encode() not in pickle.dumps(caught.value)


@OWN
@pytest.mark.parametrize("call", [_models, _chat, _stream], ids=["models", "chat", "stream"])
def test_a_key_that_cannot_be_a_header_is_not_in_the_error(closing_server, cls, call) -> None:
    url = f"http://127.0.0.1:{closing_server.server_address[1]}"
    with pytest.raises(AgentCCError, match="not valid HTTP") as caught:
        _call(cls, call, api_key=KEY, base_url=url, default_headers={"Authorization": f"Bearer {KEY} "})
    assert KEY not in "".join(traceback.format_exception(type(caught.value), caught.value, None))
    assert closing_server.received in ([], [b""])


@BOTH
@pytest.mark.parametrize("call", [_models, _chat, _stream], ids=["models", "chat", "stream"])
def test_an_html_page_is_an_error(run, call) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, html="<html>Sign in</html>")

    with pytest.raises(APIStatusError, match="Check that base_url") as caught:
        run(handler, call)
    assert caught.value.status_code == 200
    assert caught.value.response.text == "<html>Sign in</html>"


@BOTH
@pytest.mark.parametrize(
    "call, path",
    [
        (lambda client: client.files.delete("a/../../models"), "/v1/files/a%2F..%2F..%2Fmodels"),
        (lambda client: client.files.retrieve("a b?c"), "/v1/files/a%20b%3Fc"),
        (lambda client: client.responses.retrieve("a/b"), "/v1/responses/a%2Fb"),
        (lambda client: client.batches.cancel("../models"), "/-/batches/..%2Fmodels/cancel"),
        (lambda client: client.models.retrieve("openai/gpt-4o"), "/v1/models/openai/gpt-4o"),
    ],
)
def test_ids_stay_in_their_path_segment(run, call, path) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(404, json={"error": {"message": "unknown id"}})

    with pytest.raises(NotFoundError, match="unknown id"):
        run(handler, call)
    assert seen == [path]


@BOTH
@pytest.mark.parametrize("bad", ["", " ", ".", ".."])
def test_an_id_that_would_change_the_route_is_refused(run, bad: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"sent {request.url}")

    for call in (
        lambda client: client.files.delete(bad),
        lambda client: client.models.retrieve(bad),
        lambda client: client.models.retrieve(f"openai/{bad}"),
    ):
        with pytest.raises(ValueError, match="is empty or not an id"):
            run(handler, call)


@BOTH
def test_errors_keep_the_answer_but_not_the_request(run) -> None:
    payload = json.dumps({"error": {"message": "unknown id", "code": "not_found"}}).encode()

    def handler(_: httpx.Request) -> httpx.Response:
        headers = {"content-type": "application/json", "content-encoding": "gzip", "x-agentcc-request-id": "req-1"}
        return httpx.Response(404, headers=headers, content=gzip.compress(payload))

    with pytest.raises(NotFoundError) as caught:
        run(handler, _models)
    for error in (caught.value, pickle.loads(pickle.dumps(caught.value))):
        assert (error.status_code, error.code, error.request_id) == (404, "not_found", "req-1")
        assert str(error) == "Error code: 404 - unknown id"
        assert error.response.content == payload
        assert (error.response.request.method, str(error.response.url)) == ("GET", f"{BASE}/v1/models")
        assert "authorization" not in error.response.request.headers
        with pytest.raises(httpx.HTTPStatusError):
            error.response.raise_for_status()
    assert KEY.encode() not in pickle.dumps(caught.value)


def test_errors_keep_the_time_the_answer_took() -> None:
    # An answer that is read from a stream, as from a connection, has a time.
    with pytest.raises(NotFoundError) as caught:
        _sync(lambda _: httpx.Response(404, content=iter([b"{}"])), _models)
    assert caught.value.response.elapsed.total_seconds() >= 0
