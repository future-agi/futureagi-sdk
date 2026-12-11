"""The request headers and URLs the client sends match what the AgentCC gateway reads.

Pins, on the wire (respx), each header decision and the base-URL handling:

- the gateway reads trace id, session id, the JSON metadata header, the request timeout (integer
  milliseconds), the cache TTL as a duration (``300s``), cache namespace / force refresh,
  ``Cache-Control`` and ``X-Guardrail-Policy`` (``log-only`` / ``disabled`` / ``strict`` only); a
  per-request ``request_timeout`` in another form is not sent, with a warning, and a
  ``guardrail_policy`` that is not a mode (per request or in ``create_headers``) raises ValueError
  before anything is sent (so a ``default_headers`` policy never goes out in its place);
- it reads no ``x-agentcc-config``, ``x-agentcc-guardrail-policy``, ``x-agentcc-session-name`` /
  ``-path``, ``x-agentcc-metadata-{key}``, ``x-agentcc-user-id``, ``x-agentcc-property-*``,
  request ``x-agentcc-request-id``, ``x-agentcc-cache-enabled`` or ``x-agentcc-sdk-version``: the
  parameters behind them are accepted, not sent, and warned about once on the ``agentcc`` logger;
- one trailing ``/v1`` is removed from a base URL before the client adds its own (once, also for
  ``Gateway`` and for a client made by ``with_options()``);
- header layers merge case-insensitively: a later layer replaces an earlier one, and each header is
  sent once.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx

from fi.gateway import AgentCC, AsyncAgentCC, AsyncGateway, Gateway
from fi.gateway._env import clean_base_url, openai_base_url
from fi.gateway._gateway_config import (
    CacheConfig,
    FallbackConfig,
    FallbackTarget,
    GatewayConfig,
    GuardrailConfig,
    RetryConfig,
    TimeoutConfig,
    create_headers,
)
from fi.gateway._header_contract import reset_warnings
from fi.gateway._utils import check_valid_key, health_check, return_raw_request

BASE = "https://gw.test"
CHAT = f"{BASE}/v1/chat/completions"
KEY = "sk-agentcc-test"
MSG = [{"role": "user", "content": "hello"}]
COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": "gpt-4o-mini",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("FI_GATEWAY_API_KEY", "FI_GATEWAY_URL", "AGENTCC_API_KEY", "AGENTCC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    reset_warnings()
    yield
    reset_warnings()


def _agentcc_names(request: httpx.Request) -> list[str]:
    return sorted(k for k in request.headers.keys() if k.lower().startswith("x-agentcc-"))


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "agentcc" and r.levelno == logging.WARNING]


def _send(client_kwargs: dict[str, Any] | None = None, **create_kwargs: Any) -> httpx.Request:
    """One chat completion through AgentCC against a mocked gateway; returns the request sent."""
    with respx.mock:
        route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        client = AgentCC(api_key=KEY, base_url=BASE, **(client_kwargs or {}))
        client.chat.completions.create(model="gpt-4o-mini", messages=MSG, **create_kwargs)
        return route.calls.last.request


# ----------------------------------------------------------------------------- base URL


@respx.mock
def test_default_url_has_a_single_v1() -> None:
    route = respx.post("https://gateway.futureagi.com/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=COMPLETION)
    )
    Gateway(api_key=KEY).chat.completions.create(model="gpt-4o-mini", messages=MSG)
    assert str(route.calls.last.request.url) == "https://gateway.futureagi.com/v1/chat/completions"


@pytest.mark.parametrize(
    ("base_url", "sent_to"),
    [
        ("https://gw.test", "https://gw.test/v1/chat/completions"),
        ("https://gw.test/v1", "https://gw.test/v1/chat/completions"),
        ("https://gw.test/v1/", "https://gw.test/v1/chat/completions"),
        ("https://gw.test/proxy", "https://gw.test/proxy/v1/chat/completions"),
        ("https://gw.test/proxy/v1", "https://gw.test/proxy/v1/chat/completions"),
        # only one trailing /v1 is removed, and the match is case-sensitive like the gateway's routes
        ("https://gw.test/v1/v1", "https://gw.test/v1/v1/chat/completions"),
        ("https://gw.test/V1", "https://gw.test/V1/v1/chat/completions"),
    ],
)
@pytest.mark.parametrize("client_class", [AgentCC, Gateway])
def test_user_base_url_gets_exactly_one_v1(client_class: Any, base_url: str, sent_to: str) -> None:
    with respx.mock:
        route = respx.post(sent_to).mock(return_value=httpx.Response(200, json=COMPLETION))
        client_class(api_key=KEY, base_url=base_url).chat.completions.create(model="gpt-4o-mini", messages=MSG)
        assert str(route.calls.last.request.url) == sent_to


@pytest.mark.parametrize("variable", ["AGENTCC_BASE_URL", "FI_GATEWAY_URL"])
def test_env_base_url_with_v1(monkeypatch: pytest.MonkeyPatch, variable: str) -> None:
    monkeypatch.setenv(variable, "https://gw.test/v1/")
    with respx.mock:
        route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        AgentCC(api_key=KEY).chat.completions.create(model="gpt-4o-mini", messages=MSG)
        assert str(route.calls.last.request.url) == CHAT


@respx.mock
async def test_async_gateway_with_v1_url() -> None:
    route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
    gw = AsyncGateway(api_key=KEY, base_url=f"{BASE}/v1")
    await gw.chat.completions.create(model="gpt-4o-mini", messages=MSG)
    await gw.aclose()
    assert str(route.calls.last.request.url) == CHAT


@pytest.mark.parametrize("client_class", [AgentCC, Gateway, AsyncAgentCC, AsyncGateway])
@pytest.mark.parametrize(
    ("base_url", "kept"),
    [
        ("https://gw.test/v1", "https://gw.test"),
        ("https://gw.test/v1/v1", "https://gw.test/v1"),
        ("https://gw.test/x/v1/v1", "https://gw.test/x/v1"),
    ],
)
def test_base_url_is_cleaned_once(client_class: Any, base_url: str, kept: str) -> None:
    """Gateway does not clean before AgentCC does, and with_options() does not clean the cleaned URL again."""
    client = client_class(api_key=KEY, base_url=base_url)
    assert client._base_url == kept
    derived = client.with_options(timeout=5.0)
    assert derived._base_url == kept
    assert derived.with_options(max_retries=0)._base_url == kept


@pytest.mark.parametrize("variable", ["AGENTCC_BASE_URL", "FI_GATEWAY_URL"])
def test_gateway_env_base_url_is_cleaned_once(monkeypatch: pytest.MonkeyPatch, variable: str) -> None:
    monkeypatch.setenv(variable, "https://gw.test/v1/v1")
    assert Gateway(api_key=KEY)._base_url == "https://gw.test/v1"


def test_with_options_client_calls_the_same_url() -> None:
    sent_to = "https://gw.test/x/v1/v1/chat/completions"
    with respx.mock:
        route = respx.post(sent_to).mock(return_value=httpx.Response(200, json=COMPLETION))
        Gateway(api_key=KEY, base_url="https://gw.test/x/v1/v1").with_options(timeout=5.0).chat.completions.create(
            model="gpt-4o-mini", messages=MSG
        )
        assert str(route.calls.last.request.url) == sent_to


@pytest.mark.parametrize(
    ("url", "cleaned"),
    [
        ("https://gw.test", "https://gw.test"),
        ("https://gw.test/", "https://gw.test"),
        ("https://gw.test/v1", "https://gw.test"),
        ("https://gw.test/v1/", "https://gw.test"),
        ("https://gw.test/v1//", "https://gw.test"),
        ("https://gw.test/proxy/v1", "https://gw.test/proxy"),
        ("https://gw.test/v10", "https://gw.test/v10"),
        ("https://gw.test/api/v1x", "https://gw.test/api/v1x"),
        ("https://gw.test/V1", "https://gw.test/V1"),
        ("", ""),
        # surrounding whitespace, and a query string or fragment, are removed before the /v1 rule
        ("  https://gw.test/v1/  ", "https://gw.test"),
        ("\thttps://gw.test/proxy/v1\n", "https://gw.test/proxy"),
        ("https://gw.test/v1?tenant=a", "https://gw.test"),
        ("https://gw.test/v1/?tenant=a", "https://gw.test"),
        ("https://gw.test/proxy/v1#section", "https://gw.test/proxy"),
        ("https://gw.test/x?a=1#f", "https://gw.test/x"),
        ("https://gw.test/x#f?a=1", "https://gw.test/x"),
        (" https://gw.test/v1/v1?a=1 ", "https://gw.test/v1"),
        ("https://gw.test?a=1", "https://gw.test"),
        ("   ", ""),
    ],
)
def test_clean_base_url(url: str, cleaned: str) -> None:
    assert clean_base_url(url) == cleaned


@pytest.mark.parametrize("client_class", [AgentCC, Gateway])
def test_base_url_with_whitespace_and_query_calls_the_plain_url(client_class: Any) -> None:
    with respx.mock:
        route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        client_class(api_key=KEY, base_url=" https://gw.test/v1/?tenant=a\n").chat.completions.create(
            model="gpt-4o-mini", messages=MSG
        )
        assert str(route.calls.last.request.url) == CHAT


def test_openai_base_url_default_and_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    """AGENTCC_GATEWAY_URL is this value: for an OpenAI-style SDK, which does not add /v1 itself."""
    assert openai_base_url() == "https://gateway.futureagi.com/v1"
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://old.test")
    assert openai_base_url() == "https://old.test/v1"
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://old.test/v1/")
    assert openai_base_url() == "https://old.test/v1"
    monkeypatch.setenv("FI_GATEWAY_URL", "https://fi.test/proxy")
    assert openai_base_url() == "https://fi.test/proxy/v1"


@respx.mock
def test_agentcc_accepts_the_openai_style_gateway_url() -> None:
    """The /v1/v1 report: AgentCC(base_url=AGENTCC_GATEWAY_URL) must call /v1/chat/completions once."""
    route = respx.post("https://gateway.futureagi.com/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=COMPLETION)
    )
    AgentCC(api_key=KEY, base_url=openai_base_url()).chat.completions.create(model="gpt-4o-mini", messages=MSG)
    assert str(route.calls.last.request.url) == "https://gateway.futureagi.com/v1/chat/completions"


@respx.mock
def test_health_check_calls_healthz_once_v1_is_removed() -> None:
    route = respx.get(f"{BASE}/healthz").mock(return_value=httpx.Response(200, json={"status": "ok"}))
    assert health_check(base_url=f"{BASE}/v1/")["status"] == "ok"
    assert str(route.calls.last.request.url) == f"{BASE}/healthz"


def test_health_check_reads_fi_gateway_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FI_GATEWAY_URL", f"{BASE}/v1")
    monkeypatch.setenv("FI_GATEWAY_API_KEY", KEY)
    with respx.mock:
        route = respx.get(f"{BASE}/healthz").mock(return_value=httpx.Response(200))
        assert health_check()["status"] == "ok"
        assert route.calls.last.request.headers["authorization"] == f"Bearer {KEY}"


@respx.mock
def test_health_check_with_model_has_a_single_v1() -> None:
    route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
    assert health_check(model="gpt-4o-mini", api_key=KEY, base_url=f"{BASE}/v1")["status"] == "ok"
    assert str(route.calls.last.request.url) == CHAT


@respx.mock
def test_check_valid_key_has_a_single_v1() -> None:
    route = respx.get(f"{BASE}/v1/models").mock(return_value=httpx.Response(200, json={"data": []}))
    assert check_valid_key(KEY, f"{BASE}/v1") is True
    assert str(route.calls.last.request.url) == f"{BASE}/v1/models"


@pytest.mark.parametrize("base_url", [BASE, f"{BASE}/", f"{BASE}/v1", f"{BASE}/v1/"])
def test_return_raw_request_has_a_single_v1(base_url: str) -> None:
    assert return_raw_request(model="m", messages=[], base_url=base_url)["url"] == CHAT


# ----------------------------------------------------------------------------- headers the gateway reads


def test_headers_sent_on_a_chat_call() -> None:
    """Every x-agentcc-* header sent is one the gateway reads, in the format it parses."""
    request = _send(
        {
            "session_id": "sess-1",
            "metadata": {"team": "a"},
            "config": GatewayConfig(
                cache=CacheConfig(ttl=300, namespace="ns", force_refresh=True, enabled=False),
                timeout=TimeoutConfig(total=30),
            ),
        },
        trace_id="trace-1",
    )
    assert _agentcc_names(request) == [
        "x-agentcc-cache-force-refresh",
        "x-agentcc-cache-namespace",
        "x-agentcc-cache-ttl",
        "x-agentcc-metadata",
        "x-agentcc-request-timeout",
        "x-agentcc-session-id",
        "x-agentcc-trace-id",
    ]
    h = request.headers
    assert h["x-agentcc-session-id"] == "sess-1"
    assert h["x-agentcc-trace-id"] == "trace-1"
    assert json.loads(h["x-agentcc-metadata"]) == {"team": "a"}
    assert h["x-agentcc-cache-ttl"] == "300s"
    assert h["x-agentcc-cache-namespace"] == "ns"
    assert h["x-agentcc-cache-force-refresh"] == "true"
    assert h["x-agentcc-request-timeout"] == "30000"
    assert h["cache-control"] == "no-store"  # cache.enabled=False
    assert h["user-agent"].startswith("agentcc-python/")  # the version travels here, not in x-agentcc-sdk-version


@pytest.mark.parametrize(
    ("cache_ttl", "sent"),
    [(300, "300s"), (1.5, "1.5s"), (60.0, "60s"), ("300", "300s"), ("10m", "10m"), ("1h30m", "1h30m")],
)
def test_cache_ttl_is_a_duration(cache_ttl: Any, sent: str) -> None:
    """The gateway parses the TTL with a duration parser; a bare "300" is ignored there."""
    assert _send(cache_ttl=cache_ttl).headers["x-agentcc-cache-ttl"] == sent


@pytest.mark.parametrize(
    ("request_timeout", "sent"),
    [(30000, "30000"), (30000.7, "30000"), (1, "1"), ("30000", "30000"), (" 2500 ", "2500"), ("1500.9", "1500")],
)
def test_request_timeout_is_whole_milliseconds(
    request_timeout: Any, sent: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    assert _send(request_timeout=request_timeout).headers["x-agentcc-request-timeout"] == sent
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    "request_timeout",
    ["30s", "1m", "abc", "", "1e3", True, False, 0, 0.5, -5, float("nan"), float("inf")],
)
def test_request_timeout_the_gateway_ignores_is_not_sent(
    request_timeout: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A string with a unit, a bool or a value below 1 is ignored by the gateway: it is not sent, the
    call still goes through, and the agentcc logger warns once."""
    caplog.set_level(logging.WARNING, logger="agentcc")
    for _ in range(2):
        request = _send(request_timeout=request_timeout)
        assert "x-agentcc-request-timeout" not in request.headers
    messages = _warnings(caplog)
    assert len(messages) == 1
    assert "request_timeout" in messages[0] and "milliseconds" in messages[0]


