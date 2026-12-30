"""Keys, header values and settings the gateway client cannot use: the error says so, and never shows a key."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from fi.gateway import AgentCCError, AsyncGateway, Gateway, RetryPolicy, check_valid_key, health_check

BASE = "https://gateway.test"
SECRET = "sk-agentcc-0123456789"
MSG = [{"role": "user", "content": "q"}]
CHAT = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
}
BAD_KEYS = [f"{SECRET}\nx", f"{SECRET}\r\nx", f"{SECRET}\x00x", f"\u201c{SECRET}\u201d", f"{SECRET}\u00e9"]
both = pytest.mark.parametrize("client_cls", [Gateway, AsyncGateway])


def _chat(client, **params):
    result = client.chat.completions.create(model="m", messages=MSG, **params)
    return asyncio.run(_finish(result)) if asyncio.iscoroutine(result) else result


async def _finish(coroutine):
    return await coroutine


@both
@pytest.mark.parametrize("key", BAD_KEYS)
def test_a_key_that_cannot_be_sent_is_refused_without_showing_it(client_cls, key, monkeypatch):
    with pytest.raises(AgentCCError, match="api_key cannot be sent: character") as caught:
        client_cls(api_key=key, base_url=BASE)
    assert isinstance(caught.value, httpx.LocalProtocolError)  # what earlier releases raised for a line break
    assert "0123456789" not in repr(caught.value)
    monkeypatch.setenv("FI_GATEWAY_API_KEY", key.replace("\x00", "\n"))
    with pytest.raises(AgentCCError, match="api_key cannot be sent: character"):
        client_cls(base_url=BASE)


@both
@pytest.mark.parametrize("key", [f"{SECRET}\n", f"  {SECRET}\r\n", f"{SECRET}\u00a0"])
@respx.mock
def test_white_space_around_a_key_is_removed(client_cls, key):
    route = respx.post(f"{BASE}/v1/chat/completions").respond(200, json=CHAT)
    _chat(client_cls(api_key=key, base_url=BASE))
    assert route.calls.last.request.headers["authorization"] == f"Bearer {SECRET}"


def test_a_key_of_white_space_is_no_key():
    with pytest.raises(AgentCCError, match="api_key is required"):
        Gateway(api_key=" \n", base_url=BASE)


@respx.mock
def test_health_check_and_check_valid_key_treat_a_key_the_same_way():
    health = respx.get(f"{BASE}/healthz").respond(200)
    models = respx.get(f"{BASE}/v1/models").respond(200, json={"data": []})
    assert health_check(api_key=f"{SECRET}\n", base_url=BASE)["status"] == "ok"
    assert check_valid_key(f"{SECRET}\n", BASE) is True
    for route in (health, models):
        assert route.calls.last.request.headers["authorization"] == f"Bearer {SECRET}"
    for key in BAD_KEYS:
        answer = health_check(api_key=key, base_url=BASE)
        assert answer["status"] == "error" and "api_key cannot be sent" in answer["error"]
        assert "0123456789" not in answer["error"]
        assert check_valid_key(key, BASE) is False
    assert (health.call_count, models.call_count) == (1, 1)


@both
@pytest.mark.parametrize(
    ("params", "name"),
    [
        ({"session_id": "s\u00e9"}, "x-agentcc-session-id"),
        ({"trace_id": "\u65e5"}, "x-agentcc-trace-id"),
        ({"extra_headers": {"X-A": "one\ntwo"}}, "X-A"),
        ({"extra_headers": {"Authorization": f"Bearer {SECRET}\nx"}}, "Authorization"),
    ],
)
@respx.mock
def test_a_header_value_that_cannot_be_sent_is_an_error_of_this_package(client_cls, params, name):
    route = respx.post(f"{BASE}/v1/chat/completions").respond(200, json=CHAT)
    for stream in (False, True):
        with pytest.raises(AgentCCError, match=f"The header {name} cannot be sent: character") as caught:
            _chat(client_cls(api_key=SECRET, base_url=BASE), stream=stream, **params)
        assert "0123456789" not in str(caught.value)
    assert route.call_count == 0


@respx.mock
def test_header_values_httpx_accepts_are_sent_as_given():
    route = respx.post(f"{BASE}/v1/chat/completions").respond(200, json=CHAT)
    client = Gateway(api_key=SECRET, base_url=BASE)
    _chat(client, extra_headers={"X-Text": "a\tb c", "X-Bytes": "\u00e9".encode()}, request_metadata={"name": "\u00e9"})
    sent = route.calls.last.request.headers
    assert (sent["x-text"], sent.raw.count((b"X-Bytes", "\u00e9".encode()))) == ("a\tb c", 1)
    assert sent["x-agentcc-metadata"] == '{"name":"\\u00e9"}'


@both
def test_a_negative_max_retries_is_refused(client_cls):
    with pytest.raises(AgentCCError, match="max_retries must be 0 or more, got -1"):
        client_cls(api_key=SECRET, base_url=BASE, max_retries=-1)
    with pytest.raises(AgentCCError, match="max_retries must be 0 or more, got -5"):
        client_cls(api_key=SECRET, base_url=BASE).with_options(max_retries=-5)


@respx.mock
def test_a_retry_policy_still_replaces_max_retries():
    route = respx.post(f"{BASE}/v1/chat/completions").mock(return_value=httpx.Response(200, json=CHAT))
    _chat(Gateway(api_key=SECRET, base_url=BASE, max_retries=-1, retry_policy=RetryPolicy()))
    assert route.call_count == 1
