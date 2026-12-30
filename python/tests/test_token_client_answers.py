"""What the fleet client and the token-authenticated sandbox client do with answers that are not a result."""

from __future__ import annotations

import asyncio
import socket
import traceback

import httpx
import pytest
from fi import AsyncFutureAGIClient, FutureAGIClient
from fi.fleet import AsyncFleetClient, FleetClient, FleetError
from fi.platform import APIConnectionError, APIError, NotFoundError
from fi.sandbox import SandboxError, SandboxNotFoundError

URL = "http://127.0.0.1:4100"
TOKEN = "synthetic-token"


def _sandboxes(handler, call):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return call(FutureAGIClient(platform_token=TOKEN, platform_base_url=URL, http_client=http).sandboxes)


def _async_sandboxes(handler, call):
    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return await call(AsyncFutureAGIClient(platform_token=TOKEN, platform_base_url=URL, http_client=http).sandboxes)

    return asyncio.run(run())


def _fleet(handler, call):
    return call(FleetClient(url=URL, api_key=TOKEN, transport=httpx.MockTransport(handler)))


def _async_fleet(handler, call):
    async def run():
        result = call(AsyncFleetClient(url=URL, api_key=TOKEN, transport=httpx.MockTransport(handler)))
        return [event async for event in result] if hasattr(result, "__aiter__") else await result

    return asyncio.run(run())


SANDBOXES = pytest.mark.parametrize("run", [_sandboxes, _async_sandboxes], ids=["sync", "async"])
FLEET = pytest.mark.parametrize("run", [_fleet, _async_fleet], ids=["sync", "async"])


@SANDBOXES
@pytest.mark.parametrize("status, error", [(400, APIError), (404, NotFoundError), (503, APIError)])
def test_a_sandbox_refusal_keeps_its_status_and_message(run, status, error) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"message": "server words"})

    with pytest.raises(error) as caught:
        run(handler, lambda sandboxes: sandboxes.list())
    assert (caught.value.status_code, str(caught.value)) == (status, f"{status} server words")


@SANDBOXES
def test_a_route_the_server_lacks_is_named(run) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404, html="<!doctype html><title>Not Found</title>")

    with pytest.raises(NotFoundError, match="no route for GET /workspace/sandboxes") as caught:
        run(handler, lambda sandboxes: sandboxes.list())
    assert (caught.value.status_code, caught.value.body) == (404, "<!doctype html><title>Not Found</title>")


@SANDBOXES
def test_a_sandbox_that_is_not_there(run) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "no such sandbox"})

    with pytest.raises(SandboxNotFoundError, match="no such sandbox"):
        run(handler, lambda sandboxes: sandboxes.connect("sb-1"))


@pytest.mark.parametrize("status", [402, 409])
def test_a_refused_create_is_a_sandbox_error(status) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"message": "limit reached"})

    with pytest.raises(SandboxError, match="limit reached"):
        _sandboxes(handler, lambda sandboxes: sandboxes.create())


@SANDBOXES
def test_a_lost_sandbox_connection_is_an_sdk_error(run) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("synthetic failure", request=request)

    with pytest.raises(APIConnectionError, match="synthetic failure"):
        run(handler, lambda sandboxes: sandboxes.list())


def _moved(request: httpx.Request) -> httpx.Response:
    if request.url.path.startswith("/new/"):
        return httpx.Response(200, json={"sandboxes": [{"id": "sb-1"}]})
    return httpx.Response(307, headers={"location": f"{URL}/new{request.url.path}"})


def test_a_client_passed_in_follows_redirects_when_it_is_made_to() -> None:
    options = {"platform_token": TOKEN, "platform_base_url": URL}
    transport = httpx.MockTransport(_moved)

    async def run():
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as http:
            return await AsyncFutureAGIClient(**options, http_client=http).sandboxes.list()

    with httpx.Client(transport=transport, follow_redirects=True) as http:
        assert "sb-1" in str(FutureAGIClient(**options, http_client=http).sandboxes.list())
    assert "sb-1" in str(asyncio.run(run()))


def test_a_token_that_cannot_be_a_header_is_not_in_the_error() -> None:
    async def run(**options):
        await AsyncFutureAGIClient(**options).sandboxes.list()

    with socket.create_server(("127.0.0.1", 0)) as listener:
        options = {
            "platform_token": f"{TOKEN}\nx",
            "platform_base_url": f"http://127.0.0.1:{listener.getsockname()[1]}",
            "timeout": 5,
        }
        for call in (lambda: FutureAGIClient(**options).sandboxes.list(), lambda: asyncio.run(run(**options))):
            with pytest.raises(APIConnectionError, match="not valid HTTP") as caught:
                call()
            assert TOKEN not in "".join(traceback.format_exception(type(caught.value), caught.value, None))


ANSWERS = pytest.mark.parametrize(
    "answer",
    [
        lambda: httpx.Response(302, headers={"location": "https://login.example.invalid/"}),
        lambda: httpx.Response(200, html="<html>Sign in</html>"),
    ],
    ids=["redirect", "html"],
)


@SANDBOXES
@ANSWERS
def test_a_redirect_or_a_page_is_not_a_sandbox_list(run, answer) -> None:
    with pytest.raises(APIError):
        run(lambda _: answer(), lambda sandboxes: sandboxes.list())


@FLEET
@ANSWERS
@pytest.mark.parametrize(
    "call", [lambda fleet: fleet.list(), lambda fleet: fleet.runs(), lambda fleet: fleet.stream_run("run-1")], ids=["list", "runs", "stream"]
)
def test_a_redirect_or_a_page_is_not_a_fleet_answer(run, answer, call) -> None:
    def consume(fleet):
        result = call(fleet)
        return list(result) if hasattr(result, "__next__") else result

    with pytest.raises(FleetError, match="Check that the url") as caught:
        run(lambda _: answer(), consume)
    assert caught.value.code == "unexpected_answer"