@pytest.mark.parametrize("mode", ["log-only", "disabled", "strict"])
def test_guardrail_policy_param_is_x_guardrail_policy(mode: str) -> None:
    request = _send(guardrail_policy=mode)
    assert request.headers["x-guardrail-policy"] == mode
    assert "x-agentcc-guardrail-policy" not in request.headers


NOT_A_MODE = ["pg-1", "warn", "pii-filter,toxicity", "STRICT", "Disabled", "", 1, True, ["strict"]]


def _assert_refusal(error: pytest.ExceptionInfo[ValueError]) -> None:
    message = str(error.value)
    assert "guardrail_policy" in message
    for mode in ("'log-only'", "'disabled'", "'strict'"):
        assert mode in message
    assert "nothing was sent" in message
    assert "STRICT" not in message and "pg-1" not in message  # the value given is not echoed


@pytest.mark.parametrize("value", NOT_A_MODE)
def test_guardrail_policy_param_that_is_not_a_mode_raises(value: Any, caplog: pytest.LogCaptureFixture) -> None:
    """A per-request value that is not a mode is refused before anything is sent, on every call (the base
    code sent it and the gateway answered 400); it is not dropped with a once-only warning."""
    caplog.set_level(logging.WARNING, logger="agentcc")
    with respx.mock(assert_all_called=False) as router:
        route = router.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        client = AgentCC(api_key=KEY, base_url=BASE)
        for _ in range(2):
            with pytest.raises(ValueError) as error:
                client.chat.completions.create(model="gpt-4o-mini", messages=MSG, guardrail_policy=value)
            _assert_refusal(error)
        assert route.call_count == 0
    assert _warnings(caplog) == []


