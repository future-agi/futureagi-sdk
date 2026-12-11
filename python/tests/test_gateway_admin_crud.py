"""Unit tests for Gateway management CRUD resources on `fi.platform.Client` and `AsyncClient`."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Tuple

import httpx
import pytest

from fi.platform import AsyncClient, Client


def _make_sync_client(routes: Dict[Tuple[str, str], Tuple[int, Any]]):
    recorded: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append(
            {
                "method": request.method,
                "path": request.url.path,
                "query": dict(request.url.params),
                "body": body,
                "api_key": request.headers.get("x-api-key"),
                "secret_key": request.headers.get("x-secret-key"),
            }
        )
        key = (request.method, request.url.path)
        assert key in routes, f"unexpected request {key} (query={dict(request.url.params)})"
        status_code, payload = routes[key]
        return httpx.Response(status_code, json=payload)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = Client(
        api_key="test-key",
        secret_key="test-secret",
        base_url="https://api.example.test",
        http_client=http,
    )
    return client, recorded


def _make_async_client(routes: Dict[Tuple[str, str], Tuple[int, Any]]):
    recorded: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append(
            {
                "method": request.method,
                "path": request.url.path,
                "query": dict(request.url.params),
                "body": body,
            }
        )
        key = (request.method, request.url.path)
        assert key in routes, f"unexpected request {key}"
        status_code, payload = routes[key]
        return httpx.Response(status_code, json=payload)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = AsyncClient(
        api_key="test-key",
        secret_key="test-secret",
        base_url="https://api.example.test",
        http_client=http,
    )
    return client, recorded


def test_gateway_providers_crud_and_actions():
    routes = {
        ("GET", "/agentcc/provider-credentials/"): (
            200,
            {"status": True, "result": [{"id": "cred-1", "provider_name": "openrouter"}]},
        ),
        ("GET", "/agentcc/provider-credentials/cred-1/"): (
            200,
            {"status": True, "result": {"id": "cred-1", "provider_name": "openrouter"}},
        ),
        ("POST", "/agentcc/provider-credentials/"): (
            201,
            {"status": True, "result": {"id": "cred-2", "provider_name": "openai"}},
        ),
        ("PATCH", "/agentcc/provider-credentials/cred-2/"): (
            200,
            {"status": True, "result": {"id": "cred-2", "display_name": "OpenAI Prod"}},
        ),
        ("PUT", "/agentcc/provider-credentials/cred-2/"): (
            200,
            {"status": True, "result": {"id": "cred-2", "display_name": "OpenAI Replaced"}},
        ),
        ("POST", "/agentcc/provider-credentials/cred-2/rotate/"): (
            200,
            {"status": True, "result": {"id": "cred-2", "rotated": True}},
        ),
        ("POST", "/agentcc/provider-credentials/cred-2/test/"): (
            200,
            {"status": True, "result": {"outcome": "ok", "message": "Connected", "code": None}},
        ),
        ("POST", "/agentcc/provider-credentials/fetch_models/"): (
            200,
            {"status": True, "result": {"models": ["gpt-4o-mini"]}},
        ),
        ("DELETE", "/agentcc/provider-credentials/cred-2/"): (
            200,
            {"status": True, "result": {"deleted": True}},
        ),
    }
    client, recorded = _make_sync_client(routes)
    try:
        items = client.gateway.providers.list(provider_name="openrouter")
        assert items == [{"id": "cred-1", "provider_name": "openrouter"}]
        assert recorded[-1]["query"] == {"provider_name": "openrouter"}
        assert recorded[-1]["api_key"] == "test-key"

        got = client.gateway.providers.get("cred-1")
        assert got["id"] == "cred-1"

        created = client.gateway.providers.create(
            provider_name="openai",
            credentials={"api_key": "fake-provider-token"},
            display_name="OpenAI",
            api_format="openai",
            models_list=["gpt-4o-mini"],
        )
        assert created["id"] == "cred-2"
        assert recorded[-1]["body"] == {
            "provider_name": "openai",
            "credentials": {"api_key": "fake-provider-token"},
            "display_name": "OpenAI",
            "api_format": "openai",
            "models_list": ["gpt-4o-mini"],
        }

        updated = client.gateway.providers.update("cred-2", display_name="OpenAI Prod")
        assert updated["display_name"] == "OpenAI Prod"
        assert recorded[-1]["method"] == "PATCH"

        replaced = client.gateway.providers.update("cred-2", display_name="OpenAI Replaced", replace=True)
        assert replaced["display_name"] == "OpenAI Replaced"
        assert recorded[-1]["method"] == "PUT"

        rotated = client.gateway.providers.rotate(
            "cred-2",
            credentials={"api_key": "fake-rotated-token"},
            replace_credentials=True,
        )
        assert rotated["rotated"] is True
        assert recorded[-1]["body"] == {
            "credentials": {"api_key": "fake-rotated-token"},
            "replace_credentials": True,
        }

        tested = client.gateway.providers.test("cred-2")
        assert tested["outcome"] == "ok"

        models = client.gateway.providers.fetch_models(provider_name="openai", saved_models_only=True)
        assert models["models"] == ["gpt-4o-mini"]

        deleted = client.gateway.providers.delete("cred-2")
        assert deleted["deleted"] is True

        with pytest.raises(ValueError):
            client.gateway.providers.get("   ")
    finally:
        client.close()


def test_gateway_api_keys_crud_and_actions():
    routes = {
        ("GET", "/agentcc/api-keys/"): (
            200,
            {"status": True, "result": [{"id": "key-1", "name": "ci-key"}]},
        ),
        ("GET", "/agentcc/api-keys/key-1/"): (
            200,
            {"status": True, "result": {"id": "key-1", "name": "ci-key"}},
        ),
        ("POST", "/agentcc/api-keys/"): (
            201,
            {"status": True, "result": {"id": "key-2", "name": "deploy-key", "key_prefix": "ag_test"}},
        ),
        ("PATCH", "/agentcc/api-keys/key-2/"): (
            200,
            {"status": True, "result": {"id": "key-2", "name": "deploy-key-v2", "expires_at": None}},
        ),
        ("POST", "/agentcc/api-keys/key-2/revoke/"): (
            200,
            {"status": True, "result": {"id": "key-2", "status": "revoked"}},
        ),
        ("POST", "/agentcc/api-keys/sync/"): (
            200,
            {"status": True, "result": {"synced": 4}},
        ),
        ("DELETE", "/agentcc/api-keys/key-2/"): (
            200,
            {"status": True, "result": {"deleted": True}},
        ),
    }
    client, recorded = _make_sync_client(routes)
    try:
        assert client.gateway.keys is client.gateway.api_keys
        assert client.gateway.api_keys.list() == [{"id": "key-1", "name": "ci-key"}]
        assert client.gateway.keys.get("key-1")["name"] == "ci-key"

        created = client.gateway.api_keys.create(
            name="deploy-key",
            allowed_providers=["openrouter"],
            log_content="metadata",
        )
        assert created["id"] == "key-2"
        assert recorded[-1]["body"] == {
            "name": "deploy-key",
            "allowed_providers": ["openrouter"],
            "log_content": "metadata",
        }

        updated = client.gateway.api_keys.update("key-2", name="deploy-key-v2", expires_at=None)
        assert updated["expires_at"] is None
        assert recorded[-1]["body"] == {"name": "deploy-key-v2", "expires_at": None}

        revoked = client.gateway.api_keys.revoke("key-2")
        assert revoked["status"] == "revoked"

        synced = client.gateway.api_keys.sync()
        assert synced["synced"] == 4

        deleted = client.gateway.api_keys.delete("key-2")
        assert deleted["deleted"] is True
    finally:
        client.close()


def test_gateway_mcp_registry_credentials_probe_and_connections():
    routes = {
        ("GET", "/agentcc/mcp-registry/"): (
            200,
            {"count": 1, "results": [{"id": 7, "name": "acme/docs", "version": "1.0.0"}]},
        ),
        ("GET", "/agentcc/mcp-registry/7/"): (
            200,
            {"status": True, "result": {"id": 7, "name": "acme/docs", "version": "1.0.0"}},
        ),
        ("POST", "/agentcc/mcp-registry/"): (
            201,
            {"status": True, "result": {"id": 8, "name": "acme/tools", "version": "1.2.0"}},
        ),
        ("PATCH", "/agentcc/mcp-registry/8/"): (
            200,
            {"status": True, "result": {"id": 8, "review_status": "approved"}},
        ),
        ("DELETE", "/agentcc/mcp-registry/8/"): (
            200,
            {"status": True, "result": {"deleted": True, "id": 8}},
        ),
        ("GET", "/agentcc/mcp/credentials/"): (
            200,
            {"count": 1, "results": [{"id": "mc-1", "server_id": "github"}]},
        ),
        ("GET", "/agentcc/mcp/credentials/mc-1/"): (
            200,
            {"status": True, "result": {"id": "mc-1", "server_id": "github"}},
        ),
        ("POST", "/agentcc/mcp/credentials/"): (
            201,
            {"status": True, "result": {"id": "mc-2", "server_id": "linear"}},
        ),
        ("POST", "/agentcc/mcp/credentials/mc-2/rotate/"): (
            200,
            {"status": True, "result": {"id": "mc-2", "rotated": True}},
        ),
        ("DELETE", "/agentcc/mcp/credentials/mc-2/"): (
            200,
            {"status": True, "result": {"deleted": True}},
        ),
        ("POST", "/agentcc/mcp/credentials/fagi.search/use-managed/"): (
            200,
            {"status": True, "result": {"server_id": "fagi.search", "managed": True}},
        ),
        ("POST", "/agentcc/mcp/probe/"): (
            200,
            {"status": True, "result": {"ok": True, "tool_count": 3}},
        ),
        ("GET", "/agentcc/mcp/connect/"): (
            200,
            {"status": True, "result": [{"server_id": "github", "connected": True}]},
        ),
        ("DELETE", "/agentcc/mcp/connect/github/"): (
            200,
            {"status": True, "result": {"disconnected": True}},
        ),
    }
    client, recorded = _make_sync_client(routes)
    try:
        assert client.gateway.mcp_registry is client.gateway.mcp
        page = client.gateway.mcp.list(page=1, limit=25)
        assert page["count"] == 1
        assert recorded[-1]["query"] == {"page": "1", "limit": "25"}

        assert client.gateway.mcp.get(7)["name"] == "acme/docs"
        created = client.gateway.mcp.create(
            name="acme/tools",
            version="1.2.0",
            remote_url="https://mcp.example.test/sse",
            transport="sse",
        )
        assert created["id"] == 8
        assert recorded[-1]["body"] == {
            "name": "acme/tools",
            "version": "1.2.0",
            "remote_url": "https://mcp.example.test/sse",
            "transport": "sse",
        }
        assert client.gateway.mcp.update(8, review_status="approved")["review_status"] == "approved"
        assert client.gateway.mcp.delete(8)["deleted"] is True

        creds = client.gateway.mcp.list_credentials(server_id="github")
        assert creds["results"][0]["id"] == "mc-1"
        assert client.gateway.mcp.get_credential("mc-1")["id"] == "mc-1"
        created_cred = client.gateway.mcp.create_credential(
            server_id="linear",
            kind="bearer",
            value="placeholder-token",
            placement="header",
            header_name="Authorization",
        )
        assert created_cred["id"] == "mc-2"
        assert recorded[-1]["body"]["in"] == "header"
        assert client.gateway.mcp.rotate_credential("mc-2", value="rotated-token")["rotated"] is True
        assert client.gateway.mcp.delete_credential("mc-2")["deleted"] is True
        assert client.gateway.mcp.use_managed("fagi.search")["managed"] is True
        assert client.gateway.mcp.probe({"url": "https://mcp.example.test"})["ok"] is True
        assert client.gateway.mcp.list_connections()[0]["server_id"] == "github"
        assert client.gateway.mcp.disconnect("github")["disconnected"] is True
    finally:
        client.close()


def test_gateway_connectors_and_account_pools_crud():
    routes = {
        ("GET", "/agentcc/connectors/catalog/"): (
            200,
            {"count": 2, "results": [{"app_id": "github", "connected": True}]},
        ),
        ("GET", "/agentcc/connectors/catalog/github/"): (
            200,
            {"status": True, "result": {"app_id": "github", "connected": True}},
        ),
        ("POST", "/agentcc/connectors/apps/github/add/"): (
            201,
            {"status": True, "result": {"app_id": "github", "added": True}},
        ),
        ("PUT", "/agentcc/connectors/apps/github/add/"): (
            200,
            {"status": True, "result": {"app_id": "github", "replaced": True}},
        ),
        ("PUT", "/agentcc/connectors/apps/github/part-values/"): (
            200,
            {"status": True, "result": {"app_id": "github", "updated": True}},
        ),
        ("PATCH", "/agentcc/connectors/apps/github/connection/"): (
            200,
            {"status": True, "result": {"app_id": "github", "scope": "org"}},
        ),
        ("DELETE", "/agentcc/connectors/apps/github/add/"): (
            200,
            {"status": True, "result": {"app_id": "github", "removed": True}},
        ),
        ("GET", "/agentcc/connectors/router/"): (
            200,
            {"status": True, "result": {"routes": []}},
        ),
        ("GET", "/agentcc/connectors/parity-summary/"): (
            200,
            {"status": True, "result": {"total": 400}},
        ),
        ("GET", "/agentcc/connectors/virtual-bundles/"): (
            200,
            {"status": True, "result": {"bundles": []}},
        ),
        ("POST", "/agentcc/connectors/virtual-bundles/"): (
            201,
            {"status": True, "result": {"id": "vb-1"}},
        ),
        ("GET", "/agentcc/account-pools/"): (
            200,
            {"accounts": [{"id": "acct_1", "provider": "openai", "auth_type": "oauth2"}]},
        ),
        ("POST", "/agentcc/account-pools/"): (
            201,
            {"account": {"id": "acct_2", "provider": "anthropic", "auth_type": "oauth2"}},
        ),
        ("PATCH", "/agentcc/account-pools/acct_2/"): (
            200,
            {"account": {"id": "acct_2", "enabled": False}},
        ),
        ("DELETE", "/agentcc/account-pools/acct_2/"): (
            200,
            {"deleted": True, "id": "acct_2"},
        ),
        ("GET", "/agentcc/account-pools/health/"): (
            200,
            {"healthy": 1, "total": 1},
        ),
        ("GET", "/agentcc/account-pools/policy/"): (
            200,
            {"strategy": "round_robin"},
        ),
        ("POST", "/agentcc/account-pools/policy/"): (
            200,
            {"strategy": "least_used"},
        ),
        ("POST", "/agentcc/account-pools/test/"): (
            200,
            {"ok": True},
        ),
        ("GET", "/agentcc/account-pools/models/"): (
            200,
            {"models": ["gpt-4o"]},
        ),
        ("POST", "/agentcc/account-pools/models/refresh/"): (
            200,
            {"refreshed": True},
        ),
        ("GET", "/agentcc/account-pools/analytics/"): (
            200,
            {"requests": 42},
        ),
        ("POST", "/agentcc/account-pools/acct_1/oauth/refresh/"): (
            200,
            {"refreshed": True, "id": "acct_1"},
        ),
    }
    client, recorded = _make_sync_client(routes)
    try:
        cat = client.gateway.connectors.list(category="developer", connected=True, limit=50)
        assert cat["count"] == 2
        assert recorded[-1]["query"] == {"category": "developer", "connected": "true", "limit": "50"}

        assert client.gateway.connectors.get("github")["app_id"] == "github"
        assert (
            client.gateway.connectors.add(
                "github",
                mode="agent",
                credential={"value": "fake-conn-token"},
            )["added"]
            is True
        )
        assert (
            client.gateway.connectors.replace_credential(
                "github",
                credential={"value": "fake-conn-token-2"},
            )["replaced"]
            is True
        )
        assert client.gateway.connectors.update_part_values("github", part_values={"org": "acme"})["updated"] is True
        assert client.gateway.connectors.update_connection_scope("github", {"scope": "org"})["scope"] == "org"
        assert client.gateway.connectors.remove("github")["removed"] is True
        assert client.gateway.connectors.router()["routes"] == []
        assert client.gateway.connectors.parity_summary()["total"] == 400
        assert client.gateway.connectors.list_virtual_bundles()["bundles"] == []
        assert client.gateway.connectors.create_virtual_bundle({"name": "eng"})["id"] == "vb-1"

        pools = client.gateway.account_pools.list(scope="org", provider="openai", status="active")
        assert pools["accounts"][0]["id"] == "acct_1"
        assert recorded[-1]["query"] == {"scope": "org", "provider": "openai", "status": "active"}

        assert client.gateway.account_pools.create({"provider": "anthropic", "auth_type": "oauth2"})["account"]["id"] == "acct_2"
        assert client.gateway.account_pools.update("acct_2", {"enabled": False})["account"]["enabled"] is False
        assert client.gateway.account_pools.delete("acct_2")["deleted"] is True
        assert client.gateway.account_pools.health()["healthy"] == 1
        assert client.gateway.account_pools.get_policy()["strategy"] == "round_robin"
        assert client.gateway.account_pools.update_policy({"strategy": "least_used"})["strategy"] == "least_used"
        assert client.gateway.account_pools.test({"account_id": "acct_1"})["ok"] is True
        assert client.gateway.account_pools.models()["models"] == ["gpt-4o"]
        assert client.gateway.account_pools.refresh_models()["refreshed"] is True
        assert client.gateway.account_pools.analytics()["requests"] == 42
        assert client.gateway.account_pools.refresh_oauth("acct_1")["refreshed"] is True
    finally:
        client.close()


def test_async_gateway_admin_parity():
    routes = {
        ("GET", "/agentcc/provider-credentials/"): (200, {"status": True, "result": [{"id": "cred-1"}]}),
        ("GET", "/agentcc/api-keys/"): (200, {"status": True, "result": [{"id": "key-1"}]}),
        ("GET", "/agentcc/mcp-registry/"): (200, {"count": 1, "results": [{"id": 1}]}),
        ("GET", "/agentcc/connectors/catalog/"): (200, {"count": 1, "results": [{"app_id": "slack"}]}),
        ("GET", "/agentcc/account-pools/"): (200, {"accounts": [{"id": "acct_1"}]}),
        ("POST", "/agentcc/provider-credentials/cred-1/test/"): (200, {"status": True, "result": {"outcome": "ok"}}),
        ("POST", "/agentcc/api-keys/key-1/revoke/"): (200, {"status": True, "result": {"status": "revoked"}}),
    }

    async def _run():
        client, _ = _make_async_client(routes)
        try:
            assert (await client.gateway.providers.list())[0]["id"] == "cred-1"
            assert (await client.gateway.providers.test("cred-1"))["outcome"] == "ok"
            assert (await client.gateway.keys.list())[0]["id"] == "key-1"
            assert (await client.gateway.api_keys.revoke("key-1"))["status"] == "revoked"
            assert (await client.gateway.mcp.list())["results"][0]["id"] == 1
            assert (await client.gateway.connectors.list())["results"][0]["app_id"] == "slack"
            assert (await client.gateway.account_pools.list())["accounts"][0]["id"] == "acct_1"
        finally:
            await client.aclose()

    asyncio.run(_run())
