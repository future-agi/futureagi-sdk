"""Unit tests for `client.projects.get_sampling_rate` and `set_sampling_rate`."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fi.platform import AsyncClient, Client


def _sync_client(handler) -> Client:
    return Client(
        api_key="test-key",
        secret_key="test-secret",
        base_url="https://api.futureagi.com",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _async_client(handler) -> AsyncClient:
    return AsyncClient(
        api_key="test-key",
        secret_key="test-secret",
        base_url="https://api.futureagi.com",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def test_sync_get_and_set_sampling_rate():
    seen: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode()) if request.content else None
        seen.append((request.method, request.url.path, payload))
        if request.method == "GET" and request.url.path == "/tracer/project/proj-1/":
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "result": {
                        "id": "proj-1",
                        "name": "Support Bot",
                        "model_type": "GenerativeLLM",
                        "trace_type": "observe",
                        "sampling_rate": 0.25,
                    },
                },
            )
        if request.method == "POST" and request.url.path == "/tracer/project/update_project_name/":
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "result": {
                        "message": "Project name and sampling rate updated successfully",
                        "project_id": payload["project_id"],
                        "project_name": payload["name"],
                        "sampling_rate": {
                            "old_rate": 0.25,
                            "new_rate": payload["sampling_rate"],
                            "message": "Sampling rate updated successfully",
                        },
                    },
                },
            )
        return httpx.Response(404, json={"detail": "Not found"})

    with _sync_client(handler) as client:
        assert client.projects.get_sampling_rate("proj-1") == 0.25

        res1 = client.projects.set_sampling_rate("proj-1", 0.5)
        assert res1["sampling_rate"]["new_rate"] == 0.5

        res2 = client.projects.set_sampling_rate(
            "proj-1",
            1.0,
            name="Support Bot",
            sampling_contact_attribute="user.email",
        )
        assert res2["sampling_rate"]["new_rate"] == 1.0

    assert seen == [
        ("GET", "/tracer/project/proj-1/", None),
        ("GET", "/tracer/project/proj-1/", None),
        (
            "POST",
            "/tracer/project/update_project_name/",
            {"project_id": "proj-1", "name": "Support Bot", "sampling_rate": 0.5},
        ),
        (
            "POST",
            "/tracer/project/update_project_name/",
            {
                "project_id": "proj-1",
                "name": "Support Bot",
                "sampling_rate": 1.0,
                "sampling_contact_attribute": "user.email",
            },
        ),
    ]


@pytest.mark.parametrize("bad_rate", [-0.1, 1.01, float("nan"), float("inf"), True])
def test_sync_set_sampling_rate_rejects_invalid_values(bad_rate):
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"status": True, "result": {}})

    with _sync_client(handler) as client:
        with pytest.raises(ValueError, match="sampling_rate"):
            client.projects.set_sampling_rate("proj-1", bad_rate, name="Support Bot")
        with pytest.raises(ValueError, match="project_id"):
            client.projects.get_sampling_rate("   ")
    assert not called


def test_async_get_and_set_sampling_rate():
    seen: list[tuple[str, str, dict | None]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode()) if request.content else None
        seen.append((request.method, request.url.path, payload))
        if request.method == "GET" and request.url.path == "/tracer/project/proj-2/":
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "result": {
                        "id": "proj-2",
                        "name": "Voice Agent",
                        "model_type": "GenerativeLLM",
                        "trace_type": "observe",
                        "sampling_rate": 0.0,
                    },
                },
            )
        if request.method == "POST" and request.url.path == "/tracer/project/update_project_name/":
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "result": {
                        "project_id": payload["project_id"],
                        "project_name": payload["name"],
                        "sampling_rate": {"old_rate": 0.0, "new_rate": payload["sampling_rate"]},
                    },
                },
            )
        return httpx.Response(404, json={"detail": "Not found"})

    async def _run() -> None:
        async with _async_client(handler) as client:
            assert await client.projects.get_sampling_rate("proj-2") == 0.0
            res = await client.projects.set_sampling_rate("proj-2", 0.75)
            assert res["sampling_rate"]["new_rate"] == 0.75

    asyncio.run(_run())
    assert seen == [
        ("GET", "/tracer/project/proj-2/", None),
        ("GET", "/tracer/project/proj-2/", None),
        (
            "POST",
            "/tracer/project/update_project_name/",
            {"project_id": "proj-2", "name": "Voice Agent", "sampling_rate": 0.75},
        ),
    ]