DISABLED_BY_DEFAULT = ["X-Guardrail-Policy", "x-guardrail-policy", "X-GUARDRAIL-POLICY"]


@pytest.mark.parametrize("default_name", DISABLED_BY_DEFAULT)
def test_policy_that_is_not_a_mode_does_not_fall_back_to_default_disabled(default_name: str) -> None:
    """default_headers turn guardrails off; a request asking for "STRICT" (not a mode) must not go out
    with that "disabled" still on it: it raises and no request reaches the gateway."""
    with respx.mock(assert_all_called=False) as router:
        route = router.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        client = AgentCC(api_key=KEY, base_url=BASE, default_headers={default_name: "disabled"})
        with pytest.raises(ValueError) as error:
            client.chat.completions.create(model="gpt-4o-mini", messages=MSG, guardrail_policy="STRICT")
        _assert_refusal(error)
        assert route.call_count == 0
        assert not route.called


@pytest.mark.parametrize("default_name", DISABLED_BY_DEFAULT)
async def test_async_policy_that_is_not_a_mode_does_not_fall_back_to_default_disabled(default_name: str) -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        client = AsyncAgentCC(api_key=KEY, base_url=BASE, default_headers={default_name: "disabled"})
        try:
            with pytest.raises(ValueError) as error:
                await client.chat.completions.create(model="gpt-4o-mini", messages=MSG, guardrail_policy="STRICT")
        finally:
            await client.aclose()
        _assert_refusal(error)
        assert route.call_count == 0


