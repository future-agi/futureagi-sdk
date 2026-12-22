"""Unit tests for the read-only platform `client.insights` resource."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fi.platform import AsyncClient, AsyncInsights, Client, Insights, NotFoundError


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


def test_sync_insights_reads_configs_runs_and_units():
    seen: list[tuple[str, str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path == "/tracer/insights/configs/":
            return httpx.Response(
                200,
                json={"status": True, "result": {"configs": [{"id": "cfg-1", "name": "Support"}]}},
            )
        if request.url.path == "/tracer/insights/configs/cfg-1/":
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "result": {
                        "id": "cfg-1",
                        "name": "Support",
                        "runs": [{"id": "run-1", "status": "completed"}],
                    },
                },
            )
        if request.url.path == "/tracer/insights/runs/run-1/":
            return httpx.Response(
                200,
                json={"status": True, "result": {"id": "run-1", "status": "completed", "result": {}}},
            )
        if request.url.path == "/tracer/insights/runs/run-1/units/":
            return httpx.Response(
                200,
                json={"status": True, "result": {"units": [{"unit_id": "u-1"}], "total": 1}},
            )
        return httpx.Response(404, json={"detail": "Not found"})

    with _sync_client(handler) as client:
        assert isinstance(client.insights, Insights)
        configs = client.insights.list_configs("proj-1")
        assert configs == {"configs": [{"id": "cfg-1", "name": "Support"}]}

        cfg = client.insights.get_config("cfg-1")
        assert cfg["id"] == "cfg-1"

        runs = client.insights.list_runs("cfg-1")
        assert runs == [{"id": "run-1", "status": "completed"}]

        run = client.insights.get_run("run-1")
        assert run["status"] == "completed"

        units = client.insights.list_run_units(
            "run-1",
            category_id="cat-1",
            sub_category_id="sub-2",
            unit_ids=["u-1", "u-2"],
            offset=5,
            limit=20,
            include_content=True,
        )
        assert units == {"units": [{"unit_id": "u-1"}], "total": 1}

    assert seen == [
        ("GET", "/tracer/insights/configs/", {"project_id": "proj-1"}),
        ("GET", "/tracer/insights/configs/cfg-1/", {}),
        ("GET", "/tracer/insights/configs/cfg-1/", {}),
        ("GET", "/tracer/insights/runs/run-1/", {}),
        (
            "GET",
            "/tracer/insights/runs/run-1/units/",
            {
                "category_id": "cat-1",
                "sub_category_id": "sub-2",
                "unit_ids": "u-1,u-2",
                "offset": "5",
                "limit": "20",
                "include_content": "true",
            },
        ),
    ]


def test_sync_insights_validates_ids_and_propagates_not_found():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=json.dumps({"detail": "Report not found"}).encode())

    with _sync_client(handler) as client:
        with pytest.raises(ValueError, match="project_id"):
            client.insights.list_configs("   ")
        with pytest.raises(ValueError, match="config_id"):
            client.insights.get_config("")
        with pytest.raises(ValueError, match="run_id"):
            client.insights.get_run("")
        with pytest.raises(NotFoundError):
            client.insights.get_run("missing-run")


def test_async_insights_reads_configs_runs_and_units():
    seen: list[tuple[str, str, dict[str, str]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        raw_path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        seen.append((request.method, raw_path, dict(request.url.params)))
        if raw_path == "/tracer/insights/configs/":
            return httpx.Response(200, json={"status": True, "result": {"configs": []}})
        if raw_path == "/tracer/insights/configs/cfg%2F1/":
            return httpx.Response(200, json={"status": True, "result": {"id": "cfg/1", "runs": [{"id": "r-9"}]}})
        if raw_path == "/tracer/insights/runs/r-9/":
            return httpx.Response(200, json={"status": True, "result": {"id": "r-9", "status": "running"}})
        if raw_path == "/tracer/insights/runs/r-9/units/":
            return httpx.Response(200, json={"status": True, "result": {"units": [], "total": 0}})
        return httpx.Response(404, json={"detail": "Not found"})

    async def _run() -> None:
        async with _async_client(handler) as client:
            assert isinstance(client.insights, AsyncInsights)
            assert await client.insights.list_configs("proj-9") == {"configs": []}
            assert await client.insights.list_runs("cfg/1") == [{"id": "r-9"}]
            assert (await client.insights.get_run("r-9"))["status"] == "running"
            assert await client.insights.list_run_units("r-9", include_content=False) == {"units": [], "total": 0}

    asyncio.run(_run())
    assert seen == [
        ("GET", "/tracer/insights/configs/", {"project_id": "proj-9"}),
        ("GET", "/tracer/insights/configs/cfg%2F1/", {}),
        ("GET", "/tracer/insights/runs/r-9/", {}),
        ("GET", "/tracer/insights/runs/r-9/units/", {"include_content": "false"}),
    ]
