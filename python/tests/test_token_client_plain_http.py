"""The fleet client and the token-authenticated sandbox client follow the plain http rule of the other clients."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fi import AsyncFutureAGIClient, FutureAGIClient
from fi.fleet import AsyncFleetClient, FleetClient, FleetError
from fi.platform import Client
from fi.utils._http_guard import httpx_client_may_use_proxy

LOOPBACK = "http://127.0.0.1:9"
PLAIN = "http://console.example.invalid"
CODE = "insecure_http_origin"
CONNECTED = "no network in this test"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Stop every connection attempt, and report it as a connection error."""
    monkeypatch.delenv("FI_ALLOW_INSECURE_HTTP", raising=False)

    def refuse(*_args, **_kwargs):
        raise httpx.ConnectError(CONNECTED)

    async def refuse_async(*_args, **_kwargs):
        raise httpx.ConnectError(CONNECTED)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse_async)


def _fleet(url, **options):
    FleetClient(url=url, api_key="synthetic", max_retries=0, **options).list()


def _fleet_stream(url, **options):
    list(FleetClient(url=url, api_key="synthetic", max_retries=0, **options).stream_run("run-1"))


def _async_fleet(url, **options):
    asyncio.run(AsyncFleetClient(url=url, api_key="synthetic", max_retries=0, **options).list())


def _sandboxes(url, **options):
    make = {"platform_token": "synthetic", "platform_base_url": url, "allow_custom_base_url": True}
    FutureAGIClient(**make, **options).sandboxes.list()


def _async_sandboxes(url, **options):
    make = {"platform_token": "synthetic", "platform_base_url": url, "allow_custom_base_url": True}
    asyncio.run(AsyncFutureAGIClient(**make, **options).sandboxes.list())


SENDERS = pytest.mark.parametrize("send", [_fleet, _fleet_stream, _async_fleet, _sandboxes, _async_sandboxes])


@SENDERS
@pytest.mark.parametrize("options", [{}, {"allow_insecure_http": False}], ids=["default", "off"])
def test_a_key_is_not_sent_over_plain_http(send, options) -> None:
    with pytest.raises((ValueError, FleetError)) as caught:
        send(PLAIN, **options)
    assert caught.value.code == CODE
    assert "synthetic" not in str(caught.value)


@SENDERS
@pytest.mark.parametrize("url, options", [(PLAIN, {"allow_insecure_http": True}), (LOOPBACK, {}), ("https://console.example.invalid", {})])
def test_other_requests_are_sent(send, url, options) -> None:
    with pytest.raises(Exception, match=CONNECTED):
        send(url, **options)


def test_the_environment_opts_in(monkeypatch) -> None:
    monkeypatch.setenv("FI_ALLOW_INSECURE_HTTP", "1")
    with pytest.raises(FleetError, match=CONNECTED):
        _fleet(PLAIN)


def test_a_fleet_client_without_a_key_may_use_plain_http() -> None:
    with pytest.raises(FleetError, match=CONNECTED):
        FleetClient(url=PLAIN, api_key="", max_retries=0).list()


def test_the_platform_client_passes_its_opt_in_to_its_fleet_client() -> None:
    client = Client(api_key="synthetic", secret_key="synthetic", base_url=PLAIN, allow_insecure_http=True, max_retries=0)
    with pytest.raises(FleetError, match=CONNECTED):
        client.fleet.list()


def test_a_client_that_follows_redirects_takes_no_token_to_plain_http() -> None:
    seen: list[tuple[str, bool]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.scheme, "authorization" in request.headers))
        if request.url.scheme == "https":
            return httpx.Response(302, headers={"location": str(request.url.copy_with(scheme="http"))})
        return httpx.Response(200, json={"sandboxes": []})

    transport = httpx.MockTransport(handler)

    async def run() -> None:
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as http:
            await AsyncFutureAGIClient(**make, http_client=http).sandboxes.list()

    make = {"platform_token": "synthetic", "platform_base_url": "https://console.example.invalid", "allow_custom_base_url": True}
    with httpx.Client(transport=transport, follow_redirects=True) as http:
        FutureAGIClient(**make, http_client=http).sandboxes.list()
    asyncio.run(run())
    assert seen == [("https", True), ("http", False)] * 2


def test_plain_http_goes_through_no_environment_proxy(monkeypatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.invalid:3128")
    make = {"platform_token": "synthetic", "platform_base_url": LOOPBACK}
    for http in (
        FleetClient(url=LOOPBACK, api_key="synthetic")._http,
        AsyncFleetClient(url=LOOPBACK, api_key="synthetic")._http,
        FutureAGIClient(**make)._sandbox_transport._http,
        AsyncFutureAGIClient(**make)._sandbox_transport._http,
    ):
        assert not httpx_client_may_use_proxy(http, LOOPBACK)
