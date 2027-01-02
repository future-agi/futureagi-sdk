"""The request headers and URLs the client sends match what the AgentCC gateway reads.

Pins, on the wire (respx), each header decision and the base-URL handling:

- the gateway reads trace id, session id, the JSON metadata header, the request timeout (integer
  milliseconds), the cache TTL as a duration (``300s``), cache namespace / force refresh,
  ``Cache-Control`` and ``X-Guardrail-Policy`` (``log-only`` / ``disabled`` / ``strict`` only);
- it reads ``x-agentcc-request-id``, ``x-agentcc-session-name`` / ``-path``, ``x-agentcc-property-*``
  and the ``fallback``, ``retry`` and ``mirror`` sections of ``x-agentcc-config``, and answers 400 to a
  value outside its limits: such a value is brought to the limit or left out, with one warning;
- the other settings are accepted, not sent, and warned about once on the ``agentcc`` logger;
- one trailing ``/v1`` is removed from a base URL before the client adds its own (once, also for
  ``Gateway`` and for a client made by ``with_options()``);
- header layers merge case-insensitively: a later layer replaces an earlier one, and each header is
  sent once.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from enum import Enum
from typing import Any

import httpx
import pytest
import respx

from fi.gateway import AgentCC, APIStatusError, AsyncAgentCC, AsyncGateway, Gateway
from fi.gateway._env import clean_base_url, openai_base_url
from fi.gateway._gateway_config import (
    CacheConfig,
    ConditionalRoutingConfig,
    FallbackConfig,
    FallbackTarget,
    GatewayConfig,
    GuardrailConfig,
    LoadBalanceConfig,
    LoadBalanceTarget,
    RetryConfig,
    TimeoutConfig,
    TrafficMirrorConfig,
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
    ],
)
def test_clean_base_url(url: str, cleaned: str) -> None:
    assert clean_base_url(url) == cleaned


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


@pytest.mark.parametrize(("request_timeout", "sent"), [(30000, "30000"), (30000.7, "30000")])
def test_request_timeout_is_whole_milliseconds(request_timeout: Any, sent: str) -> None:
    assert _send(request_timeout=request_timeout).headers["x-agentcc-request-timeout"] == sent


@pytest.mark.parametrize("mode", ["log-only", "disabled", "strict"])
def test_guardrail_policy_param_is_x_guardrail_policy(mode: str) -> None:
    request = _send(guardrail_policy=mode)
    assert request.headers["x-guardrail-policy"] == mode
    assert "x-agentcc-guardrail-policy" not in request.headers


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


# ----------------------------------------------------------------------------- what the gateway records


def test_properties_and_request_id_are_sent(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    for _ in range(2):
        request = _send(properties={"env": "prod"}, user_id="user-1", request_id="req-1")
        assert _agentcc_names(request) == ["x-agentcc-property-env", "x-agentcc-request-id"]
        assert request.headers["x-agentcc-property-env"] == "prod"
        assert request.headers["x-agentcc-request-id"] == "req-1"
        assert "user" not in json.loads(request.content)  # user_id is not copied into the body
    (message,) = _warnings(caplog)  # once, not once per call
    assert "user_id is not sent" in message


def test_a_label_the_gateway_would_refuse_is_left_out(caplog: pytest.LogCaptureFixture) -> None:
    """The gateway answers 400 to these; the request goes out without them, as it did before they were sent."""
    caplog.set_level(logging.WARNING, logger="agentcc")
    properties = {"ok": "x" * 1024, "long": "x" * 1025, "city": "Zürich", "bad name": "x", "n" * 65: "x", "line": "a\nb", "empty": ""}
    request = _send(properties=properties, request_id="r" * 256)
    assert _agentcc_names(request) == ["x-agentcc-property-ok"]
    messages = _warnings(caplog)
    assert len(messages) == 6
    for name in ("long", "city", "bad name", "line", "request_id"):
        assert sum(name in message for message in messages) == 1
    assert create_headers(session_name="n" * 256, session_path="/" + "p" * 1024) == {}


def test_spaces_around_a_label_are_not_sent(caplog: pytest.LogCaptureFixture) -> None:
    """A header cannot start or end with a space: the HTTP library refuses the request."""
    caplog.set_level(logging.WARNING, logger="agentcc")
    request = _send(request_id=" a ", properties={"team": "ml \n", "two words": "x", "note": " a  b"})
    assert request.headers["x-agentcc-request-id"] == "a"
    assert request.headers["x-agentcc-property-team"] == "ml"
    assert request.headers["x-agentcc-property-note"] == "a  b"
    assert len(_warnings(caplog)) == 1  # the name with a space
    with respx.mock:
        route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        client = AgentCC(api_key=KEY, base_url=BASE)
        with client.session(name="checkout ") as session:
            session.step("search ")
            client.chat.completions.create(model="m", messages=MSG)
        sent = route.calls.last.request.headers
    assert (sent["x-agentcc-session-name"], sent["x-agentcc-session-path"]) == ("checkout", "/search")
    assert (session.name, session.path) == ("checkout ", "/search ")

    caplog.clear()
    assert _agentcc_names(_send(request_id=" ")) == []
    (message,) = _warnings(caplog)
    assert "request_id is not sent" in message


class Label(str, Enum):
    PROD = "prod"
    TIER = "tier"


class Plan(Enum):
    GOLD = "gold"
    LEVEL = 3


def test_an_enum_is_sent_as_its_value(caplog: pytest.LogCaptureFixture) -> None:
    """``request_metadata`` holds ``prod`` for ``Label.PROD``, and a key's rules may allow only that."""
    caplog.set_level(logging.WARNING, logger="agentcc")
    properties: Any = {"env": Label.PROD, Label.TIER: Plan.GOLD, "level": Plan.LEVEL}
    with respx.mock:
        route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        client = AgentCC(api_key=KEY, base_url=BASE)
        with client.session(session_id="s", name=Label.PROD) as session:
            session.step(Label.PROD)
            session.step("search")
            client.chat.completions.create(model="m", messages=MSG, properties=properties, request_id=Label.PROD)
        sent = route.calls.last.request.headers
    labels = {
        "x-agentcc-property-env": "prod",
        "x-agentcc-property-tier": "gold",
        "x-agentcc-request-id": "prod",
        "x-agentcc-session-name": "prod",
        "x-agentcc-session-path": "/prod/search",
    }
    assert {name: value for name, value in sent.items() if name.startswith("x-agentcc-")} == {"x-agentcc-session-id": "s", **labels}
    assert session.path == "/prod/search"
    (message,) = _warnings(caplog)  # a number is not sent, also as the value of an Enum
    assert "properties['level'] is not sent" in message
    headers = create_headers(
        properties=properties, request_id=Label.PROD, session_name=Label.PROD, session_path="/prod/search"
    )
    assert headers == labels and {type(value) for value in headers.values()} == {str}


