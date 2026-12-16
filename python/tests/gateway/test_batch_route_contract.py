"""Contract tests verifying SDK batch routes match the gateway Go router table.

The gateway exposes batch administration on ``/-/batches``:
- ``POST /-/batches`` (create)
- ``GET /-/batches/{batch_id}`` (retrieve)
- ``POST /-/batches/{batch_id}/cancel`` (cancel)
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path

import httpx
import pytest

from fi.gateway import AgentCC, AsyncAgentCC

BASE = "https://gateway.example.com"
SAMPLE_BATCH_ID = "batch-0123456789ab"

# Canonical gateway Go router batch route contract (mirrors agentcc-gateway/internal/auth/envelope.go).
GATEWAY_BATCH_ROUTES: dict[str, tuple[str, re.Pattern[str]]] = {
    "create": ("POST", re.compile(r"^/-/batches$")),
    "retrieve": ("GET", re.compile(r"^/-/batches/batch-(?:[0-9a-f]{12}|[0-9a-f]{32})$")),
    "cancel": ("POST", re.compile(r"^/-/batches/batch-(?:[0-9a-f]{12}|[0-9a-f]{32})/cancel$")),
}


def _make_recording_transport() -> tuple[httpx.MockTransport, list[tuple[str, str]]]:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json={"batch_id": SAMPLE_BATCH_ID, "status": "cancelled"})
        return httpx.Response(
            200,
            json={
                "batch_id": SAMPLE_BATCH_ID,
                "status": "completed",
                "total": 1,
                "completed": 1,
                "failed": 0,
            },
        )

    return httpx.MockTransport(handler), seen


@pytest.mark.parametrize("is_async", [False, True])
def test_sdk_batch_routes_match_gateway_router_contract(is_async: bool) -> None:
    transport, seen = _make_recording_transport()
    batch_req = [{"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}]

    if not is_async:
        http = httpx.Client(transport=transport)
        client = AgentCC(api_key="sk-admin-test", base_url=BASE, http_client=http)
        client.batches.create(batch_req)
        client.batches.retrieve(SAMPLE_BATCH_ID)
        client.batches.cancel(SAMPLE_BATCH_ID)
    else:
        async def _run() -> None:
            http = httpx.AsyncClient(transport=transport)
            client = AsyncAgentCC(api_key="sk-admin-test", base_url=BASE, http_client=http)
            await client.batches.create(batch_req)
            await client.batches.retrieve(SAMPLE_BATCH_ID)
            await client.batches.cancel(SAMPLE_BATCH_ID)

        asyncio.run(_run())

    assert len(seen) == len(GATEWAY_BATCH_ROUTES)
    for (op, (expected_method, pattern)), (actual_method, actual_path) in zip(
        GATEWAY_BATCH_ROUTES.items(), seen
    ):
        assert actual_method == expected_method, f"{op}: expected {expected_method}, got {actual_method}"
        assert pattern.match(actual_path), f"{op}: path {actual_path!r} does not match {pattern.pattern!r}"


def test_gateway_batch_contract_matches_go_router_when_available() -> None:
    """When a sibling future-agi checkout is available via GATEWAY_REPO_PATH, cross-check
    that the Go router's envelope route definitions still match GATEWAY_BATCH_ROUTES."""
    gateway_repo = os.environ.get("GATEWAY_REPO_PATH")
    if not gateway_repo:
        pytest.skip("GATEWAY_REPO_PATH not set (standalone SDK checkout)")
    envelope_go = Path(gateway_repo) / "agentcc-gateway" / "internal" / "auth" / "envelope.go"
    if not envelope_go.is_file():
        pytest.skip(f"{envelope_go} not found")
    source = envelope_go.read_text(encoding="utf-8")
    assert '"/-/batches"' in source
    assert r"^/-/batches/batch-(?:[0-9a-f]{12}|[0-9a-f]{32})$" in source
    assert r"^/-/batches/batch-(?:[0-9a-f]{12}|[0-9a-f]{32})/cancel$" in source
    # Verify our sample payloads serialize cleanly as JSON.
    assert json.dumps({"batch_id": SAMPLE_BATCH_ID})
