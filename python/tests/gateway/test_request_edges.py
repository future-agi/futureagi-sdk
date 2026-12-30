"""Query defaults, ids in paths, lost connections and answers that are not the gateway's."""

from __future__ import annotations

import asyncio
import gzip
import json
import pickle

import httpx
import pytest
from fi.gateway import AgentCC, APIConnectionError, APIStatusError, AsyncAgentCC, NotFoundError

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
@pytest.mark.parametrize("call", [_models, _chat, _stream], ids=["models", "chat", "stream"])
@pytest.mark.parametrize("error", [httpx.ReadError, httpx.RemoteProtocolError, httpx.UnsupportedProtocol])
def test_a_lost_connection_is_an_sdk_error_and_is_not_sent_again(run, call, error) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        raise error("synthetic failure", request=request)

    with pytest.raises(APIConnectionError, match="synthetic failure"):
        run(handler, call)
    assert len(sent) == 1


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
        with pytest.raises(RuntimeError):
            _ = error.response.request
    assert KEY.encode() not in pickle.dumps(caught.value)
