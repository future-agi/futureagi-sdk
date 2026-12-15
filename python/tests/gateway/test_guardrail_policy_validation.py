"""Regression tests verifying unsupported per-request guardrail policy IDs fail closed."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from fi.gateway import AsyncGateway, Gateway
from fi.gateway._gateway_config import GatewayConfig, GuardrailConfig, create_headers
from fi.gateway.config import GatewayConfig as PydanticGatewayConfig
from fi.gateway.config import GuardrailConfig as PydanticGuardrailConfig
from fi.gateway.config import GuardrailRule

BASE = "https://gw.test"
CHAT = f"{BASE}/v1/chat/completions"
KEY = "synthetic-test-key"
MSG = [{"role": "user", "content": "hello"}]
COMPLETION = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "gpt-4o-mini",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
}


@pytest.mark.parametrize("policy", ["qa-marker", "pg-1", "pii-filter,toxicity", "STRICT", ""])
def test_create_headers_rejects_unsupported_guardrail_policy(policy: str) -> None:
    with pytest.raises(ValueError, match="guardrail"):
        create_headers(guardrail_policy=policy)


@respx.mock
def test_dataclass_gateway_config_guardrails_fails_closed_before_dispatch() -> None:
    route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
    cfg = GatewayConfig(guardrails=GuardrailConfig(input_guardrails=["qa-marker"]))
    client = Gateway(api_key=KEY, base_url=BASE, config=cfg)
    with pytest.raises(ValueError, match="guardrails"):
        client.chat.completions.create(model="gpt-4o-mini", messages=MSG)
    assert route.call_count == 0


@respx.mock
def test_pydantic_gateway_config_guardrails_fails_closed_before_dispatch() -> None:
    route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
    cfg = PydanticGatewayConfig(guardrails=PydanticGuardrailConfig(pre=[GuardrailRule(name="pii")]))
    client = Gateway(api_key=KEY, base_url=BASE, config=cfg)
    with pytest.raises(ValueError, match="guardrails"):
        client.chat.completions.create(model="gpt-4o-mini", messages=MSG)
    assert route.call_count == 0


@respx.mock
def test_chat_guardrail_policy_id_fails_closed_sync_and_async() -> None:
    route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
    sync_client = Gateway(api_key=KEY, base_url=BASE)
    with pytest.raises(ValueError, match="guardrail"):
        sync_client.chat.completions.create(model="gpt-4o-mini", messages=MSG, guardrail_policy="qa-marker")
    assert route.call_count == 0

    async def _run_async() -> None:
        async_client = AsyncGateway(api_key=KEY, base_url=BASE)
        with pytest.raises(ValueError, match="guardrail"):
            await async_client.chat.completions.create(
                model="gpt-4o-mini", messages=MSG, guardrail_policy="qa-marker"
            )

    asyncio.run(_run_async())
    assert route.call_count == 0


@respx.mock
@pytest.mark.parametrize("mode", ["log-only", "disabled", "strict"])
def test_supported_guardrail_modes_still_dispatch(mode: str) -> None:
    route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
    assert create_headers(guardrail_policy=mode) == {"X-Guardrail-Policy": mode}
    client = Gateway(api_key=KEY, base_url=BASE)
    client.chat.completions.create(model="gpt-4o-mini", messages=MSG, guardrail_policy=mode)
    assert route.call_count == 1
    assert route.calls.last.request.headers["x-guardrail-policy"] == mode