@pytest.mark.parametrize(
    ("properties", "sent", "warnings"),
    [
        ({1: "a"}, ["x-agentcc-property-1"], 0),
        ([("team", "a")], ["x-agentcc-property-team"], 0),
        ({"team": None, "n": "3"}, ["x-agentcc-property-n"], 0),
        # Sent as text, a key whose rules say "number" refuses the request; sent as a number, one that says "string".
        ({"team": "a", "tier": 3, "rate": 1.5, "beta": True}, ["x-agentcc-property-team"], 3),
        ("team=a", [], 1),
        (["a"], [], 1),
        (5, [], 1),
    ],
)
def test_properties_of_another_type_do_not_fail_the_request(
    properties: Any, sent: list[str], warnings: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    assert _agentcc_names(_send(properties=properties)) == sent
    assert len(_warnings(caplog)) == warnings


def _named(count: int, prefix: str = "k", value: str = "v") -> dict[str, str]:
    return {f"{prefix}{i}": value for i in range(count)}


def _labels_sent(request: httpx.Request) -> list[str]:
    """The labels on the request, without the properties called k0, k1, ..."""
    starts = ("x-agentcc-property-", "x-agentcc-session-name", "x-agentcc-session-path", "x-agentcc-request-id")
    names = [name.replace("x-agentcc-", "") for name in _agentcc_names(request) if name.startswith(starts)]
    return [name for name in names if not name.startswith("property-k")]


@pytest.mark.parametrize(
    ("create_kwargs", "sent", "left_out"),
    [
        ({"request_metadata": _named(62)}, ["session-name", "session-path"], []),
        ({"request_metadata": _named(63)}, ["session-name"], ["session path"]),
        ({"request_metadata": _named(64)}, [], ["session name", "session path"]),
        ({"request_metadata": _named(62), "request_id": "r"}, ["session-name", "session-path"], ["request_id"]),
        ({"request_metadata": _named(61), "properties": {"a": "1", "b": "2"}, "request_id": "r"},
         ["property-a", "property-b", "session-name"], ["session path", "request_id"]),
        ({"properties": _named(66)}, [], ["properties['k64']", "properties['k65']", "session name", "session path"]),
        # The metadata of the body counts too, and a name in both counts once.
        ({"metadata": _named(63)}, ["session-name"], ["session path"]),
        ({"metadata": _named(32), "request_metadata": _named(31, "m")}, ["session-name"], ["session path"]),
        ({"metadata": _named(62), "request_metadata": _named(62)}, ["session-name", "session-path"], []),
        ({"request_metadata": {**_named(62), "session_name": "own"}}, ["session-path"], ["session name"]),
    ],
)  # fmt: skip
@pytest.mark.parametrize("stream", [False, True])
def test_labels_leave_the_64_metadata_names_of_a_request_to_the_metadata(
    create_kwargs: dict[str, Any], sent: list[str], left_out: list[str], stream: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    with respx.mock:
        route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        client = AgentCC(api_key=KEY, base_url=BASE)
        with client.session(name="checkout") as session:
            session.step("search")
            for _ in range(2):
                client.chat.completions.create(model="m", messages=MSG, stream=stream, **create_kwargs)
        request = route.calls.last.request
    assert _labels_sent(request) == sent
    metadata = create_kwargs.get("request_metadata")
    assert request.headers.get("x-agentcc-metadata") == (metadata and json.dumps(metadata, separators=(",", ":")))
    messages = _warnings(caplog)
    assert [message.partition(". ")[0] for message in messages] == ([f"fi.gateway: not sent: {', '.join(left_out)}"] if left_out else [])


async def test_labels_of_an_async_client_with_metadata() -> None:
    with respx.mock:
        route = respx.post(f"{BASE}/v1/responses").mock(return_value=httpx.Response(200, json={"id": "r", "output": []}))
        async with AsyncAgentCC(api_key=KEY, base_url=BASE, metadata=_named(40)) as client, client.session(name="checkout"):
            await client.responses.create(model="m", input="q", metadata=_named(23, "b"), request_id="r")
    assert _labels_sent(route.calls.last.request) == ["session-name"]


def test_a_later_call_names_only_what_is_new(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    _send(request_metadata=_named(64), request_id="r")
    _send(request_metadata=_named(64), request_id="r", properties={"team": "a"})
    assert [message.partition(". ")[0] for message in _warnings(caplog)] == [
        "fi.gateway: not sent: request_id",
        "fi.gateway: not sent: properties['team']",
    ]


@pytest.mark.parametrize(
    ("client_kwargs", "create_kwargs"),
    [
        ({}, {"request_metadata": {"tier": 3}}),
        ({"metadata": {"tier": 3}}, {}),
        ({}, {"metadata": {"tier": 3}}),
        ({}, {"metadata": {Label.TIER: 3}}),
        ({}, {"extra_headers": {"x-agentcc-config": '{"metadata":{"tier":3}}'}}),
        ({}, {"extra_headers": {b"X-AgentCC-Metadata": b'{"tier":3}'}}),
        ({}, {"extra_headers": {b"X-AgentCC-Property-Tier": b"own"}}),
    ],
)
def test_a_value_the_caller_gives_in_the_metadata_or_a_header_is_kept(
    client_kwargs: dict[str, Any], create_kwargs: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """The gateway would record the property in its place, as text, and refuse it when the name is a number by its rules."""
    caplog.set_level(logging.WARNING, logger="agentcc")
    for _ in range(2):
        request = _send(client_kwargs, properties={"tier": "vip", "team": "a"}, **create_kwargs)
    assert "vip" not in request.headers.values()
    assert request.headers["x-agentcc-property-team"] == "a"
    (message,) = _warnings(caplog)
    assert message.startswith("fi.gateway: not sent: properties['tier']. The metadata")


def test_a_value_in_the_metadata_of_a_speech_call_is_kept() -> None:
    """The gateway checks it against the rules of a key, as it does for the calls above."""
    with respx.mock:
        route = respx.post(f"{BASE}/v1/audio/speech").mock(return_value=httpx.Response(200, content=b"ID3"))
        AgentCC(api_key=KEY, base_url=BASE).audio.speech.create(
            model="m", input="q", voice="v", extra_body={"metadata": {"tier": 3}}, properties={"tier": "vip", "team": "a"}
        )
    assert _labels_sent(route.calls.last.request) == ["property-team"]


def test_a_property_goes_between_a_default_header_and_an_extra_header() -> None:
    own = {"X-AgentCC-Property-Tier": "own"}
    assert _send({"default_headers": own}, properties={"tier": "vip"}).headers["x-agentcc-property-tier"] == "vip"
    assert _send(extra_headers=own, properties={"tier": "vip"}).headers["x-agentcc-property-tier"] == "own"


def test_create_headers_keeps_the_value_of_the_metadata() -> None:
    headers = create_headers(metadata={"tier": 3, "session_name": "own"}, properties={"tier": "3"}, session_name="s")
    assert headers == {"x-agentcc-metadata": '{"tier":3,"session_name":"own"}'}


RAW_HEADERS = {b"X-Request-Start": b"t=1", b"x-correlation-id": b"abc-1"}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("properties", [None, {"team": "a"}])
@pytest.mark.parametrize("given_to", ["client", "call"])
def test_header_names_as_bytes_are_sent(given_to: str, properties: dict[str, str] | None, stream: bool) -> None:
    """A web framework gives them so: ``extra_headers=dict(request.headers.raw)``."""
    client_kwargs = {"default_headers": RAW_HEADERS} if given_to == "client" else {}
    create_kwargs = {"extra_headers": RAW_HEADERS} if given_to == "call" else {}
    request = _send(client_kwargs, properties=properties, stream=stream, **create_kwargs)
    assert (request.headers["x-request-start"], request.headers["x-correlation-id"]) == ("t=1", "abc-1")
    assert request.headers.get("x-agentcc-property-team") == (properties and "a")


async def test_header_names_as_bytes_are_sent_by_an_async_client() -> None:
    with respx.mock:
        route = respx.post(CHAT).mock(return_value=httpx.Response(200, json=COMPLETION))
        async with AsyncAgentCC(api_key=KEY, base_url=BASE, default_headers=RAW_HEADERS) as client:
            await client.chat.completions.create(model="m", messages=MSG)
    assert route.calls.last.request.headers["x-correlation-id"] == "abc-1"


def test_labels_and_metadata_with_names_as_bytes_count() -> None:
    own = {f"X-AgentCC-Property-own{i}".encode(): b"v" for i in range(65)}
    assert len(_labels_sent(_send(extra_headers=own))) == 64
    metadata = json.dumps(_named(64)).encode()
    assert _labels_sent(_send(extra_headers={b"X-AgentCC-Metadata": metadata}, request_id="r")) == []
    # Of the same name as text and as bytes both go out, and the gateway reads the first.
    request = _send({"metadata": _named(64)}, extra_headers={b"x-agentcc-metadata": b'{"a":"b"}'}, request_id="r")
    assert request.headers.get_list("x-agentcc-metadata")[0] == json.dumps(_named(64), separators=(",", ":"))
    assert _labels_sent(request) == []


def test_labels_the_caller_wrote_go_before_those_of_parameters() -> None:
    own = {f"X-AgentCC-Property-own{i}": "v" for i in range(65)}
    sixty_four = dict(list(own.items())[:64])
    assert len(_labels_sent(_send(extra_headers=sixty_four))) == 64
    request = _send(extra_headers=sixty_four, properties={"team": "a"}, request_id="r")
    assert len(_labels_sent(request)) == 64 and "x-agentcc-property-team" not in request.headers
    assert len(_labels_sent(_send(extra_headers=own))) == 64  # the gateway answers 400 to the 65th

    # x-agentcc-config can hold the metadata or a label in place of the header
    config = {"metadata": _named(62), "property-team": "a"}
    request = _send(extra_headers={"x-agentcc-config": json.dumps(config)}, request_id="r", properties={"b": "1"})
    assert _labels_sent(request) == ["property-b"]


def test_labels_have_12_kb_of_a_request() -> None:
    """A proxy in front of the gateway may take 32 KB of headers, and the gateway 1 MB."""
    request = _send(properties=_named(64, value="v" * 1000), request_id="r")
    names = _agentcc_names(request)
    assert names == sorted([*(f"x-agentcc-property-k{i}" for i in range(11)), "x-agentcc-request-id"])
    assert sum(len(name) + len(request.headers[name]) + 4 for name in names) <= 12 * 1024
    assert len(_agentcc_names(_send(properties=_named(64, value="v" * 150)))) == 64
    own = {f"x-agentcc-property-own{i}": "v" * 1000 for i in range(40)}
    assert len(_labels_sent(_send(extra_headers=own))) == 40

    request = _send(request_metadata={"a": "v" * 1_045_000}, properties=_named(14, value="v" * 1000))
    assert _agentcc_names(request) == ["x-agentcc-metadata", "x-agentcc-property-k0", "x-agentcc-property-k1", "x-agentcc-property-k2"]


def test_create_headers_keeps_to_the_limits(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    headers = create_headers(metadata=_named(62), properties={"team": "a"}, session_name="s", session_path="/p", request_id="r")
    assert list(headers) == ["x-agentcc-metadata", "x-agentcc-session-name", "x-agentcc-property-team"]
    assert all(type(value) is str for value in headers.values())
    assert len(create_headers(properties=_named(65))) == 64
    assert len(_warnings(caplog)) == 2
    # Given to a client, they leave the room to the metadata of a request as well.
    assert _labels_sent(_send({"default_headers": headers}, request_metadata=_named(64))) == []


# ----------------------------------------------------------------------------- x-agentcc-config


def _config(**sections: Any) -> Any:
    headers = GatewayConfig(**sections).to_headers()
    return json.loads(headers["x-agentcc-config"]) if "x-agentcc-config" in headers else None


def test_fallback_retry_and_mirror_go_out_in_the_gateways_names(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    sections = {
        "fallback": FallbackConfig([FallbackTarget("m2"), FallbackTarget("m3", provider="openai")], on_status_codes=[429]),
        "retry": RetryConfig(max_retries=3, on_status_codes=[503], backoff_factor=0.1, backoff_max=2),
        "mirror": TrafficMirrorConfig(target_model="m4", target_provider="azure", sample_rate=0.5),
    }
    sent = json.loads(_send({"config": GatewayConfig(**sections)}).headers["x-agentcc-config"])
    assert sent == {
        "fallback": {"targets": [{"model": "m2"}, {"model": "m3", "provider": "openai"}], "on_status_codes": [429]},
        "retry": {
            "max_retries": 3,
            "on_status_codes": [503],
            "backoff": "exponential",
            "multiplier": 2,
            "initial_delay": 0.1,
            "max_delay": 2,
        },
        "mirror": {"enabled": True, "sample_rate": 0.5, "target_model": "m4", "target_provider": "azure"},
    }
    assert _config(mirror=TrafficMirrorConfig(enabled=False)) == {"mirror": {"enabled": False}}
    assert _warnings(caplog) == []


def test_defaults_leave_status_codes_and_backoff_to_the_gateway() -> None:
    assert _config(fallback=FallbackConfig([FallbackTarget("m2")]), retry=RetryConfig()) == {
        "fallback": {"targets": [{"model": "m2"}]},
        "retry": {"max_retries": 2},
    }
    # The same list, given by the caller or changed later, is the caller's choice.
    explicit = FallbackConfig([FallbackTarget("m2")], on_status_codes=[429, 500, 502, 503, 504])
    assert _config(fallback=explicit)["fallback"]["on_status_codes"] == [429, 500, 502, 503, 504]
    changed = RetryConfig()
    changed.on_status_codes.append(504)
    assert _config(retry=changed)["retry"]["on_status_codes"] == [429, 500, 502, 503, 504]


@pytest.mark.parametrize(
    ("sections", "sent", "named"),
    [
        ({"retry": RetryConfig(max_retries=9)}, {"retry": {"max_retries": 4}}, "retry.max_retries=9 is sent as 4"),
        ({"retry": RetryConfig(max_retries=-1, on_status_codes=[503])}, None, "retry is not sent: max_retries=-1"),
        ({"retry": RetryConfig(backoff_factor=float("nan"))}, {"retry": {"max_retries": 2}}, "backoff_factor and backoff_max"),
        ({"retry": RetryConfig(on_status_codes=[200])}, {"retry": {"max_retries": 2}}, "codes from 400 to 599"),
        ({"fallback": FallbackConfig()}, None, "fallback (without targets)"),
        ({"fallback": FallbackConfig([FallbackTarget("")])}, None, "a target of GatewayConfig.fallback is not sent"),
        (
            {"fallback": FallbackConfig([FallbackTarget("m2"), FallbackTarget("m3", provider="a/b")])},
            {"fallback": {"targets": [{"model": "m2"}]}},
            "a target of GatewayConfig.fallback is not sent",
        ),
        (
            {"fallback": FallbackConfig([FallbackTarget("m2")] * 16)},
            {"fallback": {"targets": [{"model": "m2"}] * 15}},
            "fallback targets=16 is sent as 15",
        ),
        (
            {"fallback": FallbackConfig([FallbackTarget("m2", override_params={"temperature": 0})])},
            {"fallback": {"targets": [{"model": "m2"}]}},
            "fallback.targets.override_params",
        ),
        ({"mirror": TrafficMirrorConfig()}, None, "mirror is not sent"),
        ({"mirror": TrafficMirrorConfig(target_model="m4", sample_rate=2)}, None, "mirror is not sent"),
        # 15 targets with the longest names fit, unless the names are not ASCII: a header holds six characters for each
        (
            {"fallback": FallbackConfig([FallbackTarget("ж" * 128, provider="ж" * 64)] * 15), "retry": RetryConfig()},
            None,
            "fallback, retry of the config not sent: 17",
        ),
    ],
)
def test_config_outside_the_gateways_limits(
    sections: dict[str, Any], sent: Any, named: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    for _ in range(2):
        assert _config(**sections) == sent
    (message,) = _warnings(caplog)
    assert named in message


@pytest.mark.parametrize(
    "fallback",
    [
        FallbackConfig(targets=["m2"]),  # type: ignore[list-item]
        FallbackConfig(targets="m2"),  # type: ignore[arg-type]
        FallbackConfig(targets=[{"model": "m2"}]),  # type: ignore[list-item]
        FallbackConfig(targets=FallbackTarget("m2")),  # type: ignore[arg-type]
    ],
)
def test_a_target_may_be_a_model_name_or_a_dict(fallback: FallbackConfig, caplog: pytest.LogCaptureFixture) -> None:
    assert _config(fallback=fallback) == {"fallback": {"targets": [{"model": "m2"}]}}
    assert _config(fallback=FallbackConfig([FallbackTarget("m2")], on_status_codes=503)) == {  # type: ignore[arg-type]
        "fallback": {"targets": [{"model": "m2"}], "on_status_codes": [503]}
    }
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    ("sections", "named"),
    [
        ({"fallback": {"targets": [{"model": "m2"}]}}, "fi.gateway.FallbackConfig, not a builtins.dict"),
        ({"fallback": FallbackConfig(targets=[None, 5])}, "a target of GatewayConfig.fallback is not sent"),
        ({"retry": {"max_retries": 2}}, "fi.gateway.RetryConfig, not a builtins.dict"),
        ({"retry": 3}, "fi.gateway.RetryConfig, not a builtins.int"),
        ({"retry": RetryConfig(max_retries=None)}, "retry is not sent: max_retries=None"),
        ({"mirror": {"target_model": "m4"}}, "fi.gateway.TrafficMirrorConfig, not a builtins.dict"),
    ],
)
def test_a_section_of_the_wrong_type_does_not_fail_the_request(
    sections: dict[str, Any], named: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    assert "x-agentcc-config" not in _send({"config": GatewayConfig(**sections)}).headers
    (message,) = _warnings(caplog)
    assert named in message


def _config_sent_with(ask: Any, use_async: bool, config: Any) -> Any:
    """The sections in the header of the one request `ask` makes."""
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(503, json={"error": {"message": "down"}})

    transport = httpx.MockTransport(answer)
    options: dict[str, Any] = {"api_key": KEY, "base_url": BASE, "max_retries": 0, "config": config}

    async def ask_async() -> None:
        async with httpx.AsyncClient(transport=transport) as http:
            await ask(AsyncAgentCC(**options, http_client=http))

    with pytest.raises(APIStatusError):
        if use_async:
            asyncio.run(ask_async())
        else:
            ask(AgentCC(**options, http_client=httpx.Client(transport=transport)))
    (request,) = seen
    return json.loads(request.headers.get("x-agentcc-config", "null"))


SECTIONS = {
    "fallback": FallbackConfig([FallbackTarget("m2")]),
    "retry": RetryConfig(),
    "mirror": TrafficMirrorConfig(target_model="m4"),
}


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_config_goes_out_where_the_gateway_applies_it(use_async: bool, caplog: pytest.LogCaptureFixture) -> None:
    """The gateway applies the three sections to chat completions, and mirrors no streamed answer."""
    caplog.set_level(logging.WARNING, logger="agentcc")
    config = GatewayConfig(**SECTIONS)
    chat = {"model": "m", "messages": MSG}
    sent = _config_sent_with(lambda c: c.chat.completions.create(**chat), use_async, config)
    assert list(sent) == ["fallback", "retry", "mirror"] and _warnings(caplog) == []

    sent = _config_sent_with(lambda c: c.chat.completions.create(**chat, stream=True), use_async, config)
    assert list(sent) == ["fallback", "retry"]
    (message,) = _warnings(caplog)
    assert "mirror" in message and "stream=True" in message

    others = [
        lambda c: c.embeddings.create(model="m", input="x"),
        lambda c: c.responses.create(model="m", input="x"),
        lambda c: c.responses.create(model="m", input="x", stream=True),
        lambda c: c.completions.create(model="m", prompt="x"),
        lambda c: c.audio.speech.create(model="m", input="x", voice="alloy"),
        lambda c: c.audio.transcriptions.create(model="m", file=("a.wav", b"RIFF")),
        lambda c: c.images.generate(model="m", prompt="x"),
    ]
    caplog.clear()
    assert _config_sent_with(lambda c: c.models.list(), use_async, config) is None
    assert _warnings(caplog) == []  # a list of models calls none
    for ask in others:
        assert _config_sent_with(ask, use_async, config) is None
    messages = _warnings(caplog)
    assert len(messages) == 3  # once per section, not once per call
    for name, message in zip(SECTIONS, messages):
        assert name in message and "/v1/embeddings" in message and "chat completions only" in message


def test_other_parts_of_the_config_go_out_with_every_endpoint(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")

    class Own:
        def to_headers(self) -> dict[str, str]:
            return {"x-agentcc-config": '{"cache-ttl":300,"retry":{"max_retries":1}}'}

    def ask(client: Any) -> Any:
        return client.embeddings.create(model="m", input="x")

    assert _config_sent_with(ask, False, Own()) == {"cache-ttl": 300}
    assert len(_warnings(caplog)) == 1
    caplog.clear()
    off = GatewayConfig(mirror=TrafficMirrorConfig(enabled=False), timeout=TimeoutConfig(total=1))
    assert _config_sent_with(ask, False, off) is None and _warnings(caplog) == []


def test_fifteen_targets_with_the_longest_names_are_sent() -> None:
    longest = FallbackConfig([FallbackTarget("m" * 256, provider="p" * 128)] * 15, on_status_codes=list(range(500, 532)))
    assert len(_config(fallback=longest)["fallback"]["targets"]) == 15


def test_long_delays_go_out_as_the_gateways_longest() -> None:
    sent = _config(retry=RetryConfig(backoff_factor=90, backoff_max=float("inf")))
    assert (sent["retry"]["initial_delay"], sent["retry"]["max_delay"]) == (60, 60)


@pytest.mark.parametrize("value", ["soon", True, -5, "", float("nan")])
def test_a_cache_ttl_the_gateway_ignores_is_named(value: Any, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    create_headers(cache_ttl=value)
    (message,) = _warnings(caplog)
    assert "cache_ttl" in message and repr(value) in message


@pytest.mark.parametrize("value", ["30s", True, 0, -1, 0.5])
def test_a_request_timeout_the_gateway_ignores_is_named(value: Any, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    _send(request_timeout=value)
    (message,) = _warnings(caplog)
    assert "request_timeout" in message and repr(value) in message
    assert GatewayConfig(timeout=TimeoutConfig(total=float("inf"))).to_headers() == {"x-agentcc-request-timeout": "inf"}


def test_printing_a_config_leaves_out_the_provider_key() -> None:
    from fi.gateway.config import Target

    for target in (LoadBalanceTarget("m", virtual_key="vk-1234"), Target(provider="p", virtual_key="vk-1234")):
        assert "vk-1234" not in repr(target) and target.virtual_key == "vk-1234"


# ----------------------------------------------------------------------------- headers the gateway does not read


def test_session_sends_id_name_and_path(caplog: pytest.LogCaptureFixture) -> None:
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
            assert _agentcc_names(call.request) == [f"x-agentcc-session-{part}" for part in ("id", "name", "path")]
            assert call.request.headers["x-agentcc-session-id"] == "sess-1"
            assert call.request.headers["x-agentcc-session-name"] == "research"
            assert call.request.headers["x-agentcc-session-path"] == "/search"
    (message,) = _warnings(caplog)
    assert "session metadata" in message


def test_gateway_config_sections_without_a_header_are_not_sent(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agentcc")
    cfg = GatewayConfig(
        load_balance=LoadBalanceConfig(targets=[LoadBalanceTarget("m2")]),
        routing=ConditionalRoutingConfig(default_target="m2"),
        cache=CacheConfig(strategy="semantic"),
        timeout=TimeoutConfig(connect=5.0),
    )
    request = _send({"config": cfg})
    assert _agentcc_names(request) == []  # none of these sections has a header
    assert cfg.to_headers() == {}
    messages = _warnings(caplog)
    assert len(messages) == 1  # one message for the fields, given once
    for name in ("load_balance", "routing", "cache.strategy", "timeout.connect"):
        assert name in messages[0]


def test_gateway_config_guardrails_fails_closed() -> None:
    cfg = GatewayConfig(guardrails=GuardrailConfig(input_guardrails=["pii-filter"]))
    with pytest.raises(ValueError, match="guardrails"):
        cfg.to_headers()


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


@pytest.mark.parametrize("value", ["pg-1", "warn", "pii-filter,toxicity", "STRICT"])
def test_create_headers_guardrail_value_that_is_not_a_mode(value: str) -> None:
    """Any other value is rejected before provider dispatch instead of silently falling back."""
    with pytest.raises(ValueError, match="guardrail_policy"):
        create_headers(guardrail_policy=value)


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
        "x-agentcc-request-id": "r",
        "x-agentcc-session-name": "n",
        "x-agentcc-session-path": "/p",
        "x-agentcc-property-org": "o",
        "x-agentcc-cache-ttl": "120s",
        "x-agentcc-config": '{"retry":{"max_retries":2}}',
        "Cache-Control": "no-store",
    }
    (message,) = _warnings(caplog)
    assert "user_id" in message


def test_pydantic_gateway_config_headers(caplog: pytest.LogCaptureFixture) -> None:
    from fi.gateway.config import CacheConfig as PydanticCacheConfig
    from fi.gateway.config import FallbackStrategy, Target
    from fi.gateway.config import GatewayConfig as PydanticGatewayConfig
    from fi.gateway.config import RetryConfig as PydanticRetryConfig

    caplog.set_level(logging.WARNING, logger="agentcc")
    cfg = PydanticGatewayConfig(
        cache=PydanticCacheConfig(ttl="300", namespace="ns", enabled=False),
        retry=PydanticRetryConfig(max_retries=3, retry_on_status=[503], backoff_factor=1),
        fallback=FallbackStrategy(targets=[Target(provider="openai", model="m2", virtual_key="vk-1234")]),
    )
    headers = cfg.to_headers()
    assert json.loads(headers["x-agentcc-config"]) == {
        "fallback": {"targets": [{"model": "m2", "provider": "openai"}]},
        "retry": {
            "on_status_codes": [503],
            "max_retries": 3,
            "backoff": "exponential",
            "multiplier": 2,
            "initial_delay": 1,
            "max_delay": 30,
        },
    }
    assert {name: value for name, value in headers.items() if name != "x-agentcc-config"} == {
        "x-agentcc-cache-ttl": "300s",
        "x-agentcc-cache-namespace": "ns",
        "Cache-Control": "no-store",
    }
    assert _warnings(caplog) == []
    defaults = PydanticGatewayConfig(retry=PydanticRetryConfig(), fallback=cfg.fallback)
    assert PydanticGatewayConfig.model_validate_json(defaults.to_json()).to_headers() == defaults.to_headers()
    assert '"retry":{"max_retries":2}' in defaults.to_headers()["x-agentcc-config"]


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
