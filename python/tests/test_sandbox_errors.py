"""Which error a sandbox call raises, and what is still running after it."""

from __future__ import annotations

import asyncio
import pickle

import httpx
import pytest
from fi import AsyncFutureAGIClient, FutureAGIClient
from fi._cli import sandbox as commands
from fi._cli.main import main
from fi.platform import AsyncClient, Client, RequestOptions
from fi.sandbox import (
    AsyncSandbox,
    AsyncSandboxes,
    Sandbox,
    SandboxConnectionError,
    Sandboxes,
    SandboxError,
    SandboxHibernatedError,
    SandboxNotFoundError,
)

URL = "http://127.0.0.1:4100/omega/api"
KEYS = {"api_key": "synthetic-key", "secret_key": "synthetic-secret"}


def _refusal(status: int, message: str, **detail) -> tuple[int, dict]:
    error = {"code": "conflict", "message": message, "detail": detail}
    return status, {"error": error, "code": "conflict", "message": message}


class _Service:
    """Answers the named routes with `answers`, in turn, and each other one with a sandbox."""

    def __init__(self, **answers) -> None:
        self.answers, self.requests, self.restored = answers, [], 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        verb = request.method if request.method != "POST" else request.url.path.rpartition("/")[2]
        self.requests.append(verb)
        planned = self.answers.get(verb)
        if planned:
            answer = planned.pop(0)
            if answer == "lost":
                raise httpx.ReadError("synthetic loss", request=request)
            if isinstance(answer, Exception):
                raise answer
            if answer is not None:
                return httpx.Response(answer[0], json=answer[1])
        self.restored += verb == "restore"
        return httpx.Response(200, json={"id": "sn-1"} if verb == "snapshots" else {"sandbox": {"id": f"sb-{self.restored}"}})


async def _sync(service, call):
    """Run `call` with a synchronous sandbox, in the form of the asynchronous one."""
    http = httpx.Client(transport=httpx.MockTransport(service))
    return call(Sandbox("sb-0", Sandboxes(Client(**KEYS, base_url=URL, http_client=http, max_retries=0))))


async def _async(service, call):
    http = httpx.AsyncClient(transport=httpx.MockTransport(service))
    return await call(AsyncSandbox("sb-0", AsyncSandboxes(AsyncClient(**KEYS, base_url=URL, http_client=http, max_retries=0))))


RUNNERS = pytest.mark.parametrize("run", [_sync, _async], ids=["sync", "async"])


@RUNNERS
@pytest.mark.parametrize(
    "route, call",
    [
        ("exec", lambda sandbox: sandbox.exec("ls")),
        ("GET", lambda sandbox: sandbox.logs()),
        ("DELETE", lambda sandbox: sandbox.delete()),
        ("hibernate", lambda sandbox: sandbox.pause()),
        ("resume", lambda sandbox: sandbox.resume()),
        ("snapshots", lambda sandbox: sandbox.fork()),
        ("restore", lambda sandbox: sandbox.fork("sn-1")),
    ],
)
def test_a_lost_connection_is_a_sandbox_error(run, route, call) -> None:
    with pytest.raises(SandboxConnectionError, match="sandbox sb-0.*: synthetic loss"):
        asyncio.run(run(_Service(**{route: ["lost"]}), call))


@RUNNERS
@pytest.mark.parametrize("loss", [httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ReadError])
def test_a_loss_without_a_text_is_named(run, loss) -> None:
    with pytest.raises(SandboxConnectionError, match=f"^sandbox sb-0: {loss.__name__}$"):
        asyncio.run(run(_Service(exec=[loss("")]), lambda sandbox: sandbox.exec("ls")))


@pytest.mark.parametrize("credentials", [KEYS, {"platform_token": "synthetic-token"}], ids=["keys", "token"])
def test_a_time_limit_of_an_async_command(credentials) -> None:
    """With the real network client of httpx, whose async time limits have no text."""

    async def never(reader, writer):
        await reader.read()
        writer.close()

    async def run():
        async with await asyncio.start_server(never, "127.0.0.1", 0) as server:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/omega/api"
            async with AsyncFutureAGIClient(**credentials, platform_base_url=url, max_retries=0) as client:
                await client.sandboxes.connect("sb-1", options=RequestOptions(timeout=0.2))

    with pytest.raises(SandboxConnectionError, match="^sandbox sb-1: ReadTimeout$"):
        asyncio.run(run())


def _create(**settings):
    return FutureAGIClient(**settings).sandboxes.create


def _connect(**settings):
    return lambda: FutureAGIClient(**settings).sandboxes.connect("sb-1")


@pytest.mark.parametrize("credentials", [KEYS, {"platform_token": "synthetic-token"}], ids=["keys", "token"])
@pytest.mark.parametrize("make", [_create, _connect])
def test_a_client_that_cannot_connect(credentials, make) -> None:
    http = httpx.Client(transport=httpx.MockTransport(_Service(sandboxes=["lost"], GET=["lost"])))
    with pytest.raises(SandboxConnectionError, match="synthetic loss"):
        make(**credentials, platform_base_url=URL, http_client=http, max_retries=0)()


