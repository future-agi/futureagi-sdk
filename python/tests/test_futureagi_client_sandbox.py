"""Tests for FutureAGIClient / AsyncFutureAGIClient and Sandbox SDK/CLI parity."""

from __future__ import annotations

import copy
import json
import subprocess
import sys

import httpx
import pytest

import fi
from fi import AsyncFutureAGIClient, FutureAGIClient
from fi.futureagi_async_client import AsyncFutureAGIClient as ModAsyncFutureAGIClient
from fi.futureagi_client import FutureAGIClient as ModFutureAGIClient
from fi.sandbox import (
    AsyncSandbox,
    CommandFailedError,
    CommandIncompleteError,
    CommandResult,
    ExecResult,
    Sandbox,
    SandboxConnectionError,
    SandboxError,
)


def test_public_exports_and_namespace_extension():
    assert FutureAGIClient is ModFutureAGIClient
    assert AsyncFutureAGIClient is ModAsyncFutureAGIClient
    assert fi.Sandbox is Sandbox
    assert fi.AsyncSandbox is AsyncSandbox
    assert CommandResult is ExecResult
    assert issubclass(SandboxConnectionError, SandboxError)
    assert issubclass(CommandIncompleteError, SandboxError)
    assert issubclass(CommandFailedError, SandboxError)


@pytest.mark.parametrize("client_class", [FutureAGIClient, AsyncFutureAGIClient])
def test_a_client_can_be_copied(client_class):
    client = client_class(api_key="k", secret_key="s", base_url="http://127.0.0.1:9")
    found = copy.copy(client)
    assert found.datasets is client.datasets
    assert found._transport is client._transport  # `Sandboxes(client)` reads it
    assert copy.copy(client.sandboxes).list == client.sandboxes.list
    token_client = copy.copy(client_class(platform_token="t", platform_base_url="http://127.0.0.1:9"))
    for copied in (found, token_client):
        with pytest.raises(AttributeError, match="no attribute 'nope'"):
            copied.nope


def test_sync_futureagi_client_hosted_sandboxes_create_run_delete():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, str(request.url), dict(request.headers), body))
        if request.method == "POST" and request.url.path.endswith("/workspace/sandboxes"):
            return httpx.Response(201, json={"sandbox": {"id": "sbx_sync_1", "name": "hello"}})
        if request.method == "POST" and request.url.path.endswith("/workspace/sandboxes/sbx_sync_1/exec"):
            return httpx.Response(200, json={"stdout": "hello from sandbox\n", "stderr": "", "exit_code": 0})
        if request.method == "DELETE" and request.url.path.endswith("/workspace/sandboxes/sbx_sync_1"):
            return httpx.Response(200, json={"id": "sbx_sync_1", "deleted": True})
        return httpx.Response(404, json={"detail": "not found"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with FutureAGIClient(
        api_key="test-key",
        secret_key="test-secret",
        platform_base_url="http://127.0.0.1:8787/omega/api",
        http_client=http,
    ) as client:
        with client.sandboxes.create(body={"name": "hello"}) as sbx:
            assert sbx.id == "sbx_sync_1"
            res = sbx.commands.run("echo hello from sandbox")
            assert res.stdout == "hello from sandbox\n"
            assert res.exit_code == 0

    assert len(seen) == 3
    assert seen[0][0] == "POST"
    assert seen[0][3] == {"name": "hello"}
    assert seen[1][3] == {"command": "echo hello from sandbox"}
    assert seen[2][0] == "DELETE"


def test_sync_futureagi_client_selfhost_bearer_guard_and_connect():
    with pytest.raises(ValueError, match="allow_custom_base_url"):
        FutureAGIClient(
            platform_base_url="https://ee.example.internal:8787",
            platform_token="tok_selfhost_123",
        )

    seen_headers = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.method == "GET" and request.url.path.endswith("/workspace/sandboxes/sbx_sh_1"):
            return httpx.Response(200, json={"sandbox": {"id": "sbx_sh_1", "status": "running"}})
        return httpx.Response(404, json={"detail": "missing"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with FutureAGIClient(
        platform_base_url="https://ee.example.internal:8787",
        platform_token="tok_selfhost_123",
        workspace_id="ws_1",
        organization_id="org_1",
        allow_custom_base_url=True,
        http_client=http,
    ) as client:
        sbx = client.sandboxes.connect("sbx_sh_1")
        assert sbx.id == "sbx_sh_1"

    assert seen_headers[0]["authorization"] == "Bearer tok_selfhost_123"
    assert seen_headers[0]["x-omega-workspace"] == "ws_1"
    assert seen_headers[0]["x-omega-org"] == "org_1"


@pytest.mark.asyncio
async def test_async_futureagi_client_selfhost_sandboxes():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/workspace/sandboxes"):
            return httpx.Response(201, json={"sandbox": {"id": "sbx_async_1"}})
        if request.method == "POST" and request.url.path.endswith("/workspace/sandboxes/sbx_async_1/exec"):
            return httpx.Response(200, json={"stdout": "42\n", "stderr": "", "exitCode": 0})
        if request.method == "DELETE" and request.url.path.endswith("/workspace/sandboxes/sbx_async_1"):
            return httpx.Response(200, json={"deleted": True})
        return httpx.Response(404, json={"detail": "not found"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with AsyncFutureAGIClient(
        platform_base_url="http://127.0.0.1:8787",
        platform_token="tok_async_123",
        http_client=http,
    ) as client:
        async with await client.sandboxes.create(body={"name": "async-hello"}) as sbx:
            res = await sbx.commands.run("python3 -c \"print(6 * 7)\"")
            assert res.stdout == "42\n"
            assert res.exit_code == 0


def test_futureagi_sandbox_cli_help():
    proc = subprocess.run(
        [sys.executable, "-m", "fi._cli", "sandbox", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "create" in proc.stdout
    assert "exec" in proc.stdout
