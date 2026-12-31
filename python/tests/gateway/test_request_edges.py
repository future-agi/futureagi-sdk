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
    APITimeoutError,
    AsyncAgentCC,
    ConnectionLostError,
    NotFoundError,
)
from fi.gateway.callbacks.base import CallbackHandler, redact_callback_error

BASE = "https://gateway.example.invalid"
KEY = "sk-agentcc-synthetic"
MESSAGES = [{"role": "user", "content": "Hello"}]


def _sync(handler, call, **options):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return call(AgentCC(**{"api_key": KEY, "base_url": BASE, "http_client": http, **options}))


def _async(handler, call, **options):
    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return await call(AsyncAgentCC(**{"api_key": KEY, "base_url": BASE, "http_client": http, **options}))

    return asyncio.run(run())


BOTH = pytest.mark.parametrize("run", [_sync, _async], ids=["sync", "async"])


def _models(client):
    return client.models.list()


def _chat(client):
    return client.chat.completions.create(model="m", messages=MESSAGES)


def _stream(client):
    result = client.chat.completions.create(model="m", messages=MESSAGES, stream=True)
    if not hasattr(result, "__await__"):
        return list(result)

    async def read():
        return [chunk async for chunk in await result]

    return read()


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


# Every error httpx has for a request, and the error of this package it is raised as. A handler for either one, and
# for any parent of the httpx error, catches it. Callers release a budget, or send again, on an APIConnectionError.
LOST, NOT_SENT = ConnectionLostError, APIConnectionError
RAISED_AS = {
    httpx.TransportError: LOST,
    httpx.NetworkError: LOST,
    httpx.ReadError: LOST,
    httpx.WriteError: LOST,
    httpx.CloseError: LOST,
    httpx.ProtocolError: LOST,
    httpx.RemoteProtocolError: LOST,
    httpx.LocalProtocolError: AgentCCError,
    httpx.UnsupportedProtocol: NOT_SENT,
    httpx.ProxyError: NOT_SENT,
    httpx.DecodingError: AgentCCError,
}
# Raised by the retry loops, as in earlier releases: errors of this package that are not httpx errors. They become
# httpx errors too when they come from the body of a refused stream, which no retry loop reads.
FROM_THE_RETRY_LOOP = {
    httpx.ConnectError: NOT_SENT,
    httpx.TimeoutException: APITimeoutError,
    httpx.ConnectTimeout: APITimeoutError,
    httpx.ReadTimeout: APITimeoutError,
    httpx.WriteTimeout: APITimeoutError,
    httpx.PoolTimeout: APITimeoutError,
}
OF_A_BODY = {**RAISED_AS, **FROM_THE_RETRY_LOOP, httpx.ConnectError: LOST}
CALLS = pytest.mark.parametrize("call", [_models, _chat, _stream], ids=["models", "chat", "stream"])


def _caught_by_both(caught: AgentCCError, error: type[Exception], ours: type[AgentCCError]) -> None:
    for copy in (caught, pickle.loads(pickle.dumps(caught))):
        for handler in [ours, *(cls for cls in error.__mro__ if cls.__module__.startswith("httpx"))]:
            assert isinstance(copy, handler), handler
        assert isinstance(copy, APIConnectionError) == issubclass(ours, APIConnectionError)
        assert "synthetic failure" in str(copy)
        assert copy.request.method in ("GET", "POST")
        assert "authorization" not in copy.request.headers
    redacted = redact_callback_error(caught)
    assert type(redacted) is type(caught) and "synthetic failure" not in str(redacted)


def test_the_tables_name_every_error_httpx_has_for_a_request() -> None:
    def below(cls: type) -> set[type]:
        return {cls}.union(*(below(child) for child in cls.__subclasses__())) if cls.__module__.startswith("httpx") else set()

    not_possible = {httpx.TooManyRedirects}  # redirects are not followed
    assert set(OF_A_BODY) == below(httpx.RequestError) - {httpx.RequestError} - not_possible


