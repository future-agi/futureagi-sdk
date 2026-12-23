"""Regression tests for platform transport Retry-After wait budget."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fi.platform import AsyncClient, Client, RateLimitError
from fi.platform._transport import with_idempotency_key

BASE = "https://api.futureagi.test"
KEYS = {"api_key": "synthetic-key", "secret_key": "synthetic-secret", "base_url": BASE}


def test_sync_transport_surfaces_429_immediately_when_retry_after_exceeds_budget() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, json={"detail": "cooldown"}, headers={"Retry-After": "120"})

    with patch("fi.platform._transport.time.sleep") as mock_sleep:
        client = Client(**KEYS, max_retries=2, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
        with pytest.raises(RateLimitError) as exc_info:
            client.request("POST", "/simulate/agents/scan/", body={"kind": "github", "repository": "example/agent"}, options=with_idempotency_key(None, "scan-key"))

    assert exc_info.value.status_code == 429
    assert len(calls) == 1
    mock_sleep.assert_not_called()


def test_async_transport_surfaces_429_immediately_when_retry_after_exceeds_budget() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, json={"detail": "cooldown"}, headers={"Retry-After": "120"})

    async def _run() -> None:
        with patch("fi.platform._transport.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            client = AsyncClient(
                **KEYS, max_retries=2, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
            )
            with pytest.raises(RateLimitError) as exc_info:
                await client.request(
                    "POST", "/simulate/agents/scan/", body={"kind": "github", "repository": "example/agent"}, options=with_idempotency_key(None, "scan-key")
                )
            assert exc_info.value.status_code == 429
            assert len(calls) == 1
            mock_sleep.assert_not_called()

    asyncio.run(_run())


def test_sync_transport_retries_when_retry_after_within_budget() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, json={"detail": "short cooldown"}, headers={"Retry-After": "5"})
        return httpx.Response(200, json={"status": True, "result": {"ok": True}})

    with patch("fi.platform._transport.time.sleep") as mock_sleep:
        client = Client(**KEYS, max_retries=2, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
        res = client.request("POST", "/simulate/agents/scan/", body={"kind": "github", "repository": "example/agent"}, options=with_idempotency_key(None, "scan-key"))

    assert res == {"ok": True}
    assert len(calls) == 2
    mock_sleep.assert_called_once_with(5.0)