def test_the_other_ways_to_open_a_sandbox_without_a_connection() -> None:
    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(_Service(sandboxes=["lost"] * 2, GET=["lost"] * 3)))
        settings = {**KEYS, "http_client": http, "max_retries": 0}
        client = AsyncClient(**settings, base_url=URL)
        sandboxes = AsyncFutureAGIClient(**settings, platform_base_url=URL).sandboxes
        for call in (
            sandboxes.create,
            lambda: sandboxes.connect("sb-1"),
            lambda: AsyncSandbox.create(client=client),
            lambda: AsyncSandbox.connect("sb-1", client=client),
            lambda: AsyncSandbox.templates(client=client),
        ):
            with pytest.raises(SandboxConnectionError, match="synthetic loss"):
                await call()

    asyncio.run(run())
    http = httpx.Client(transport=httpx.MockTransport(_Service(sandboxes=["lost"], GET=["lost"] * 2)))
    client = Client(**KEYS, base_url=URL, http_client=http, max_retries=0)
    for call in (
        lambda: Sandbox.create(client=client),
        lambda: Sandbox.connect("sb-1", client=client),
        lambda: Sandbox.templates(client=client),
    ):
        with pytest.raises(SandboxConnectionError, match="synthetic loss"):
            call()


@RUNNERS
@pytest.mark.parametrize(
    "answer, error",
    [
        (_refusal(409, "Sandbox is hibernated and could not resume.", state="hibernated"), SandboxHibernatedError),
        ((409, {"message": "Sandbox is hibernated"}), SandboxHibernatedError),
        (_refusal(409, "Sandbox is destroyed. Resume a hibernated sandbox with /resume.", state="destroyed"), SandboxError),
        (_refusal(409, "4 active sandboxes (the limit is 4). Hibernate or destroy one first.", limit=4), SandboxError),
        (_refusal(404, "Sandbox not found."), SandboxNotFoundError),
    ],
)
def test_the_error_of_a_refusal(run, answer, error) -> None:
    with pytest.raises(SandboxError) as caught:
        asyncio.run(run(_Service(exec=[answer]), lambda sandbox: sandbox.exec("ls")))
    assert type(caught.value) is error


@RUNNERS
@pytest.mark.parametrize("answer", ["lost", _refusal(409, "the limit is 4"), (200, {})])
def test_a_fork_that_fails_half_way_names_the_copies(run, answer) -> None:
    with pytest.raises(SandboxError, match=r"2 of 4 copies, still running: sb-1, sb-2") as caught:
        asyncio.run(run(_Service(restore=[None, None, answer]), lambda sandbox: sandbox.fork(count=4)))
    assert [copy.id for copy in caught.value.copies] == ["sb-1", "sb-2"]
    sent = pickle.loads(pickle.dumps(caught.value))
    assert (type(sent), str(sent), sent.copies) == (type(caught.value), str(caught.value), ())


@RUNNERS
def test_a_fork_without_any_copy(run) -> None:
    service = _Service(restore=[_refusal(409, "the limit is 4")])
    with pytest.raises(SandboxError) as caught:
        asyncio.run(run(service, lambda sandbox: sandbox.fork(count=2)))
    assert caught.value.copies == () and "copies" not in str(caught.value)


def test_the_copies_of_a_failed_fork_can_be_deleted() -> None:
    http = httpx.Client(transport=httpx.MockTransport(_Service(restore=[None, "lost"])))
    with pytest.raises(SandboxConnectionError) as caught:
        Sandbox("sb-0", Sandboxes(Client(**KEYS, base_url=URL, http_client=http))).fork(count=2)
    assert [copy.delete() for copy in caught.value.copies]


def test_the_command_line_names_the_copies_of_a_failed_fork(monkeypatch, capsys) -> None:
    http = httpx.Client(transport=httpx.MockTransport(_Service(restore=[None, _refusal(409, "the limit is 4")])))
    monkeypatch.setattr(commands, "_build_api", lambda _: Sandboxes(Client(**KEYS, base_url=URL, http_client=http)))
    assert main(["sandbox", "fork", "sb-0", "--count", "2"]) == 1
    assert "still running: sb-1" in capsys.readouterr().err


def _block(service, body):
    http = httpx.Client(transport=httpx.MockTransport(service))
    with FutureAGIClient(**KEYS, platform_base_url=URL, http_client=http, max_retries=0) as client:
        with client.sandboxes.create():
            body()


def _async_block(service, body):
    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(service))
        async with AsyncFutureAGIClient(**KEYS, platform_base_url=URL, http_client=http, max_retries=0) as client:
            async with client.sandboxes.create():
                body()

    asyncio.run(run())


@pytest.mark.parametrize("block", [_block, _async_block], ids=["sync", "async"])
def test_a_failed_delete_does_not_hide_the_error_of_the_block(block) -> None:
    def fail():
        raise LookupError("mine")

    with pytest.warns(RuntimeWarning, match="sandbox sb-0 may still be running"), pytest.raises(LookupError, match="mine"):
        block(_Service(DELETE=["lost"]), fail)
    with pytest.raises(SandboxConnectionError):
        block(_Service(DELETE=["lost"]), lambda: None)