@pytest.mark.parametrize("default_name", DISABLED_BY_DEFAULT)
@pytest.mark.parametrize("mode", ["strict", "log-only"])
def test_per_request_mode_replaces_default_disabled_in_any_case(default_name: str, mode: str) -> None:
    """The per-request mode (level 6) replaces the default_headers policy (level 3) whatever the case of
    its name: exactly one X-Guardrail-Policy goes out, carrying the request's mode, and never "disabled"."""
    request = _send({"default_headers": {default_name: "disabled"}}, guardrail_policy=mode)
    assert request.headers.get_list("x-guardrail-policy") == [mode]  # one header, in any case, and not "disabled"


@pytest.mark.parametrize("default_name", DISABLED_BY_DEFAULT)
@pytest.mark.parametrize("mode", ["strict", "log-only"])
async def test_async_per_request_mode_replaces_default_disabled_in_any_case(default_name: str, mode: str) -> None:
    with respx.mock:
        route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        client = AsyncAgentCC(api_key=KEY, base_url=BASE, default_headers={default_name: "disabled"})
        try:
            await client.chat.completions.create(model="gpt-4o-mini", messages=MSG, guardrail_policy=mode)
        finally:
            await client.aclose()
        request = route.calls.last.request
    assert request.headers.get_list("x-guardrail-policy") == [mode]


