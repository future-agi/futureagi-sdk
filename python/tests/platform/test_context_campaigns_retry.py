"""Verify context campaign create/claim POSTs retry HTTP 429 with their Idempotency-Key."""

from __future__ import annotations

import fi.platform as fp
import httpx
from fi.context.campaigns import CampaignClient

BASE = "https://api.futureagi.com"


def test_campaigns_create_retries_429_with_same_idempotency_key():
    idem_key = "11111111-1111-4111-8111-111111111111"
    seen_keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/model-hub/skills/contexts/campaigns/"
        seen_keys.append(request.headers.get("Idempotency-Key"))
        if len(seen_keys) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate_limited"})
        return httpx.Response(201, json={"id": "22222222-2222-4222-8222-222222222222", "name": "rollout"})

    client = fp.Client(
        api_key="k",
        secret_key="s",
        base_url=BASE,
        max_retries=2,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    result = CampaignClient(client).create(
        name="rollout",
        targets=[{"binding_id": "33333333-3333-4333-8333-333333333333", "version": 1}],
        idempotency_key=idem_key,
    )
    assert seen_keys == [idem_key, idem_key]
    assert result["id"] == "22222222-2222-4222-8222-222222222222"


def test_campaigns_claim_retries_429_with_same_idempotency_key():
    campaign_id = "22222222-2222-4222-8222-222222222222"
    binding_id = "33333333-3333-4333-8333-333333333333"
    idem_key = "44444444-4444-4444-8444-444444444444"
    seen_keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/model-hub/skills/contexts/campaigns/{campaign_id}/targets/{binding_id}/claim/"
        seen_keys.append(request.headers.get("Idempotency-Key"))
        if len(seen_keys) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate_limited"})
        return httpx.Response(200, json={"claimed": True, "mode": "execute"})

    client = fp.Client(
        api_key="k",
        secret_key="s",
        base_url=BASE,
        max_retries=2,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    result = CampaignClient(client).claim(
        campaign_id,
        binding_id,
        plan_digest="a" * 64,
        idempotency_key=idem_key,
    )
    assert seen_keys == [idem_key, idem_key]
    assert result["claimed"] is True
