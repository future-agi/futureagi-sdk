"""What a caller gets when a guardrail blocks a request or only warns, with the gateway's own answers."""

from __future__ import annotations

import json

import httpx
import pytest

from fi.gateway import (
    AgentCC,
    AsyncAgentCC,
    GuardrailBlockedError,
    PermissionDeniedError,
    ServiceUnavailableError,
    StreamError,
)

BASE = "https://gateway.test"
CALL = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
REPLY = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
}


def _refusal(status: int, kind: str, code: str, message: object) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message, "type": kind, "param": None, "code": code}})


def _client(answer: httpx.Response) -> AgentCC:
    http = httpx.Client(transport=httpx.MockTransport(lambda request: answer))
    return AgentCC(api_key="sk-agentcc-test", base_url=BASE, http_client=http, max_retries=0)


BLOCKED = "Request blocked by guardrail: keyword-blocklist — Blocked keywords found: forbidden"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("caught", [GuardrailBlockedError, PermissionDeniedError])
def test_block_is_a_guardrail_error_and_still_a_permission_error(caught: type, stream: bool) -> None:
    client = _client(_refusal(403, "guardrail_error", "content_blocked", BLOCKED))
    with pytest.raises(caught) as raised:
        client.chat.completions.create(**CALL, stream=stream)
    error = raised.value
    assert isinstance(error, GuardrailBlockedError)
    assert (error.status_code, error.type, error.code) == (403, "guardrail_error", "content_blocked")
    assert str(error) == f"Error code: 403 - {BLOCKED}"
    assert error.guardrail_name == "keyword-blocklist"
    assert error.guardrail_action == "block"
    assert error.guardrail_message == "Blocked keywords found: forbidden"


async def test_async_block() -> None:
    answer = _refusal(403, "guardrail_error", "content_blocked", BLOCKED)
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: answer))
    client = AsyncAgentCC(api_key="sk-agentcc-test", base_url=BASE, http_client=http, max_retries=0)
    with pytest.raises(GuardrailBlockedError, match="keyword-blocklist"):
        await client.chat.completions.create(**CALL)


def test_block_of_a_streamed_answer_is_a_stream_error() -> None:
    event = json.dumps({"error": {"message": BLOCKED, "type": "guardrail_error", "code": "content_blocked"}})
    answer = httpx.Response(200, text=f"data: {event}\n\n", headers={"content-type": "text/event-stream"})
    stream = _client(answer).chat.completions.create(**CALL, stream=True)
    with pytest.raises(StreamError, match="Blocked keywords found: forbidden"):
        list(stream)


def test_block_without_a_reason_keeps_the_name() -> None:
    text = "Request blocked by guardrail: topic — "
    with pytest.raises(GuardrailBlockedError) as raised:
        _client(_refusal(403, "guardrail_error", "content_blocked", text)).chat.completions.create(**CALL)
    assert (raised.value.guardrail_name, raised.value.guardrail_message) == ("topic", text)


def test_block_whose_text_names_no_check() -> None:
    text = "Request blocked by guardrail: the answer could not be read"
    with pytest.raises(GuardrailBlockedError) as raised:
        _client(_refusal(403, "guardrail_error", "answer_unavailable", text)).chat.completions.create(**CALL)
    assert raised.value.guardrail_name is None
    assert raised.value.guardrail_message == text


@pytest.mark.parametrize("message", [["a", "b"], {"name": ["required"]}, 5])
async def test_block_whose_message_is_no_text(message: object) -> None:
    answers = [_refusal(403, "guardrail_error", "content_blocked", message) for _ in range(2)]
    with pytest.raises(GuardrailBlockedError) as raised:
        _client(answers[0]).chat.completions.create(**CALL)
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: answers[1]))
    client = AsyncAgentCC(api_key="sk-agentcc-test", base_url=BASE, http_client=http, max_retries=0)
    with pytest.raises(GuardrailBlockedError) as raised_async:
        await client.chat.completions.create(**CALL)
    for error in (raised.value, raised_async.value):
        assert str(error) == f"Error code: 403 - {message}"
        assert (error.guardrail_name, error.guardrail_message) == (None, str(message))


@pytest.mark.parametrize(
    "answer, expected",
    [
        (_refusal(403, "permission_error", "permission_denied", "no access to this model"), PermissionDeniedError),
        (_refusal(503, "guardrail", "guardrail_unavailable", "the check did not run"), ServiceUnavailableError),
    ],
)
def test_other_refusals_are_not_blocks(answer: httpx.Response, expected: type) -> None:
    with pytest.raises(expected) as raised:
        _client(answer).chat.completions.create(**CALL)
    assert not isinstance(raised.value, GuardrailBlockedError)


def test_warning_returns_the_reply_and_names_the_checks() -> None:
    headers = {
        "x-agentcc-guardrail-triggered": "true",
        "x-agentcc-guardrail-action": "warn",
        "x-agentcc-guardrails-triggered": "pii-detection,topic",
    }
    reply = _client(httpx.Response(200, json=REPLY, headers=headers)).chat.completions.create(**CALL)
    assert reply.choices[0].message.content == "ok"
    assert reply.agentcc.guardrail_triggered is True
    assert reply.agentcc.guardrail_action == "warn"
    assert reply.agentcc.guardrails_triggered == ["pii-detection", "topic"]


def test_reply_without_a_guardrail() -> None:
    reply = _client(httpx.Response(200, json=REPLY)).chat.completions.create(**CALL)
    assert reply.agentcc.guardrail_action is None
    assert reply.agentcc.guardrails_triggered == []