def test_cache_control_param_is_sent() -> None:
    assert _send(cache_control="no-cache").headers["cache-control"] == "no-cache"


@pytest.mark.parametrize(
    "create_kwargs",
    [
        {"cache_control": "no-cache"},
        {"extra_headers": {"cache-control": "no-cache"}},
        {"extra_headers": {"CACHE-CONTROL": "no-cache"}},
        {"extra_headers": {"Cache-Control": "no-cache"}},
        {"extra_headers": [("cache-control", "no-cache")]},
    ],
)
def test_per_request_cache_control_replaces_the_configs_no_store(create_kwargs: dict[str, Any]) -> None:
    """Header names are case-insensitive: the per-request value replaces the config's, and only one is sent."""
    request = _send({"config": GatewayConfig(cache=CacheConfig(enabled=False))}, **create_kwargs)
    assert request.headers.get_list("cache-control") == ["no-cache"]


def test_config_cache_control_replaces_a_default_header_in_any_case() -> None:
    """The config (level 5) comes after default_headers (level 3), whatever the case of the name."""
    request = _send(
        {"default_headers": {"cache-control": "no-cache"}, "config": GatewayConfig(cache=CacheConfig(enabled=False))}
    )
    assert request.headers.get_list("cache-control") == ["no-store"]


def test_extra_headers_replace_sdk_headers_in_any_case() -> None:
    request = _send(extra_headers={"user-agent": "caller/1", "X-AgentCC-Trace-Id": "b"}, trace_id="a")
    assert request.headers.get_list("user-agent") == ["caller/1"]
    assert request.headers.get_list("x-agentcc-trace-id") == ["b"]