@BOTH
@CALLS
@pytest.mark.parametrize("error", RAISED_AS)
def test_handlers_for_our_error_and_for_the_httpx_error_catch_it(run, call, error) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        raise error("synthetic failure", request=request)

    with pytest.raises(RAISED_AS[error]) as caught:
        run(handler, call)
    _caught_by_both(caught.value, error, RAISED_AS[error])
    assert len(sent) == 1


@BOTH
@CALLS
@pytest.mark.parametrize("error", FROM_THE_RETRY_LOOP)
def test_errors_of_the_retry_loop_are_unchanged(run, call, error) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error("synthetic failure", request=request)

    with pytest.raises(APIConnectionError, match="synthetic failure") as caught:
        run(handler, call, max_retries=0)
    assert type(caught.value) is FROM_THE_RETRY_LOOP[error]


@BOTH
@CALLS
@pytest.mark.parametrize("parent", RAISED_AS)
def test_an_error_class_of_the_callers_transport_is_raised_as_it_is(run, call, parent) -> None:
    class CircuitOpen(parent):
        pass

    error = CircuitOpen("three failures in a row")
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        raise error

    with pytest.raises(CircuitOpen) as caught:
        run(handler, call)
    assert caught.value is error
    assert len(sent) == 1


class _BrokenBody(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, error: Exception) -> None:
        self.error = error

    def __iter__(self):
        yield b"{"
        raise self.error

    async def __aiter__(self):
        yield b"{"
        raise self.error


@BOTH
@pytest.mark.parametrize("error", OF_A_BODY)
def test_an_error_in_the_body_of_a_refused_stream_is_caught_by_both(run, error) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, stream=_BrokenBody(error("synthetic failure", request=request)))

    with pytest.raises(OF_A_BODY[error]) as caught:
        run(handler, _stream)
    _caught_by_both(caught.value, error, OF_A_BODY[error])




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
@CALLS
@pytest.mark.parametrize("url, error", [("gateway.example.invalid", httpx.UnsupportedProtocol), ("https://gateway:port", httpx.InvalidURL)])
def test_a_base_url_httpx_cannot_use_is_caught_by_both(cls, call, url, error) -> None:
    for handler in (error, APIConnectionError):
        with pytest.raises(handler):
            _call(cls, call, api_key=KEY, base_url=url)


@OWN
@pytest.mark.parametrize("call", [_chat, _stream], ids=["chat", "stream"])
def test_a_connection_closed_by_the_server_is_a_lost_connection(closing_server, cls, call) -> None:
    url = f"http://127.0.0.1:{closing_server.server_address[1]}"
    with pytest.raises(httpx.TransportError) as caught:  # what earlier releases raised
        _call(cls, call, api_key=KEY, base_url=url)
    assert len(closing_server.received) == 1
    for error in (caught.value, pickle.loads(pickle.dumps(caught.value))):
        assert isinstance(error, ConnectionLostError) and isinstance(error, httpx.RemoteProtocolError)
        assert (error.request.method, str(error.request.url)) == ("POST", f"{url}/v1/chat/completions")
    assert KEY.encode() not in pickle.dumps(caught.value)


@OWN
@pytest.mark.parametrize("call", [_models, _chat, _stream], ids=["models", "chat", "stream"])
def test_a_key_that_cannot_be_a_header_is_not_in_the_error(closing_server, cls, call) -> None:
    url = f"http://127.0.0.1:{closing_server.server_address[1]}"
    with pytest.raises(AgentCCError, match="not valid HTTP") as caught:
        _call(cls, call, api_key=KEY, base_url=url, default_headers={"Authorization": f"Bearer {KEY} "})
    assert isinstance(caught.value, httpx.LocalProtocolError)
    assert KEY not in "".join(traceback.format_exception(type(caught.value), caught.value, None))
    assert closing_server.received in ([], [b""])


