"""Unit tests for `client.dashboards.export_dashboard` and `import_dashboard`."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fi.platform import AsyncClient, Client
from fi.platform.resources.dashboards import DASHBOARD_EXPORT_SCHEMA_VERSION

_EXPORT_PAYLOAD = {
    "schema_version": DASHBOARD_EXPORT_SCHEMA_VERSION,
    "exported_at": "2026-12-22T00:00:00Z",
    "dashboard": {
        "name": "Latency Overview",
        "description": "Production traces",
        "widgets": [
            {
                "name": "Trace Count",
                "description": "Daily volume",
                "position": 0,
                "width": 12,
                "height": 4,
                "query_config": {},
                "chart_config": {"chart_type": "line"},
            }
        ],
    },
}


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


def test_sync_export_and_import_round_trip():
    seen: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode()) if request.content else None
        seen.append((request.method, request.url.path, payload))
        if request.method == "GET" and request.url.path == "/tracer/dashboard/dash-1/export/":
            return httpx.Response(
                200,
                json={"status": True, "result": _EXPORT_PAYLOAD},
            )
        if request.method == "POST" and request.url.path == "/tracer/dashboard/import/":
            return httpx.Response(
                201,
                json={
                    "status": True,
                    "result": {
                        "id": "dash-imported-1",
                        "name": payload["dashboard"]["name"],
                        "description": payload["dashboard"]["description"],
                        "widgets": payload["dashboard"]["widgets"],
                    },
                },
            )
        return httpx.Response(404, json={"detail": "Not found"})

    with _sync_client(handler) as client:
        exported = client.dashboards.export_dashboard("dash-1")
        assert exported == _EXPORT_PAYLOAD

        imported = client.dashboards.import_dashboard(exported)
        assert imported["id"] == "dash-imported-1"
        assert imported["name"] == "Latency Overview"
        assert len(imported["widgets"]) == 1

    assert seen == [
        ("GET", "/tracer/dashboard/dash-1/export/", None),
        ("POST", "/tracer/dashboard/import/", _EXPORT_PAYLOAD),
    ]


def test_sync_export_url_encodes_dashboard_id():
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"status": True, "result": _EXPORT_PAYLOAD})

    with _sync_client(handler) as client:
        client.dashboards.export_dashboard("id/with spaces")

    assert paths == ["/tracer/dashboard/id%2Fwith%20spaces/export/"]


@pytest.mark.parametrize(
    "bad_payload",
    [
        "not-a-dict",
        {},
        {"schema_version": 2, "dashboard": {"name": "X"}},
        {"schema_version": True, "dashboard": {"name": "X"}},
        {"schema_version": 1, "dashboard": None},
    ],
)
def test_sync_validation_rejects_bad_inputs_without_network(bad_payload):
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"status": True, "result": {}})

    with _sync_client(handler) as client:
        with pytest.raises(ValueError):
            client.dashboards.import_dashboard(bad_payload)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="dashboard_id"):
            client.dashboards.export_dashboard("   ")

    assert not called


def test_async_export_and_import_round_trip():
    seen: list[tuple[str, str, dict | None]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode()) if request.content else None
        seen.append((request.method, request.url.path, payload))
        if request.method == "GET" and request.url.path == "/tracer/dashboard/dash-2/export/":
            return httpx.Response(
                200,
                json={"status": True, "result": _EXPORT_PAYLOAD},
            )
        if request.method == "POST" and request.url.path == "/tracer/dashboard/import/":
            return httpx.Response(
                201,
                json={
                    "status": True,
                    "result": {
                        "id": "dash-imported-2",
                        "name": payload["dashboard"]["name"],
                        "widgets": payload["dashboard"]["widgets"],
                    },
                },
            )
        return httpx.Response(404, json={"detail": "Not found"})

    async def _run() -> None:
        async with _async_client(handler) as client:
            exported = await client.dashboards.export_dashboard("dash-2")
            assert exported == _EXPORT_PAYLOAD
            imported = await client.dashboards.import_dashboard(exported)
            assert imported["id"] == "dash-imported-2"

    asyncio.run(_run())
    assert seen == [
        ("GET", "/tracer/dashboard/dash-2/export/", None),
        ("POST", "/tracer/dashboard/import/", _EXPORT_PAYLOAD),
    ]