@pytest.mark.parametrize(
    "extra_headers",
    [[("X-Caller", "pairs"), ("cache-control", "no-cache")], (("X-Caller", "pairs"), ("cache-control", "no-cache"))],
    ids=["list", "tuple"],
)
def test_extra_headers_as_pairs_are_sent(extra_headers: Any) -> None:
    """(name, value) pairs work like a mapping, as dict.update accepts them, on the chat and embeddings routes."""
    request = _send({"config": GatewayConfig(cache=CacheConfig(enabled=False))}, extra_headers=extra_headers)
    assert request.headers.get_list("x-caller") == ["pairs"]
    assert request.headers.get_list("cache-control") == ["no-cache"]
    with respx.mock:
        route = respx.post(f"{BASE}/v1/embeddings").mock(
            return_value=httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [{"object": "embedding", "index": 0, "embedding": [0.1]}],
                    "model": "m",
                    "usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1},
                },
            )
        )
        AgentCC(api_key=KEY, base_url=BASE).embeddings.create(model="m", input="hi", extra_headers=extra_headers)
        assert route.calls.last.request.headers.get_list("x-caller") == ["pairs"]


EMBEDDINGS = {
    "object": "list",
    "data": [{"object": "embedding", "index": 0, "embedding": [0.1]}],
    "model": "m",
    "usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1},
}


def test_extra_headers_from_a_generator_are_sent_on_every_attempt() -> None:
    """An iterator of pairs is read once, into a dict, when the request options are built: the retry
    sends the same headers as the first attempt."""

    def pairs() -> Iterator[tuple[str, str]]:
        yield ("X-Caller", "generator")
        yield ("cache-control", "no-cache")

    with respx.mock:
        route = respx.post(f"{BASE}/v1/embeddings").mock(
            side_effect=[
                httpx.Response(503, json={"error": {"message": "busy"}}, headers={"retry-after": "0"}),
                httpx.Response(200, json=EMBEDDINGS),
            ]
        )
        AgentCC(api_key=KEY, base_url=BASE, max_retries=1).embeddings.create(
            model="m", input="hi", extra_headers=pairs()
        )
        assert route.call_count == 2
        for call in route.calls:
            assert call.request.headers.get_list("x-caller") == ["generator"]
            assert call.request.headers.get_list("cache-control") == ["no-cache"]


def test_request_options_hold_extra_headers_as_a_dict() -> None:
    from fi.gateway._base_client import RequestOptions

    given = {"X-Caller": "dict"}
    assert RequestOptions(method="POST", url="/v1/x", headers=given).headers is given
    pairs = RequestOptions(method="POST", url="/v1/x", headers=iter([("X-Caller", "pairs")]))  # type: ignore[arg-type]
    assert pairs.headers == {"X-Caller": "pairs"}
    assert RequestOptions(method="POST", url="/v1/x", headers=None).headers == {}  # type: ignore[arg-type]


@pytest.mark.parametrize("client_class", [AgentCC, AsyncAgentCC])
def test_with_options_extra_headers_replace_default_headers_in_any_case(client_class: Any) -> None:
    """with_options() merges like the request path: a later name replaces an earlier one whatever its case."""
    parent = client_class(api_key=KEY, base_url=BASE, default_headers={"X-Team": "a", "cache-control": "no-cache"})
    child = parent.with_options(extra_headers={"x-team": "b"}, trace_id="t-1")
    assert child._default_headers == {"cache-control": "no-cache", "x-team": "b", "x-agentcc-trace-id": "t-1"}
    grandchild = child.with_options(extra_headers=[("Cache-Control", "no-store"), ("X-AgentCC-Trace-Id", "t-2")])
    assert grandchild._default_headers == {"x-team": "b", "Cache-Control": "no-store", "X-AgentCC-Trace-Id": "t-2"}
    assert parent._default_headers == {"X-Team": "a", "cache-control": "no-cache"}  # the parent is unchanged


def test_with_options_chain_sends_the_latest_header_once() -> None:
    parent = AgentCC(api_key=KEY, base_url=BASE, default_headers={"cache-control": "a"})
    child = parent.with_options(extra_headers={"Cache-Control": "b"}).with_options(extra_headers={"cache-control": "c"})
    with respx.mock:
        route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        child.chat.completions.create(model="gpt-4o-mini", messages=MSG)
        assert route.calls.last.request.headers.get_list("cache-control") == ["c"]


# ----------------------------------------------------------------------------- headers the gateway does not read