@BOTH
@pytest.mark.parametrize("call", [_models, _chat, _stream], ids=["models", "chat", "stream"])
def test_an_html_page_is_an_error(run, call) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, html="<html>Sign in</html>")

    with pytest.raises(APIStatusError, match="Check that base_url") as caught:
        run(handler, call)
    for error in (caught.value, pickle.loads(pickle.dumps(caught.value))):
        assert error.status_code == 200
        assert error.response.text == "<html>Sign in</html>"
        assert isinstance(error, json.JSONDecodeError)  # what earlier releases raised


@BOTH
@pytest.mark.parametrize("call", [_models, _chat], ids=["models", "chat"])
@pytest.mark.parametrize("page", ["<html>Sign in</html>", "<html>Se connecter à l'espace privé</html>"], ids=["ascii", "latin-1"])
def test_a_page_raises_the_error_json_raised_for_it(run, call, page) -> None:
    """The caller gets the class that ``response.json()`` raises, with its details."""
    body = page.encode("latin-1")
    headers = {"content-type": "text/html; charset=iso-8859-1"}
    with pytest.raises(ValueError) as before:
        httpx.Response(200, headers=headers, content=body).json()

    with pytest.raises(APIStatusError, match="Check that base_url") as caught:
        run(lambda _: httpx.Response(200, headers=headers, content=body), call)
    names = ("encoding", "object", "start", "end", "reason") if before.type is UnicodeDecodeError else ("msg", "doc", "pos", "lineno", "colno")
    for error in (caught.value, pickle.loads(pickle.dumps(caught.value))):
        assert isinstance(error, before.type)
        assert isinstance(error, json.JSONDecodeError) == (before.type is json.JSONDecodeError)
        assert [getattr(error, name) for name in names] == [getattr(before.value, name) for name in names]
        assert (error.status_code, error.response.text) == (200, page)
        assert str(error).startswith("Error code: 200 - The answer is not JSON")
    assert "Sign in" not in str(redact_callback_error(caught.value))


def test_an_error_can_be_made_with_an_answer_that_was_not_read() -> None:
    response = httpx.Response(500, stream=_BrokenBody(httpx.ReadError("not read")))
    response.close()
    assert APIStatusError("failed", status_code=500, response=response).response.content == b""


@BOTH
def test_an_event_stream_labelled_as_html_is_read(run) -> None:
    chunk = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": []}
    events = f"data: {json.dumps(chunk)}\n\n".encode()

    def handler(body: bytes):
        return lambda _: httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, content=body)

    assert [chunk.id for chunk in run(handler(events * 2 + b"data: [DONE]\n\n"), _stream)] == ["c", "c"]
    assert run(handler(b"data: [DONE]\n\n"), _stream) == []
    assert run(handler(b""), _stream) == []


def test_a_page_instead_of_a_stream_is_reported_as_an_error() -> None:
    class Seen(CallbackHandler):
        def on_error(self, request, error) -> None:
            seen.append(error)

        def on_request_end(self, request, response) -> None:
            seen.append("end")

    seen: list = []
    with pytest.raises(APIStatusError) as caught:
        _sync(lambda _: httpx.Response(200, html="<html>Sign in</html>"), _stream, callbacks=[Seen()])
    assert seen == [caught.value]


@BOTH
@pytest.mark.parametrize(
    "call, path",
    [
        (lambda client: client.files.delete("a/../../models"), "/v1/files/a%2F..%2F..%2Fmodels"),
        (lambda client: client.files.retrieve("a b?c"), "/v1/files/a%20b%3Fc"),
        (lambda client: client.files.retrieve("a%2Fb"), "/v1/files/a%2Fb"),
        (lambda client: client.files.retrieve("100% a"), "/v1/files/100%25%20a"),
        (lambda client: client.files.retrieve(" a "), "/v1/files/%20a%20"),
        (lambda client: client.responses.retrieve("a/b"), "/v1/responses/a%2Fb"),
        (lambda client: client.batches.cancel("../models"), "/v1/batches/..%2Fmodels/cancel"),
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
@pytest.mark.parametrize("bad", ["", " ", ".", "..", "%2e%2e"])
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
