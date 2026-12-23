"""Unit tests for read-only billing and usage methods on `client.usage`."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fi.platform import (
    AsyncClient,
    Client,
    NotFoundError,
    PermissionDeniedError,
    UsageEndpointUnavailableError,
    UsageOverviewUnavailableError,
)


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


def test_sync_usage_v2_and_ledger_v1_reads():
    seen: list[tuple[str, str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        raw_path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        seen.append((request.method, raw_path, dict(request.url.params)))
        if raw_path == "/usage/v2/usage-time-series/":
            return httpx.Response(200, json={"status": True, "result": {"dimension": "ai_credits", "points": []}})
        if raw_path == "/usage/v2/usage-workspace-breakdown/":
            return httpx.Response(200, json={"status": True, "result": {"dimension": "storage", "workspaces": []}})
        if raw_path == "/usage/v2/billing-overview/":
            return httpx.Response(200, json={"status": True, "result": {"total_with_platform": 42.5}})
        if raw_path == "/usage/v2/plans-and-addons/":
            return httpx.Response(200, json={"status": True, "result": {"plans": [{"id": "pro"}]}})
        if raw_path == "/usage/v2/pricing-catalog/":
            return httpx.Response(200, json={"status": True, "result": {"plans": [], "managed_tool_pricing": {}}})
        if raw_path == "/usage/v2/effective-limits/":
            return httpx.Response(200, json={"status": True, "result": {"plan": "pro", "limits": {}}})
        if raw_path == "/usage/v2/budgets/":
            return httpx.Response(200, json={"status": True, "result": {"budgets": [{"id": 1}]}})
        if raw_path == "/usage/v2/invoices/":
            return httpx.Response(200, json={"status": True, "result": {"invoices": [{"id": "inv-1"}]}})
        if raw_path == "/usage/v2/invoices/in_abc%2F1/":
            return httpx.Response(200, json={"status": True, "result": {"invoice": {"id": "in_abc/1"}}})
        if raw_path == "/usage/ledger/v1/balance/":
            return httpx.Response(
                200,
                json={"org_id": "org-1", "currency": "usd", "balance_micros": 5_000_000, "debt_micros": 0},
            )
        if raw_path == "/usage/ledger/v1/usage/":
            if request.url.params.get("format") == "csv":
                return httpx.Response(200, text="product,amount_micros\ngateway,1000\n", headers={"content-type": "text/csv"})
            return httpx.Response(200, json={"period": "2026-06", "rows": [{"product": "gateway", "amount_micros": 1000}]})
        if raw_path == "/usage/ledger/v1/entries/":
            return httpx.Response(200, json={"items": [{"id": "ent-1", "kind": "spend"}], "next_cursor": "cur-2"})
        if raw_path == "/usage/ledger/v1/invoices/":
            return httpx.Response(200, json={"items": [{"id": "li-1", "kind": "usage"}], "next_cursor": None})
        if raw_path == "/usage/ledger/v1/workspaces/ws%2F1/usage/":
            return httpx.Response(200, json={"period": "2026-06", "rows": []})
        if raw_path == "/usage/ledger/v1/workspaces/ws-1/entries/":
            return httpx.Response(200, text="id,kind\nent-1,spend\n", headers={"content-type": "text/csv"})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    with _sync_client(handler) as client:
        assert client.usage.time_series("ai_credits", period="2026-05", period_end="2026-06") == {
            "dimension": "ai_credits",
            "points": [],
        }
        assert client.usage.workspace_breakdown("storage", period="2026-06") == {
            "dimension": "storage",
            "workspaces": [],
        }
        assert client.usage.billing_overview() == {"total_with_platform": 42.5}
        assert client.usage.plans_and_addons() == {"plans": [{"id": "pro"}]}
        assert client.usage.pricing_catalog() == {"plans": [], "managed_tool_pricing": {}}
        assert client.usage.effective_limits() == {"plan": "pro", "limits": {}}
        assert client.usage.budgets() == {"budgets": [{"id": 1}]}
        assert client.usage.invoices() == {"invoices": [{"id": "inv-1"}]}
        assert client.usage.get_invoice("in_abc/1") == {"invoice": {"id": "in_abc/1"}}

        bal = client.usage.balance()
        assert bal["balance_micros"] == 5_000_000

        usage_json = client.usage.ledger_usage(period="2026-06", group_by=["product", "dimension"], product="gateway")
        assert isinstance(usage_json, dict)
        assert usage_json["period"] == "2026-06"

        usage_csv = client.usage.ledger_usage(period="2026-06", format="csv")
        assert usage_csv == "product,amount_micros\ngateway,1000\n"

        entries = client.usage.ledger_entries(
            from_="2026-06-01T00:00:00Z",
            to="2026-06-30T00:00:00Z",
            kind=["spend", "refund"],
            product="gateway",
            funding="purchased",
            cursor="cur-1",
            limit=50,
        )
        assert isinstance(entries, dict)
        assert entries["next_cursor"] == "cur-2"

        inv_page = client.usage.ledger_invoices(cursor="c1", limit=25, kind=["usage", "topup"])
        assert inv_page == {"items": [{"id": "li-1", "kind": "usage"}], "next_cursor": None}

        ws_usage = client.usage.workspace_usage("ws/1", period="2026-06", group_by="product")
        assert ws_usage == {"period": "2026-06", "rows": []}

        ws_csv = client.usage.workspace_entries("ws-1", format="csv")
        assert ws_csv == "id,kind\nent-1,spend\n"

    # Strictly read-only: every single wire call must be GET.
    assert all(method == "GET" for method, _, _ in seen)
    assert seen == [
        ("GET", "/usage/v2/usage-time-series/", {"dimension": "ai_credits", "period": "2026-05", "period_end": "2026-06"}),
        ("GET", "/usage/v2/usage-workspace-breakdown/", {"dimension": "storage", "period": "2026-06"}),
        ("GET", "/usage/v2/billing-overview/", {}),
        ("GET", "/usage/v2/plans-and-addons/", {}),
        ("GET", "/usage/v2/pricing-catalog/", {}),
        ("GET", "/usage/v2/effective-limits/", {}),
        ("GET", "/usage/v2/budgets/", {}),
        ("GET", "/usage/v2/invoices/", {}),
        ("GET", "/usage/v2/invoices/in_abc%2F1/", {}),
        ("GET", "/usage/ledger/v1/balance/", {}),
        ("GET", "/usage/ledger/v1/usage/", {"period": "2026-06", "group_by": "product,dimension", "product": "gateway"}),
        ("GET", "/usage/ledger/v1/usage/", {"period": "2026-06", "format": "csv"}),
        (
            "GET",
            "/usage/ledger/v1/entries/",
            {
                "from": "2026-06-01T00:00:00Z",
                "to": "2026-06-30T00:00:00Z",
                "kind": "spend,refund",
                "product": "gateway",
                "funding": "purchased",
                "cursor": "cur-1",
                "limit": "50",
            },
        ),
        ("GET", "/usage/ledger/v1/invoices/", {"cursor": "c1", "limit": "25", "kind": "usage,topup"}),
        ("GET", "/usage/ledger/v1/workspaces/ws%2F1/usage/", {"period": "2026-06", "group_by": "product"}),
        ("GET", "/usage/ledger/v1/workspaces/ws-1/entries/", {"format": "csv"}),
    ]


def test_sync_usage_validation_and_error_mapping():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/usage/ledger/v1/balance/":
            return httpx.Response(404, content=json.dumps({"detail": "Not found"}).encode())
        if request.url.path == "/usage/v2/usage-overview/":
            return httpx.Response(404, content=json.dumps({"detail": "Not found"}).encode())
        if request.url.path == "/usage/ledger/v1/entries/":
            return httpx.Response(403, json={"error": {"code": "forbidden", "message": "Admin required"}})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "No such workspace"}})

    with _sync_client(handler) as client:
        with pytest.raises(ValueError, match="dimension"):
            client.usage.time_series("   ")
        with pytest.raises(ValueError, match="dimension"):
            client.usage.workspace_breakdown("")
        with pytest.raises(ValueError, match="invoice_id"):
            client.usage.get_invoice(" ")
        with pytest.raises(ValueError, match="workspace_id"):
            client.usage.workspace_usage("")
        with pytest.raises(ValueError, match="workspace_id"):
            client.usage.workspace_entries("  ")
        for bad_seg in (".", "..", "%2e", "%2e%2e", ".%2e", "%2E."):
            with pytest.raises(ValueError, match="dot path segment"):
                client.usage.workspace_usage(bad_seg)
            with pytest.raises(ValueError, match="dot path segment"):
                client.usage.workspace_entries(bad_seg)
            with pytest.raises(ValueError, match="dot path segment"):
                client.usage.get_invoice(bad_seg)
        with pytest.raises(ValueError, match="format"):
            client.usage.ledger_usage(format="xml")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="limit"):
            client.usage.ledger_entries(limit=0)
        with pytest.raises(ValueError, match="limit"):
            client.usage.ledger_invoices(limit=True)  # type: ignore[arg-type]

        with pytest.raises(UsageEndpointUnavailableError) as bal_exc:
            client.usage.balance()
        assert isinstance(bal_exc.value, NotFoundError)
        assert "/usage/ledger/v1/balance/" in str(bal_exc.value)

        with pytest.raises(UsageOverviewUnavailableError) as ov_exc:
            client.usage.overview()
        assert isinstance(ov_exc.value, UsageEndpointUnavailableError)

        with pytest.raises(PermissionDeniedError):
            client.usage.ledger_entries()

        with pytest.raises(NotFoundError) as ws_exc:
            client.usage.workspace_usage("foreign-ws")
        assert not isinstance(ws_exc.value, UsageEndpointUnavailableError)


def test_async_usage_reads_and_error_mapping():
    seen: list[tuple[str, str, dict[str, str]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        raw_path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        seen.append((request.method, raw_path, dict(request.url.params)))
        if raw_path == "/usage/ledger/v1/balance/":
            return httpx.Response(200, json={"org_id": "org-a", "balance_micros": 1200})
        if raw_path == "/usage/ledger/v1/workspaces/ws%2F2/entries/":
            return httpx.Response(200, json={"items": [{"id": "e-1"}], "next_cursor": None})
        if raw_path == "/usage/v2/billing-overview/":
            return httpx.Response(200, json={"status": True, "result": {"total_with_platform": 10.0}})
        if raw_path == "/usage/v2/invoices/inv%2F9/":
            return httpx.Response(200, json={"status": True, "result": {"invoice": {"id": "inv/9"}}})
        if raw_path == "/usage/v2/budgets/":
            return httpx.Response(404, json={"detail": "Not found"})
        return httpx.Response(404, json={"detail": "Not found"})

    async def _run() -> None:
        async with _async_client(handler) as client:
            assert (await client.usage.balance())["balance_micros"] == 1200
            assert await client.usage.workspace_entries("ws/2", kind=["spend"], limit=10) == {
                "items": [{"id": "e-1"}],
                "next_cursor": None,
            }
            assert await client.usage.billing_overview() == {"total_with_platform": 10.0}
            assert await client.usage.get_invoice("inv/9") == {"invoice": {"id": "inv/9"}}
            with pytest.raises(UsageEndpointUnavailableError):
                await client.usage.budgets()

    asyncio.run(_run())
    assert seen == [
        ("GET", "/usage/ledger/v1/balance/", {}),
        ("GET", "/usage/ledger/v1/workspaces/ws%2F2/entries/", {"kind": "spend", "limit": "10"}),
        ("GET", "/usage/v2/billing-overview/", {}),
        ("GET", "/usage/v2/invoices/inv%2F9/", {}),
        ("GET", "/usage/v2/budgets/", {}),
    ]
