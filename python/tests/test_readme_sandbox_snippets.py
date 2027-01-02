"""Every Python Sandbox snippet in the READMEs and docs must run.

Each ```python fence in README.md, python/README.md and docs/ that uses `Sandbox`, `AsyncSandbox` or a client's
`.sandboxes` is executed as written against an in-process mock of the `/workspace/sandboxes` API (httpx transports
are patched, so nothing leaves the process). This is what caught `async with AsyncSandbox.create(...) as sbx:`
raising `TypeError` while the docs advertised it.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import inspect
import io
import json
import re
from pathlib import Path
from typing import List, Tuple

import httpx
import pytest

REPO = Path(__file__).resolve().parents[2]
SOURCES = [REPO / "README.md", REPO / "python" / "README.md", *sorted((REPO / "docs").rglob("*.md*"))]
# Fences may carry a title (the generated docs use "```python Python").
FENCE = re.compile(r"^```python[^\n]*\n(.*?)^```", re.S | re.M)
USES_SANDBOX = re.compile(r"\b(?:Async)?Sandbox\b|\.sandboxes\.")
# What the service takes in a create; it refuses any other field and template.
CREATE_FIELDS = {"name", "template", "image", "size", "limits", "network", "idleTtlSeconds", "metadata", "envs"}
TEMPLATES = {"base", "python-data", "node-web", "browser", "desktop", "omega-agent"}


def _snippets() -> List[Tuple[str, str]]:
    out = []
    for path in SOURCES:
        if not path.is_file():
            continue
        for i, src in enumerate(FENCE.findall(path.read_text(encoding="utf-8"))):
            if USES_SANDBOX.search(src):
                out.append((f"{path.relative_to(REPO)}#python-{i}", src))
    return out


SNIPPETS = _snippets()


def test_sandbox_snippets_cover_sync_and_async_with_forms():
    joined = "\n".join(src for _, src in SNIPPETS)
    assert SNIPPETS, "no Python sandbox snippets found; update this test"
    assert "async with AsyncSandbox.create(" in joined
    assert "await AsyncSandbox.create(" in joined
    assert "with client.sandboxes.create(" in joined


class _MockSandboxApi:
    def __init__(self) -> None:
        self.calls: List[Tuple[str, str]] = []
        self.origins: set = set()
        self.created = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.origins.add(f"{request.url.scheme}://{request.url.host}:{request.url.port}")
        self.calls.append((request.method, path))
        m = re.search(r"/workspace/sandboxes(?:/([^/]+))?(/exec)?/?$", path)
        if not m:
            return httpx.Response(404, json={"detail": f"unmocked {request.method} {path}"}, request=request)
        sb_id, is_exec = m.group(1), m.group(2)
        if request.method == "POST" and sb_id is None:
            body = json.loads(request.content or b"{}")
            assert body.keys() <= CREATE_FIELDS, body
            assert body.get("template", "base") in TEMPLATES, body
            self.created += 1
            return httpx.Response(201, json={"sandbox": {"id": f"sbx-doc-{self.created}"}}, request=request)
        if request.method == "POST" and is_exec:
            cmd = json.loads(request.content or b"{}").get("command", "")
            out = "42\n" if "6 * 7" in cmd else "hello\n"
            events = f"event: stdout\ndata: {json.dumps({'data': out})}\n\nevent: exit\ndata: {json.dumps({'exitCode': 0})}\n\n"
            return httpx.Response(200, text=events, headers={"content-type": "text/event-stream"}, request=request)
        if request.method == "GET" and sb_id:
            return httpx.Response(200, json={"sandbox": {"id": sb_id}}, request=request)
        if request.method == "DELETE" and sb_id:
            return httpx.Response(200, json={"id": sb_id, "deleted": True}, request=request)
        return httpx.Response(404, json={"detail": f"unmocked {request.method} {path}"}, request=request)


@pytest.fixture
def mock_api(monkeypatch):
    api = _MockSandboxApi()

    def sync_handle(self, request):
        return api.handle(request)

    async def async_handle(self, request):
        return api.handle(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sync_handle)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_handle)
    monkeypatch.setenv("FI_API_KEY", "doc-test-key")
    monkeypatch.setenv("FI_SECRET_KEY", "doc-test-secret")
    monkeypatch.setenv("FI_BASE_URL", "http://127.0.0.1:9")
    for name in ("OMEGA_BASE_URL", "FI_PLATFORM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    return api


@pytest.mark.parametrize("label, src", SNIPPETS, ids=[label for label, _ in SNIPPETS])
def test_sandbox_snippet_runs(label, src, mock_api):
    code = compile(src, label, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    namespace = {"__name__": "__readme__"}
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        result = eval(code, namespace)  # noqa: S307 - executing our own documentation
        if inspect.iscoroutine(result):
            asyncio.run(result)
    assert mock_api.created >= 1, f"{label} never created a sandbox"
    deletes = [c for c in mock_api.calls if c[0] == "DELETE"]
    assert len(deletes) == mock_api.created, f"{label} leaked sandboxes: {mock_api.calls}"
    assert "42" in stdout.getvalue()
    # The keys of an own server, which FI_BASE_URL names, go to no other address.
    assert mock_api.origins == {"http://127.0.0.1:9"}
