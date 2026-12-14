"""`AsyncSandbox.create(...)` / `.connect(...)` work both awaited and as `async with` targets (OME-1684).

The README and docs show `async with AsyncSandbox.create(...) as sbx:`; before OME-1684 `create` was a coroutine
function, so that form raised `TypeError: 'coroutine' object does not support the asynchronous context manager
protocol`. Both forms must work, with the same delete/close semantics as `async with await AsyncSandbox.create(...)`.
"""

from __future__ import annotations

import gc
import inspect
import sys
import warnings
from typing import Any, List, Tuple

import httpx
import pytest

import fi.sandbox._client as sandbox_client
from fi import AsyncFutureAGIClient
from fi.sandbox import AsyncSandbox, SandboxNotFoundError
from fi.sandbox._client import _AsyncSandboxCreation


def _api_error(status: int) -> sandbox_client.APIError:
    request = httpx.Request("GET", "http://127.0.0.1:9/workspace/sandboxes")
    response = httpx.Response(status, json={"detail": "err"}, request=request)
    return sandbox_client.APIError(f"HTTP {status}", response=response, body={"detail": "err"})


class _Transport:
    def __init__(self, *, missing: bool = False, fail_delete: bool = False) -> None:
        self.calls: List[Tuple[str, str, Any]] = []
        self.config = None
        self._missing = missing
        self._fail_delete = fail_delete

    async def raw(self, method: str, path: str, *, query=None, body=None, unwrap=None, decode="json", options=None):
        self.calls.append((method, path, body))
        if self._missing:
            raise _api_error(404)
        if method == "POST" and path == "/workspace/sandboxes":
            return {"sandbox": {"id": "sbx-1", "status": "running"}}
        if method == "GET" and path == "/workspace/sandboxes/sbx-1":
            return {"sandbox": {"id": "sbx-1", "status": "running"}}
        if method == "POST" and path == "/workspace/sandboxes/sbx-1/exec":
            return {"stdout": "42\n", "stderr": "", "exitCode": 0}
        if method == "DELETE" and path == "/workspace/sandboxes/sbx-1":
            if self._fail_delete:
                raise _api_error(500)
            return {"id": "sbx-1", "deleted": True}
        raise AssertionError(f"unexpected call {method} {path}")

    def methods(self) -> List[str]:
        return [m for m, _, _ in self.calls]


class _OwnedClient:
    """Stands in for the `AsyncClient()` that `AsyncSandbox.create/connect` build when no client is passed."""

    def __init__(self, transport: _Transport) -> None:
        self._transport = transport
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


@pytest.fixture
def owned(monkeypatch):
    """Patch the default client so the sandbox owns (and must close) it."""

    def make(**kw) -> Tuple[_Transport, _OwnedClient]:
        transport = _Transport(**kw)
        client = _OwnedClient(transport)
        monkeypatch.setattr(sandbox_client, "AsyncClient", lambda: client)
        return transport, client

    return make


async def test_await_create_returns_sandbox_and_leaves_lifecycle_to_caller(owned):
    transport, client = owned()

    sbx = await AsyncSandbox.create(template="python")
    assert isinstance(sbx, AsyncSandbox)
    assert sbx.id == "sbx-1"
    assert transport.methods() == ["POST"]
    assert client.closed == 0
    async with sbx:
        res = await sbx.exec("echo 42")
        assert res.stdout == "42\n"
    assert transport.methods() == ["POST", "POST", "DELETE"]
    assert client.closed == 1


async def test_async_with_create_deletes_and_closes_when_auto_delete(owned):
    transport, client = owned()
    async with AsyncSandbox.create(template="python") as sbx:
        assert isinstance(sbx, AsyncSandbox)
        assert sbx.id == "sbx-1"
        res = await sbx.commands.run("echo 42")
        assert res.exit_code == 0
        assert client.closed == 0
    assert transport.methods() == ["POST", "POST", "DELETE"]
    assert client.closed == 1


async def test_async_with_create_keeps_sandbox_when_auto_delete_false(owned):
    transport, client = owned()
    async with AsyncSandbox.create(template="python", auto_delete=False) as sbx:
        assert sbx.id == "sbx-1"
    assert "DELETE" not in transport.methods()
    assert client.closed == 1


async def test_exception_inside_block_still_deletes_and_closes(owned):
    transport, client = owned()
    with pytest.raises(ValueError, match="inside"):
        async with AsyncSandbox.create() as sbx:
            assert sbx.id == "sbx-1"
            raise ValueError("inside")
    assert transport.methods()[-1] == "DELETE"
    assert client.closed == 1


async def test_exception_inside_block_with_failing_delete_still_closes(owned):
    _, client = owned(fail_delete=True)
    with pytest.raises(sandbox_client.SandboxError):
        async with AsyncSandbox.create():
            pass
    assert client.closed == 1


async def test_create_failure_closes_client_and_propagates(owned):
    _, client = owned(missing=True)
    with pytest.raises(SandboxNotFoundError):
        async with AsyncSandbox.create():
            raise AssertionError("block must not run")
    assert client.closed == 1


