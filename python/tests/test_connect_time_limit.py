"""The platform, gateway and fleet clients limit the time to open a connection separately from the wait for the answer."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fi.fleet import AsyncFleetClient, FleetClient
from fi.gateway import AgentCC, AsyncAgentCC, Timeout
from fi.platform import AsyncClient, Client, RequestOptions

KEYS = {"api_key": "synthetic-key", "secret_key": "synthetic-secret", "base_url": "https://api.example.invalid"}
MODELS = {"object": "list", "data": []}


def _limits(send, is_async: bool) -> tuple[float, float]:
    """(connect, read) of the one request that ``send(http client)`` makes."""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json=MODELS)

    transport = httpx.MockTransport(handler)
    if is_async:
        asyncio.run(send(httpx.AsyncClient(transport=transport)))
    else:
        send(httpx.Client(transport=transport))
    return seen[0]["connect"], seen[0]["read"]


BOTH = pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])


@BOTH
@pytest.mark.parametrize(
    "client, call, expected",
    [({}, None, (10, 60)), ({"timeout": 300}, None, (10, 300)), ({}, 2.5, (2.5, 2.5))],
    ids=["default", "long-request", "shorter-than-the-connect-limit"],
)
def test_platform(is_async, client, call, expected) -> None:
    cls = AsyncClient if is_async else Client
    options = RequestOptions(timeout=call)
    assert _limits(lambda http: cls(**KEYS, http_client=http, **client).request("GET", "/x/", options=options), is_async) == expected


@BOTH
@pytest.mark.parametrize(
    "timeout, expected",
    [(None, (10, 600)), (30, (10, 30)), (1, (1, 1)), (Timeout(connect=45, read=90, write=1, pool=1), (45, 90))],
    ids=["default", "number", "shorter-than-the-connect-limit", "own-limits"],
)
def test_gateway(is_async, timeout, expected) -> None:
    cls = AsyncAgentCC if is_async else AgentCC
    make = {"api_key": "synthetic-key", "base_url": "https://gateway.example.invalid", "timeout": timeout}
    assert _limits(lambda http: cls(**make, http_client=http).models.list(), is_async) == expected


@BOTH
def test_fleet(is_async) -> None:
    cls = AsyncFleetClient if is_async else FleetClient
    make = {"url": "https://console.example.invalid", "api_key": "synthetic-key"}
    assert _limits(lambda http: cls(**make, http_client=http).list(), is_async) == (10, 45)
