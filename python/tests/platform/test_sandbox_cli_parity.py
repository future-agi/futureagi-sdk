"""Unit tests for sandbox CLI parity (logs --follow, fork, templates, pause) & sync/async client."""

from __future__ import annotations

import asyncio
import io
import json
from typing import Any, Callable, Dict, List

import httpx
import pytest
from fi._cli import build_parser
from fi._cli import sandbox as cli_sandbox
from fi.platform import AsyncClient, Client
from fi.sandbox import (
    AsyncSandbox,
    AsyncSandboxes,
    Sandbox,
    Sandboxes,
    SandboxNotFoundError,
)


def _mock_sandbox_api(
    *,
    activity_pages: List[Dict[str, Any]] | None = None,
    templates_payload: Dict[str, Any] | None = None,
) -> tuple[Callable[[httpx.Request], httpx.Response], List[tuple[str, str]]]:
    calls: List[tuple[str, str]] = []
    pages = list(
        activity_pages
        or [
            {
                "activity": [
                    {"id": "e2", "timestamp": "2026-12-09T10:00:02Z", "event": "exec", "message": "done"},
                    {"id": "e1", "timestamp": "2026-12-09T10:00:01Z", "event": "start", "message": "boot"},
                ],
                "cursor": "cur-1",
            }
        ]
    )
    page_idx = 0
    fork_counter = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal page_idx, fork_counter
        path = request.url.path
        calls.append((request.method, path))
        if request.method == "GET" and path == "/workspace/sandboxes/settings":
            body = templates_payload or {
                "capabilities": {
                    "templates": [{"id": "python-3.12"}, {"id": "node-22"}],
                    "sizes": [{"id": "small"}, {"id": "large"}],
                }
            }
            return httpx.Response(200, json=body)
        if request.method == "GET" and path == "/workspace/sandboxes/sbx-1/activity":
            payload = pages[min(page_idx, len(pages) - 1)]
            page_idx += 1
            return httpx.Response(200, json=payload)
        if request.method == "POST" and path == "/workspace/sandboxes/sbx-1/snapshots":
            return httpx.Response(200, json={"snapshot": {"id": "snap-auto-1"}})
        if request.method == "POST" and path.startswith("/workspace/sandboxes/sbx-1/snapshots/") and path.endswith("/restore"):
            fork_counter += 1
            return httpx.Response(200, json={"sandbox": {"id": f"sbx-fork-{fork_counter}", "status": "running"}})
        if request.method == "POST" and path == "/workspace/sandboxes/sbx-1/hibernate":
            return httpx.Response(200, json={"id": "sbx-1", "status": "hibernated"})
        if request.method == "POST" and path == "/workspace/sandboxes/sbx-1/resume":
            return httpx.Response(200, json={"id": "sbx-1", "status": "running"})
        if request.method == "GET" and path == "/workspace/sandboxes/missing-sbx/activity":
            return httpx.Response(404, json={"message": "sandbox missing-sbx with secret-val-999 not found"})
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    return handler, calls


def test_sync_sandbox_logs_ordering_fork_pause_templates_and_redaction() -> None:
    handler, calls = _mock_sandbox_api()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="api-key-1234", secret_key="secret-val-999", base_url="https://api.example.com", http_client=http)
        api = Sandboxes(client)
        sb = Sandbox("sbx-1", api)

        # logs: chronologically ordered even if backend returns reverse order
        page = sb.logs()
        assert [e["id"] for e in page["activity"]] == ["e1", "e2"]
        assert page["cursor"] == "cur-1"

        # fork without snapshot takes one first, then restores count times
        copies = sb.fork(count=2)
        assert [c.id for c in copies] == ["sbx-fork-1", "sbx-fork-2"]
        assert ("POST", "/workspace/sandboxes/sbx-1/snapshots") in calls
        assert calls.count(("POST", "/workspace/sandboxes/sbx-1/snapshots/snap-auto-1/restore")) == 2

        # fork with explicit snapshot skips snapshot creation
        copies2 = sb.fork("snap-explicit", count=1)
        assert [c.id for c in copies2] == ["sbx-fork-3"]
        assert ("POST", "/workspace/sandboxes/sbx-1/snapshots/snap-explicit/restore") in calls

        # invalid count rejected
        with pytest.raises(ValueError, match="1 and 10"):
            sb.fork(count=0)
        with pytest.raises(ValueError, match="1 and 10"):
            sb.fork(count=11)

        # pause aliases hibernate
        paused = sb.pause()
        assert paused["status"] == "hibernated"
        assert ("POST", "/workspace/sandboxes/sbx-1/hibernate") in calls

        # templates discovery
        catalog = Sandbox.templates(client=client)
        assert [t["id"] for t in catalog["templates"]] == ["python-3.12", "node-22"]
        assert [s["id"] for s in catalog["sizes"]] == ["small", "large"]

        # secret redaction in error context
        missing = Sandbox("missing-sbx", api)
        with pytest.raises(SandboxNotFoundError) as exc_info:
            missing.logs()
        assert "secret-val-999" not in str(exc_info.value)
        assert "[REDACTED]" in str(exc_info.value)