async def test_connect_awaited_and_async_with_never_delete(owned):
    transport, client = owned()
    sbx = await AsyncSandbox.connect("sbx-1")
    assert sbx.id == "sbx-1"
    async with sbx:
        pass
    assert client.closed == 1

    transport, client = owned()
    async with AsyncSandbox.connect("sbx-1") as sbx:
        assert sbx.id == "sbx-1"
    assert transport.methods() == ["GET"]
    assert client.closed == 1


async def test_async_with_await_form_still_works(owned):
    transport, client = owned()
    async with await AsyncSandbox.create() as sbx:
        assert sbx.id == "sbx-1"
    assert transport.methods() == ["POST", "DELETE"]
    assert client.closed == 1


async def test_passed_in_client_is_not_closed():
    transport = _Transport()
    client = _OwnedClient(transport)
    async with AsyncSandbox.create(client=client) as sbx:
        assert sbx.id == "sbx-1"
    assert transport.methods() == ["POST", "DELETE"]
    assert client.closed == 0


def test_return_type_is_awaitable_and_async_context_manager():
    creation = AsyncSandbox.create()
    assert isinstance(creation, _AsyncSandboxCreation)
    assert hasattr(creation, "__await__")
    assert hasattr(creation, "__aenter__") and hasattr(creation, "__aexit__")
    assert hasattr(AsyncSandbox.connect("sbx-1"), "__aenter__")


def test_unused_creation_does_not_warn_or_send_requests(owned, monkeypatch):
    # A never-awaited coroutine warns from its finalizer, where Python routes the warning to
    # sys.unraisablehook (so warnings-as-errors alone cannot see it). Capture both channels.
    transport, _ = owned()
    unraisable = []
    monkeypatch.setattr(sys, "unraisablehook", lambda u: unraisable.append(u))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        creation = AsyncSandbox.create()
        conn = AsyncSandbox.connect("sbx-1")
        assert not inspect.iscoroutine(creation) and not inspect.iscoroutine(conn)
        assert creation._started is False and conn._started is False
        del creation, conn
        gc.collect()
    assert [str(w.message) for w in caught if issubclass(w.category, RuntimeWarning)] == []
    assert [repr(u.exc_value) for u in unraisable] == []
    assert transport.calls == []


def test_unused_check_detects_an_eager_coroutine(monkeypatch):
    # Self-check for the test above: an eager, never-awaited coroutine IS reported via sys.unraisablehook.
    unraisable = []
    monkeypatch.setattr(sys, "unraisablehook", lambda u: unraisable.append(u))

    async def eager():
        return None

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        coro = eager()
        del coro
        gc.collect()
    assert unraisable, "never-awaited coroutine warning was not observable; the unused-creation test is vacuous"


async def test_creation_cannot_be_used_twice(owned):
    owned()
    creation = AsyncSandbox.create(auto_delete=False)
    await creation
    with pytest.raises(RuntimeError, match="once"):
        await creation


async def test_async_futureagi_client_sandboxes_support_async_with():
    seen: List[Tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path.endswith("/workspace/sandboxes"):
            return httpx.Response(201, json={"sandbox": {"id": "sbx_a"}})
        if request.method == "GET" and request.url.path.endswith("/workspace/sandboxes/sbx_a"):
            return httpx.Response(200, json={"sandbox": {"id": "sbx_a"}})
        if request.method == "DELETE" and request.url.path.endswith("/workspace/sandboxes/sbx_a"):
            return httpx.Response(200, json={"deleted": True})
        return httpx.Response(404, json={"detail": "not found"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with AsyncFutureAGIClient(
        platform_base_url="http://127.0.0.1:8787",
        platform_token="tok_async_123",
        http_client=http,
    ) as client:
        async with client.sandboxes.create(body={"name": "x"}) as sbx:
            assert sbx.id == "sbx_a"
        assert seen[-1][0] == "DELETE"
        sbx = await client.sandboxes.create(body={"name": "y"}, auto_delete=False)
        assert sbx.id == "sbx_a"
        async with client.sandboxes.connect("sbx_a") as conn:
            assert conn.id == "sbx_a"
    assert [m for m, _ in seen] == ["POST", "DELETE", "POST", "GET"]


async def test_owned_platform_async_client_is_closed_with_aclose():
    # `fi.platform.AsyncClient` has `aclose()` but no `close()`; closing an owned one used to raise AttributeError.
    from fi.platform import AsyncClient

    from fi.sandbox._client import AsyncSandboxes, _aclose_client

    client = AsyncClient(api_key="k", secret_key="s", base_url="http://127.0.0.1:9")
    api = AsyncSandboxes(client)
    api._owns_client = True  # as when AsyncSandbox.create() builds the client itself
    await api.close()

    class SyncClose:
        closed = False

        def close(self):
            SyncClose.closed = True

    await _aclose_client(SyncClose())
    assert SyncClose.closed
    await _aclose_client(object())


async def test_async_futureagi_client_close_with_separate_sandbox_url_closes_both(monkeypatch):
    # Separate sandbox URL: the sandbox transport is a second fi.platform.AsyncClient (aclose only).
    from fi.platform import AsyncClient

    closed = []

    async def aclose(self):
        closed.append(self)

    monkeypatch.setattr(AsyncClient, "aclose", aclose)
    client = AsyncFutureAGIClient(
        api_key="k", secret_key="s", base_url="http://127.0.0.1:9", platform_base_url="http://127.0.0.1:10"
    )
    async with client:
        pass