def test_unread_request_params_are_not_sent_and_warn_once(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    for _ in range(2):
        request = _send(properties={"env": "prod"}, user_id="user-1", request_id="req-1")
        assert _agentcc_names(request) == []
        assert "user" not in json.loads(request.content)  # user_id is not copied into the body
    messages = _warnings(caplog)
    assert len(messages) == 3  # once per parameter, not once per call
    for param, header in (
        ("properties", "x-agentcc-property-*"),
        ("user_id", "x-agentcc-user-id"),
        ("request_id", "x-agentcc-request-id"),
    ):
        assert sum(param in m and header in m for m in messages) == 1


def test_session_sends_its_id_only_and_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    with respx.mock:
        route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        client = AgentCC(api_key=KEY, base_url=BASE)
        with client.session(session_id="sess-1", name="research", metadata={"k": "v"}) as sess:
            sess.step("search")
            client.chat.completions.create(model="gpt-4o-mini", messages=MSG)
            client.chat.completions.create(model="gpt-4o-mini", messages=MSG)
        assert route.call_count == 2
        for call in route.calls:
            assert _agentcc_names(call.request) == ["x-agentcc-session-id"]
            assert call.request.headers["x-agentcc-session-id"] == "sess-1"
    messages = _warnings(caplog)
    assert len(messages) == 3
    # one statement, as in the Session docstring: the name and path stay local and are not sent
    assert any("session name is not sent" in m and "stays local, on the Session" in m for m in messages)
    assert any("session path" in m and "stays local, on the Session" in m for m in messages)
    assert any("session metadata" in m for m in messages)


def test_gateway_config_sections_without_a_header_are_not_sent(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    cfg = GatewayConfig(
        fallback=FallbackConfig(targets=[FallbackTarget(model="m2")]),
        retry=RetryConfig(max_retries=3),
        guardrails=GuardrailConfig(input_guardrails=["pii-filter"]),
        cache=CacheConfig(strategy="semantic"),
        timeout=TimeoutConfig(connect=5.0),
    )
    request = _send({"config": cfg})
    assert _agentcc_names(request) == []  # none of these sections has a header
    assert "x-guardrail-policy" not in request.headers  # policy ids are key/org configuration
    assert cfg.to_headers() == {}
    messages = _warnings(caplog)
    assert len(messages) == 1  # one message for the fields, given once
    for name in ("fallback", "retry", "guardrails", "cache.strategy", "timeout.connect"):
        assert name in messages[0]


def test_honoured_config_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    cfg = GatewayConfig(cache=CacheConfig(ttl=300, namespace="prod", enabled=False), timeout=TimeoutConfig(total=30))
    assert cfg.to_headers() == {
        "x-agentcc-cache-ttl": "300s",
        "x-agentcc-cache-namespace": "prod",
        "Cache-Control": "no-store",
        "x-agentcc-request-timeout": "30000",
    }
    _send({"session_id": "s", "config": cfg}, trace_id="t", cache_ttl="5m")
    with respx.mock:
        respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        client = AgentCC(api_key=KEY, base_url=BASE)
        with client.session():
            client.chat.completions.create(model="gpt-4o-mini", messages=MSG)
    assert _warnings(caplog) == []


def test_caller_headers_are_sent_as_given() -> None:
    """Only SDK parameters are filtered; headers the caller writes are the caller's own."""
    request = _send({"default_headers": {"x-agentcc-property-team": "a"}}, extra_headers={"x-custom": "1"})
    assert request.headers["x-agentcc-property-team"] == "a"
    assert request.headers["x-custom"] == "1"


# ----------------------------------------------------------------------------- create_headers / config helpers


@pytest.mark.parametrize("mode", ["log-only", "disabled", "strict"])
def test_create_headers_guardrail_mode(mode: str) -> None:
    assert create_headers(guardrail_policy=mode) == {"X-Guardrail-Policy": mode}


@pytest.mark.parametrize("value", ["STRICT", "", 1, "pg-1", "warn", "pii-filter,toxicity"])
def test_create_headers_guardrail_value_that_is_not_a_mode_raises(
    value: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The same rule as the per-request parameter: any other value raises the same ValueError, on every
    call, instead of returning headers without X-Guardrail-Policy (which a lower layer's policy, such as
    a default "disabled", would then fill)."""
    caplog.set_level(logging.WARNING, logger="agentcc")
    for _ in range(2):
        with pytest.raises(ValueError) as error:
            create_headers(api_key=KEY, guardrail_policy=value)
        _assert_refusal(error)
        assert KEY not in str(error.value)
    assert _warnings(caplog) == []


def test_create_headers_and_the_request_parameter_raise_the_same_error() -> None:
    with pytest.raises(ValueError) as from_helper:
        create_headers(guardrail_policy="STRICT")
    with respx.mock(assert_all_called=False) as router:
        route = router.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        with pytest.raises(ValueError) as from_request:
            AgentCC(api_key=KEY, base_url=BASE).chat.completions.create(
                model="gpt-4o-mini", messages=MSG, guardrail_policy="STRICT"
            )
        assert route.call_count == 0
    assert str(from_helper.value) == str(from_request.value)


def test_create_headers_sends_only_what_the_gateway_reads(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    headers = create_headers(
        api_key=KEY,
        trace_id="t",
        session_id="s",
        session_name="n",
        session_path="/p",
        metadata={"k": "v"},
        user_id="u",
        request_id="r",
        cache_ttl=120,
        properties={"org": "o"},
        config=GatewayConfig(retry=RetryConfig(), cache=CacheConfig(enabled=False)),
    )
    assert headers == {
        "Authorization": f"Bearer {KEY}",
        "x-agentcc-trace-id": "t",
        "x-agentcc-session-id": "s",
        "x-agentcc-metadata": '{"k":"v"}',
        "x-agentcc-cache-ttl": "120s",
        "Cache-Control": "no-store",
    }
    messages = " ".join(_warnings(caplog))
    for name in ("session_name", "session_path", "user_id", "request_id", "properties", "retry"):
        assert name in messages


def test_pydantic_gateway_config_headers(caplog: pytest.LogCaptureFixture) -> None:
    from fi.gateway.config import CacheConfig as PydanticCacheConfig
    from fi.gateway.config import GatewayConfig as PydanticGatewayConfig
    from fi.gateway.config import RetryConfig as PydanticRetryConfig

    caplog.set_level(logging.WARNING, logger="agentcc")
    cfg = PydanticGatewayConfig(
        cache=PydanticCacheConfig(ttl="300", namespace="ns", enabled=False),
        retry=PydanticRetryConfig(max_retries=3),
    )
    assert cfg.to_headers() == {
        "x-agentcc-cache-ttl": "300s",
        "x-agentcc-cache-namespace": "ns",
        "Cache-Control": "no-store",
    }
    assert "retry" in " ".join(_warnings(caplog))


def test_pydantic_cache_config_sends_what_the_caller_set() -> None:
    """An explicit value equal to the model default is still the caller's choice: ttl="1h" must reach the
    gateway, whose own TTL otherwise applies. Left unset, neither header is sent."""
    from fi.gateway.config import CacheConfig as PydanticCacheConfig
    from fi.gateway.config import GatewayConfig as PydanticGatewayConfig

    explicit = PydanticGatewayConfig(cache=PydanticCacheConfig(ttl="1h", namespace="default"))
    assert explicit.to_headers() == {"x-agentcc-cache-ttl": "1h", "x-agentcc-cache-namespace": "default"}
    assert PydanticGatewayConfig(cache=PydanticCacheConfig()).to_headers() == {}
    assert PydanticGatewayConfig(cache=PydanticCacheConfig(ttl="1h")).to_headers() == {"x-agentcc-cache-ttl": "1h"}


@pytest.mark.parametrize(
    "cache_kwargs",
    [
        {},
        {"mode": "semantic", "semantic_threshold": 0.85},
        {"ttl": "1h"},
        {"namespace": "default"},
        {"ttl": "1h", "namespace": "default"},
        {"ttl": "5m", "namespace": "ns", "enabled": False, "force_refresh": True},
    ],
)
def test_pydantic_config_json_round_trip_sends_the_same_headers(cache_kwargs: dict[str, Any]) -> None:
    """A config saved with to_json() and loaded back sends what the original sent: default ttl/namespace
    values the caller never set are not written, so they don't come back as explicit headers."""
    from fi.gateway.config import CacheConfig as PydanticCacheConfig
    from fi.gateway.config import GatewayConfig as PydanticGatewayConfig

    cfg = PydanticGatewayConfig(cache=PydanticCacheConfig(**cache_kwargs))
    reloaded = PydanticGatewayConfig.model_validate_json(cfg.to_json())
    assert reloaded.to_headers() == cfg.to_headers()
    assert reloaded.cache is not None and cfg.cache is not None
    assert reloaded.cache.ttl == cfg.cache.ttl
    assert reloaded.cache.namespace == cfg.cache.namespace
