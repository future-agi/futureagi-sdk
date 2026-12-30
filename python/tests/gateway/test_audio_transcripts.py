"""Transcripts in every response format, and the form fields of a transcription as the gateway reads them."""

from __future__ import annotations

import email
import email.policy
from typing import Any

import httpx
import pytest

from fi.gateway import AgentCC, AsyncAgentCC

BASE = "https://gateway.test"
AUDIO = ("a.wav", b"RIFF")
SRT = "1\n00:00:00,000 --> 00:00:01,000\nHello wörld\n\n"


class _Gateway:
    """Answers every request with ``httpx.Response(200, **answer)`` and keeps the form of the last one."""

    def __init__(self, **answer: Any) -> None:
        self.answer = answer
        self.form: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        head = b"content-type: " + request.headers["content-type"].encode() + b"\r\n\r\n"
        parts = email.message_from_bytes(head + request.content, policy=email.policy.HTTP).iter_parts()
        fields = [(p.get_param("name", header="content-disposition"), p.get_payload(decode=True)) for p in parts]
        self.form = [(str(name), value.decode("latin1")) for name, value in fields]
        return httpx.Response(200, **self.answer)

    def values(self, name: str) -> list[str]:
        return [value for field, value in self.form if field == name]


def _sync(gateway: _Gateway) -> AgentCC:
    http = httpx.Client(transport=httpx.MockTransport(gateway))
    return AgentCC(api_key="sk-agentcc-test", base_url=BASE, http_client=http, max_retries=0)


def _async(gateway: _Gateway) -> AsyncAgentCC:
    http = httpx.AsyncClient(transport=httpx.MockTransport(gateway))
    return AsyncAgentCC(api_key="sk-agentcc-test", base_url=BASE, http_client=http, max_retries=0)


@pytest.mark.parametrize("resource", ["transcriptions", "translations"])
@pytest.mark.parametrize(
    "response_format, content_type, text",
    [
        ("text", "text/plain; charset=utf-8", "Hello wörld\n"),
        ("srt", "text/plain; charset=utf-8", SRT),
        ("srt", "application/x-subrip", SRT),
        ("srt", "application/octet-stream", SRT),
        ("text", "text/plain", "2026"),
        ("vtt", "text/vtt; charset=utf-8", "WEBVTT\n\n00:00.000 --> 00:01.000\nHello wörld\n"),
    ],
)
async def test_text_formats_return_the_transcript(
    resource: str, response_format: str, content_type: str, text: str
) -> None:
    headers = {"content-type": content_type, "x-agentcc-provider": "openai", "x-agentcc-cost": "0.006"}
    call: Any = {"file": AUDIO, "model": "whisper-1", "response_format": response_format}
    gateway = _Gateway(content=text.encode(), headers=headers)
    client = _sync(gateway)
    for result in (
        getattr(client.audio, resource).create(**call),
        await getattr(_async(gateway).audio, resource).create(**call),
    ):
        assert result.text == text
        assert result.agentcc.provider == "openai"
    assert gateway.values("response_format") == [response_format]
    assert client.current_cost == 0.006


def test_json_that_is_labelled_as_text_is_still_read_as_json() -> None:
    gateway = _Gateway(content=b'{"text": "Hello", "duration": 1.0}', headers={"content-type": "text/plain"})
    result = _sync(gateway).audio.transcriptions.create(file=AUDIO, model="whisper-1")
    assert (result.text, result.duration) == ("Hello", 1.0)


@pytest.mark.parametrize("content_type", ["text/html", "text/event-stream"])
def test_a_web_page_or_an_event_stream_is_not_a_transcript(content_type: str) -> None:
    gateway = _Gateway(content=b"<html>Sign in</html>", headers={"content-type": content_type})
    with pytest.raises(Exception):  # noqa: B017 - the type of this error is not part of this change
        _sync(gateway).audio.transcriptions.create(file=AUDIO, model="whisper-1", response_format="text")


@pytest.mark.parametrize(
    "given, sent",
    [
        (["word", "segment"], ["word", "segment"]),
        (("word",), ["word"]),
        ("word", ["word"]),
        (None, []),
    ],
)
async def test_timestamp_granularities_are_one_field_per_value(given: Any, sent: list[str]) -> None:
    answer = {"text": "Hello", "words": [{"word": "Hello", "start": 0.0, "end": 0.5}]}
    call: Any = {"file": AUDIO, "model": "whisper-1", "response_format": "verbose_json"}
    gateway = _Gateway(json=answer)
    result = _sync(gateway).audio.transcriptions.create(**call, timestamp_granularities=given)
    assert result.words == answer["words"]
    assert gateway.values("timestamp_granularities[]") == sent
    assert gateway.values("timestamp_granularities") == []
    await _async(gateway).audio.transcriptions.create(**call, timestamp_granularities=given)
    assert gateway.values("timestamp_granularities[]") == sent


def test_other_lists_stay_one_json_field() -> None:
    gateway = _Gateway(json={"text": "Hello"})
    _sync(gateway).audio.transcriptions.create(file=AUDIO, model="whisper-1", hints=["a", "b"])
    assert gateway.values("hints") == ['["a", "b"]']
