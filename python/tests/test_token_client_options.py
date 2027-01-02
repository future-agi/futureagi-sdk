"""Which client and request settings the token-authenticated sandbox client applies."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fi import AsyncFutureAGIClient, FutureAGIClient
from fi.platform import APIError, RequestOptions

URL = "http://127.0.0.1:4100"


def _sync(handler, call, **settings):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = FutureAGIClient(platform_token="synthetic", platform_base_url=URL, http_client=http, **settings)
    return call(client.sandboxes)


def _async(handler, call, **settings):
    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = AsyncFutureAGIClient(platform_token="synthetic", platform_base_url=URL, http_client=http, **settings)
        return await call(client.sandboxes)

    return asyncio.run(run())


CLIENTS = pytest.mark.parametrize("run", [_sync, _async], ids=["sync", "async"])


class _Server:
    """Keeps each request and answers with the next status (200 when none is left)."""

    def __init__(self, *statuses, headers=None):
        self.requests, self._statuses, self._headers = [], list(statuses), headers or {"retry-after": "0"}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status = self._statuses.pop(0) if self._statuses else 200
        return httpx.Response(status, json={"sandboxes": []}, headers=self._headers)


@CLIENTS
def test_the_time_limit_of_the_call_goes_before_the_one_of_the_client(run) -> None:
    server = _Server()
    run(server, lambda sandboxes: sandboxes.list(), timeout=7.0)
    run(server, lambda sandboxes: sandboxes.list(options=RequestOptions(timeout=0.2)), timeout=7.0)
    assert [request.extensions["timeout"]["read"] for request in server.requests] == [7.0, 0.2]


@CLIENTS
def test_a_call_keeps_the_connect_limit_of_the_client(run) -> None:
    server = _Server()
    options = RequestOptions(timeout=90)
    run(server, lambda sandboxes: sandboxes.list(options=options), timeout=httpx.Timeout(60, connect=30))
    run(server, lambda sandboxes: sandboxes.list(options=options))
    limits = [request.extensions["timeout"] for request in server.requests]
    assert [(limit["connect"], limit["read"]) for limit in limits] == [(30, 90), (10, 90)]


@CLIENTS
def test_a_read_is_sent_again_after_a_server_error(run) -> None:
    server = _Server(503, 429)
    assert run(server, lambda sandboxes: sandboxes.list()) == {"sandboxes": []}
    assert len(server.requests) == 3


@CLIENTS
def test_a_lost_connection_of_a_read_is_tried_again(run) -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("synthetic", request=request)
        return httpx.Response(200, json={"sandboxes": []})

    assert run(handler, lambda sandboxes: sandboxes.list()) == {"sandboxes": []}
    assert len(calls) == 2


@CLIENTS
@pytest.mark.parametrize(
    "settings, options, sent",
    [
        ({"max_retries": 0}, None, 1),
        ({"max_retries": 0}, RequestOptions(max_retries=1), 2),
        ({}, RequestOptions(max_retries=0), 1),
    ],
)
def test_max_retries_of_the_client_and_of_the_call(run, settings, options, sent) -> None:
    server = _Server(503, 503, 503)
    with pytest.raises(APIError):
        run(server, lambda sandboxes: sandboxes.list(options=options), **settings)
    assert len(server.requests) == sent


@CLIENTS
def test_a_change_is_not_sent_twice(run) -> None:
    server = _Server(503, 503)
    with pytest.raises(APIError):
        run(server, lambda sandboxes: sandboxes._api.snapshots_create("sb-1"))
    assert len(server.requests) == 1


@CLIENTS
def test_a_long_wait_named_by_the_server_is_left_to_the_caller(run) -> None:
    server = _Server(429, headers={"retry-after": "600"})
    with pytest.raises(APIError):
        run(server, lambda sandboxes: sandboxes.list())
    assert len(server.requests) == 1


@CLIENTS
def test_the_idempotency_key_and_the_scope_are_sent(run) -> None:
    server = _Server()
    options = RequestOptions(idempotency_key="key-1", headers={"X-Omega-Org": "org-2"})
    run(server, lambda sandboxes: sandboxes.list(options=options), organization_id="org-1", workspace_id="ws-1")
    headers = server.requests[0].headers
    assert headers["idempotency-key"] == "key-1"
    assert headers.get_list("x-omega-org") == ["org-2"]
    assert headers["x-omega-workspace"] == "ws-1"
    assert headers["authorization"] == "Bearer synthetic"


def test_a_printed_client_does_not_show_the_token() -> None:
    client = FutureAGIClient(platform_token="synthetic", platform_base_url=URL, extra_headers={"X-Extra": "private"})
    assert "synthetic" not in repr(client._sandbox_transport.config)
    assert "private" not in repr(client._sandbox_transport.config)