def test_async_sandbox_logs_fork_pause_templates() -> None:
    handler, calls = _mock_sandbox_api()

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = AsyncClient(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
            api = AsyncSandboxes(client)
            sb = AsyncSandbox("sbx-1", api)

            page = await sb.logs()
            assert [e["id"] for e in page["activity"]] == ["e1", "e2"]

            copies = await sb.fork("snap-async", count=2)
            assert [c.id for c in copies] == ["sbx-fork-1", "sbx-fork-2"]

            paused = await sb.pause()
            assert paused["status"] == "hibernated"

            catalog = await AsyncSandbox.templates(client=client)
            assert len(catalog["templates"]) == 2
            assert ("POST", "/workspace/sandboxes/sbx-1/hibernate") in calls

    asyncio.run(_run())


def test_cli_logs_follow_preserves_overlap_and_stops_on_interrupt() -> None:
    # Page 1 has two identical id-less entries at same timestamp + id "e1"
    # Page 2 overlaps with those exact entries and adds one new id-less entry + id "e2"
    pages = [
        {
            "activity": [
                {"id": "e1", "timestamp": "2026-12-09T10:00:01Z", "event": "start"},
                {"timestamp": "2026-12-09T10:00:02Z", "event": "tick"},
                {"timestamp": "2026-12-09T10:00:02Z", "event": "tick"},
            ],
            "cursor": "c1",
        },
        {
            "activity": [
                {"id": "e1", "timestamp": "2026-12-09T10:00:01Z", "event": "start"},
                {"timestamp": "2026-12-09T10:00:02Z", "event": "tick"},
                {"timestamp": "2026-12-09T10:00:02Z", "event": "tick"},
                {"timestamp": "2026-12-09T10:00:02Z", "event": "tick"},
                {"id": "e2", "timestamp": "2026-12-09T10:00:03Z", "event": "done"},
            ],
            "cursor": "c2",
        },
    ]
    handler, _ = _mock_sandbox_api(activity_pages=pages)
    sleeps = 0

    def fake_sleep(_s: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps >= 2:
            raise KeyboardInterrupt

    buf = io.StringIO()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        api = Sandboxes(Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http))
        parser = build_parser()
        args = parser.parse_args(["sandbox", "logs", "sbx-1", "--follow"])
        code = cli_sandbox._cmd_logs(args, api, cli_sandbox._Output(as_json=False, stream=buf), sleep_fn=fake_sleep)

    assert code == 130
    emitted = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
    # Page 1: e1 + 2 ticks; Page 2: 1 new tick (3rd) + e2 => 5 total!
    assert len(emitted) == 5
    assert [e.get("id") for e in emitted] == ["e1", None, None, None, "e2"]


def test_cli_fork_templates_pause_commands(capsys: pytest.CaptureFixture[str]) -> None:
    handler, calls = _mock_sandbox_api()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        parser = build_parser()

        # templates
        args = parser.parse_args(["sandbox", "templates"])
        args._sandbox_api_factory = lambda: Sandboxes(client)
        assert args.handler(args) == 0
        out = capsys.readouterr().out
        assert "python-3.12" in out and "small" in out

        # fork --count 2
        args = parser.parse_args(["sandbox", "fork", "sbx-1", "--snapshot", "snap-1", "--count", "2"])
        args._sandbox_api_factory = lambda: Sandboxes(client)
        assert args.handler(args) == 0
        out = capsys.readouterr().out.strip().splitlines()
        assert out == ["sbx-fork-1", "sbx-fork-2"]

        # pause
        args = parser.parse_args(["sandbox", "pause", "sbx-1", "--json"])
        args._sandbox_api_factory = lambda: Sandboxes(client)
        assert args.handler(args) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "hibernated"
        assert ("POST", "/workspace/sandboxes/sbx-1/hibernate") in calls
