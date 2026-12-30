"""Keys, header values and settings the gateway client cannot use: the error says so, and never shows a key."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import pickle
import traceback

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


def _caught_by(error):
    """Which of the handlers written for earlier releases catch the error."""
    return [cls for cls in (httpx.LocalProtocolError, UnicodeEncodeError, RuntimeError) if isinstance(error, cls)]


@both
@pytest.mark.parametrize("key", [*BAD_KEYS, f"{SECRET}\n\u00e9"])
@pytest.mark.parametrize("from_environment", [False, True])
def test_a_key_that_cannot_be_sent_is_refused_without_showing_it(client_cls, key, from_environment, monkeypatch):
    if from_environment:
        key = key.replace("\x00", "\n")  # an environment variable cannot hold it
        monkeypatch.setenv("FI_GATEWAY_API_KEY", key)
    client = client_cls(api_key=None if from_environment else key, base_url=BASE)
    for stream in (False, True):
        with pytest.raises(AgentCCError, match="api_key cannot be sent: character") as caught:
            _chat(client, stream=stream)
        error = caught.value
        copied = pickle.loads(pickle.dumps(error))
        assert _caught_by(error) == _caught_by(copied) == [httpx.LocalProtocolError if key.isascii() else UnicodeEncodeError]
        shown = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        for text in (shown, repr(error), repr(error.args), repr(vars(error)), repr(copied), repr(pickle.dumps(error))):
            assert "0123456789" not in text


CALLS = {
    "chat": (lambda c: c.chat.completions.create(model="m", messages=MSG), "POST", "/v1/chat/completions"),
    "stream": (lambda c: c.chat.completions.create(model="m", messages=MSG, stream=True), "POST", "/v1/chat/completions"),
    "models": (lambda c: c.models.list(), "GET", "/v1/models"),
    "file upload": (lambda c: c.files.create(file=("a.txt", b"x"), purpose="batch"), "POST", "/v1/files"),
    "file content": (lambda c: c.files.content("f1"), "GET", "/v1/files/f1/content"),
}


@both
@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize(
    "settings",
    [
        {"api_key": f"{SECRET}\nx"},
        {"api_key": " \n"},
        {"session_id": "PRIVATE\ntwo"},
        {"default_headers": {"X-A": "PRIVATE\ntwo"}},
    ],
)
def test_the_error_has_the_method_and_the_address_of_the_request_and_no_headers(client_cls, call, settings):
    run, method, path = CALLS[call]
    client = client_cls(**{"api_key": SECRET, "base_url": "https://me:PRIVATE@gateway.test", "default_query": {"q": "1"}, **settings})
    with pytest.raises(httpx.RequestError) as caught:
        result = run(client)
        if asyncio.iscoroutine(result):
            asyncio.run(_finish(result))
    error = caught.value
    for one in (error, copy.copy(error), copy.deepcopy(error), pickle.loads(pickle.dumps(error))):
        assert (type(one), str(one)) == (type(error), str(error))
        assert (one.request.method, str(one.request.url)) == (method, f"{BASE}{path}?q=1")
        assert set(one.request.headers) <= {"host", "content-length"}  # httpx sets them itself
        for text in (repr(one), repr(vars(one)), repr(one.request.headers.raw), repr(pickle.dumps(one))):
            assert "0123456789" not in text and "PRIVATE" not in text


@both
def test_the_error_for_a_character_that_is_not_ascii_has_the_place_of_it(client_cls):
    with pytest.raises(UnicodeEncodeError) as caught:
        _chat(client_cls(api_key=SECRET, base_url=BASE), session_id="Gr\u00f6\u00dfe")
    for error in (caught.value, pickle.loads(pickle.dumps(caught.value))):
        assert (error.encoding, error.object, error.start, error.end) == ("ascii", "???", 2, 3)
        assert str(error) == "The header x-agentcc-session-id cannot be sent: character 3 is a character that is not ASCII."


@both
@respx.mock
def test_a_key_that_is_replaced_by_a_header_of_the_caller_is_not_checked(client_cls):
    route = respx.post(f"{BASE}/v1/chat/completions").respond(200, json=CHAT)
    _chat(client_cls(api_key=BAD_KEYS[0], base_url=BASE, default_headers={"Authorization": f"Bearer {SECRET}"}))
    assert route.calls.last.request.headers["authorization"] == f"Bearer {SECRET}"


@both
@pytest.mark.parametrize("key", [f"{SECRET}\n", f"  {SECRET}\r\n", f"{SECRET}\u00a0"])
@respx.mock
def test_white_space_around_a_key_is_removed(client_cls, key):
    route = respx.post(f"{BASE}/v1/chat/completions").respond(200, json=CHAT)
    _chat(client_cls(api_key=key, base_url=BASE))
    assert route.calls.last.request.headers["authorization"] == f"Bearer {SECRET}"


@both
def test_a_key_of_white_space_is_refused_by_the_first_request(client_cls):
    for client in (client_cls(api_key=" \n", base_url=BASE), client_cls(api_key=" \n", base_url=BASE).with_options()):
        with pytest.raises(httpx.LocalProtocolError, match="api_key cannot be sent: it is only white space") as caught:
            _chat(client)
        assert isinstance(caught.value, AgentCCError)


@respx.mock
def test_health_check_and_check_valid_key_treat_a_key_the_same_way():
    health = respx.get(f"{BASE}/healthz").respond(200)
    models = respx.get(f"{BASE}/v1/models").respond(200, json={"data": []})
    assert health_check(api_key=f"{SECRET}\n", base_url=BASE)["status"] == "ok"
    assert check_valid_key(f"{SECRET}\n", BASE) is True
    for route in (health, models):
        assert route.calls.last.request.headers["authorization"] == f"Bearer {SECRET}"
    for key in [*BAD_KEYS, " \n"]:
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
@respx.mock
def test_a_negative_number_of_retries_is_refused_by_the_requests_that_use_it(client_cls):
    route = respx.post(f"{BASE}/v1/chat/completions").respond(200, json=CHAT)
    client = client_cls(api_key=SECRET, base_url=BASE, max_retries=-1)
    policy = RetryPolicy(**{field.name: -2 for field in dataclasses.fields(RetryPolicy)})
    for refused, text in (
        (client, "max_retries must be 0 or more, got -1"),
        (client.with_options(max_retries=-5), "max_retries must be 0 or more, got -5"),
        (client_cls(api_key=SECRET, base_url=BASE, retry_policy=policy), "retry_policy must be 0 or more, got -2"),
    ):
        with pytest.raises(AgentCCError, match=text) as caught:
            _chat(refused)
        assert _caught_by(caught.value) == _caught_by(pickle.loads(pickle.dumps(caught.value))) == [RuntimeError]
    assert route.call_count == 0
    _chat(client, stream=True)  # is sent once, whatever max_retries is
    _chat(client.with_options(max_retries=0))
    assert route.call_count == 2


@respx.mock
def test_a_retry_policy_still_replaces_max_retries():
    route = respx.post(f"{BASE}/v1/chat/completions").mock(return_value=httpx.Response(200, json=CHAT))
    _chat(Gateway(api_key=SECRET, base_url=BASE, max_retries=-1, retry_policy=RetryPolicy()))
    assert route.call_count == 1
