"""Where sandbox requests go: one rule for the clients, the `Sandbox` classes and the command line."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fi import AsyncFutureAGIClient, FutureAGIClient
from fi._cli.main import main
from fi.sandbox import AsyncSandbox, Sandbox

VARIABLES = (
    "FI_API_KEY", "FI_SECRET_KEY", "FI_BASE_URL", "OMEGA_BASE_URL", "FI_PLATFORM_BASE_URL", "FUTUREAGI_OMEGA_API_KEY",
    "FI_WORKSPACE_ID", "FI_ORGANIZATION_ID",
)  # fmt: skip
KEYS = {"api_key": "synthetic-key", "secret_key": "synthetic-secret"}
PLATFORM, OMEGA, BASE = "https://platform.example/sb", "https://omega.example/api", "https://base.example"


@pytest.fixture
def requests(monkeypatch) -> list[httpx.Request]:
    """Every request of the test. None leaves the process, and no address is set."""
    sent: list[httpx.Request] = []

    def answer(_, request):
        sent.append(request)
        return httpx.Response(200, json={"sandbox": {"id": "sb-1"}, "sandboxes": []}, request=request)

    async def answer_async(_, request):
        return answer(_, request)

    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", answer)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer_async)
    return sent


def _client(**settings) -> None:
    with FutureAGIClient(**settings) as client:
        client.sandboxes.connect("sb-1")


def _async_client(**settings) -> None:
    async def run():
        async with AsyncFutureAGIClient(**settings) as client:
            await client.sandboxes.connect("sb-1")

    asyncio.run(run())


def _async_class() -> None:
    async def run():
        async with AsyncSandbox.connect("sb-1"):
            pass

    asyncio.run(run())


CLIENTS = pytest.mark.parametrize("use", [_client, _async_client])
WITHOUT_ARGUMENTS = pytest.mark.parametrize(
    "use",
    [_client, _async_client, lambda: Sandbox.connect("sb-1"), _async_class, lambda: main(["sandbox", "get", "sb-1"])],
    ids=["client", "async client", "Sandbox", "AsyncSandbox", "command line"],
)


@CLIENTS
@pytest.mark.parametrize(
    "arguments, address",
    [
        ({"platform_base_url": f"{PLATFORM}/", "base_url": BASE}, PLATFORM),
        ({"base_url": BASE}, f"{BASE}/omega/api"),
        ({"base_url": f"{BASE}/omega/api/"}, f"{BASE}/omega/api"),
    ],
)
def test_an_address_in_the_code_goes_before_the_environment(use, requests, monkeypatch, arguments, address) -> None:
    for name in ("FI_BASE_URL", "OMEGA_BASE_URL", "FI_PLATFORM_BASE_URL"):
        monkeypatch.setenv(name, "https://environment.example")
    use(**KEYS, **arguments)
    assert [str(request.url) for request in requests] == [f"{address}/workspace/sandboxes/sb-1"]


@WITHOUT_ARGUMENTS
@pytest.mark.parametrize(
    "environment, address",
    [
        ({"FI_PLATFORM_BASE_URL": PLATFORM, "OMEGA_BASE_URL": OMEGA, "FI_BASE_URL": BASE}, PLATFORM),
        ({"OMEGA_BASE_URL": OMEGA, "FI_BASE_URL": BASE}, OMEGA),
        ({"FI_BASE_URL": BASE}, f"{BASE}/omega/api"),
        ({"FI_BASE_URL": f"{BASE}/omega/api"}, f"{BASE}/omega/api"),
        ({"OMEGA_BASE_URL": " "}, "https://api.futureagi.com/omega/api"),
        ({}, "https://api.futureagi.com/omega/api"),
    ],
)
def test_the_environment_means_the_same_everywhere(use, requests, monkeypatch, environment, address) -> None:
    monkeypatch.setenv("FI_API_KEY", KEYS["api_key"])
    monkeypatch.setenv("FI_SECRET_KEY", KEYS["secret_key"])
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    use()
    assert [str(request.url) for request in requests] == [f"{address}/workspace/sandboxes/sb-1"]
    assert requests[0].headers["x-api-key"] == KEYS["api_key"]


@WITHOUT_ARGUMENTS
def test_the_token_and_the_scope_of_the_environment(use, requests, monkeypatch) -> None:
    monkeypatch.setenv("FUTUREAGI_OMEGA_API_KEY", "synthetic-token")
    monkeypatch.setenv("OMEGA_BASE_URL", "http://127.0.0.1:8787")
    monkeypatch.setenv("FI_ORGANIZATION_ID", "org-1")
    use()
    assert str(requests[0].url) == "http://127.0.0.1:8787/workspace/sandboxes/sb-1"
    assert requests[0].headers["authorization"] == "Bearer synthetic-token"
    assert requests[0].headers["x-omega-org"] == "org-1"


@CLIENTS
def test_a_token_needs_an_address(use, requests) -> None:
    with pytest.raises(ValueError, match="missing_base_url"):
        use(platform_token="synthetic-token")


def test_other_platform_calls_keep_the_address_of_the_platform(requests, monkeypatch) -> None:
    monkeypatch.setenv("FI_BASE_URL", BASE)
    with FutureAGIClient(**KEYS) as client:
        client.request("GET", "/model-hub/x")
    assert str(requests[0].url) == f"{BASE}/model-hub/x"
