"""Where the fleet client and the token-authenticated sandbox client send a key over plain http."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fi import AsyncFutureAGIClient, FutureAGIClient
from fi.fleet import AsyncFleetClient, FleetClient, FleetError
from fi.platform import Client
from fi.utils import _http_guard

LOOPBACK = "http://127.0.0.1:9"
PRIVATE = "http://console.internal:4100"
PUBLIC = "http://console.example.invalid"
CODE = "insecure_http_origin"
CONNECTED = "no network in this test"
PRIVATE_HOSTS = [
    "10.1.2.3", "172.16.0.1", "172.31.255.254", "192.168.1.20", "[fd00::1]",
    "console", "omega-console", "omega_server", "a_b", "_console", "console.internal", "agent_server.corp.internal",
    "host.docker.internal", "nas.home.arpa",
    "console.team.svc", "console.team.svc.cluster.local",
]  # fmt: skip
PUBLIC_HOSTS = [
    "8.8.8.8", "172.32.0.1", "100.64.0.1", "169.254.1.1", "[2001:db8::1]", "0.0.0.0", "[::ffff:10.0.0.1]",
    "console.example.invalid", "internal.example.invalid", "console.svc", "console.local", "fleet.local",
    "console.internal.", "10.1", "0x0a000001", "console_a.example.invalid", "console.team", "user@console.internal",
]  # fmt: skip


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Stop every connection attempt, and report it as a connection error."""
    monkeypatch.delenv("FI_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.setattr(_http_guard, "_warned_hosts", set())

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
def test_a_key_is_not_sent_over_plain_http_to_a_public_host(send, options) -> None:
    with pytest.raises((ValueError, FleetError)) as caught:
        send(PUBLIC, **options)
    assert caught.value.code == CODE
    assert "FI_ALLOW_INSECURE_HTTP=1" in str(caught.value)
    assert "synthetic" not in str(caught.value)


@SENDERS
@pytest.mark.parametrize("url, options", [(PUBLIC, {"allow_insecure_http": True}), (LOOPBACK, {}), ("https://console.example.invalid", {})])
def test_other_requests_are_sent_without_a_warning(send, url, options, caplog) -> None:
    with pytest.raises(Exception, match=CONNECTED):
        send(url, **options)
    assert caplog.records == []


@SENDERS
def test_a_private_host_gets_the_key_with_one_warning(send, caplog) -> None:
    for _ in range(2):
        with pytest.raises(Exception, match=CONNECTED):
            send(PRIVATE)
    (warning,) = caplog.records
    assert (warning.levelname, "console.internal" in warning.getMessage()) == ("WARNING", True)
    assert "synthetic" not in warning.getMessage()


def test_the_opt_in_stops_the_warning(monkeypatch, caplog) -> None:
    monkeypatch.setenv("FI_ALLOW_INSECURE_HTTP", "1")
    for url in (PRIVATE, PUBLIC):
        with pytest.raises(FleetError, match=CONNECTED):
            _fleet(url)
    assert caplog.records == []


@pytest.mark.parametrize("host", PRIVATE_HOSTS)
def test_private_hosts(host) -> None:
    with pytest.raises(FleetError, match=CONNECTED):
        _fleet(f"http://{host}:4100")


@pytest.mark.parametrize("host", PUBLIC_HOSTS)
def test_hosts_that_are_not_private(host) -> None:
    with pytest.raises(FleetError) as caught:
        _fleet(f"http://{host}:4100")
    assert caught.value.code == CODE


def test_a_fleet_client_without_a_key_may_use_plain_http() -> None:
    with pytest.raises(FleetError, match=CONNECTED):
        FleetClient(url=PUBLIC, api_key="", max_retries=0).list()


def test_a_key_of_the_client_passed_in_counts() -> None:
    http = httpx.Client(headers={"Authorization": "Bearer synthetic"})
    with pytest.raises(FleetError) as caught:
        FleetClient(url=PUBLIC, api_key="", http_client=http, max_retries=0).list()
    assert caught.value.code == CODE


def test_a_transport_without_a_url_is_used_as_given(monkeypatch) -> None:
    """Such as a unix socket. The URL is then a name the client makes up."""
    for name in ("OMEGA_CONSOLE_URL", "OMEGA_SERVER_URL"):
        monkeypatch.delenv(name, raising=False)

    async def run() -> None:
        transport = httpx.AsyncHTTPTransport(uds="/tmp/synthetic.sock")
        await AsyncFleetClient(api_key="synthetic", transport=transport, max_retries=0).list()

    with pytest.raises(FleetError, match=CONNECTED):
        FleetClient(api_key="synthetic", transport=httpx.HTTPTransport(uds="/tmp/synthetic.sock"), max_retries=0).list()
    with pytest.raises(FleetError, match=CONNECTED):
        asyncio.run(run())


def test_the_platform_client_passes_its_opt_in_to_its_fleet_client(monkeypatch) -> None:
    monkeypatch.setenv("OMEGA_CONSOLE_URL", PUBLIC)
    monkeypatch.setenv("OMEGA_API_KEY", "synthetic")
    client = Client(api_key="synthetic", secret_key="synthetic", allow_insecure_http=True, max_retries=0)
    with pytest.raises(FleetError, match=CONNECTED):
        client.fleet.list()


def test_the_environment_proxy_is_still_used(monkeypatch) -> None:
    for name in ("NO_PROXY", "no_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.invalid:3128")
    make = {"platform_token": "synthetic", "platform_base_url": LOOPBACK}
    for http in (
        FleetClient(url=PRIVATE, api_key="synthetic")._http,
        AsyncFleetClient(url=PRIVATE, api_key="synthetic")._http,
        FutureAGIClient(**make)._sandbox_transport._http,
        AsyncFutureAGIClient(**make)._sandbox_transport._http,
    ):
        assert _http_guard.httpx_client_may_use_proxy(http, PRIVATE)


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
