"""A web page answered with status 200, such as a proxy's sign-in page, is not a result."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from fi.gateway import AgentCC, APIStatusError, AsyncAgentCC

HTML = "text/html; charset=utf-8"
PAGE = b"\n<!doctype html><html>Sign in</html>"


def _run(is_async: bool, call: Callable[[Any], Any], content: bytes = PAGE, content_type: str = HTML) -> Any:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=content, headers={"content-type": content_type})
    )
    key = {"api_key": "sk-agentcc-test", "base_url": "https://gateway.test"}
    if not is_async:
        return call(AgentCC(**key, http_client=httpx.Client(transport=transport)))

    async def scenario() -> Any:
        result = call(AsyncAgentCC(**key, http_client=httpx.AsyncClient(transport=transport)))
        assert inspect.isawaitable(result)
        return await result

    return asyncio.run(scenario())


def _speak(client: Any) -> Any:
    return client.audio.speech.create(model="tts-1", input="hi", voice="alloy")


def _delete(client: Any) -> Any:
    return client.responses.delete("resp-1")


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("call", [_speak, _delete])
def test_speech_and_delete_raise(call: Callable[[Any], Any], is_async: bool) -> None:
    with pytest.raises(APIStatusError, match="web page .*base_url") as raised:
        _run(is_async, call)
    assert (raised.value.status_code, raised.value.response.content) == (200, PAGE)


@pytest.mark.parametrize("is_async", [False, True])
def test_a_stored_web_page_is_returned(is_async: bool) -> None:
    assert _run(is_async, lambda client: client.files.content("file-1")) == PAGE


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("content_type", ["audio/mpeg", HTML])
def test_sound_is_returned(content_type: str, is_async: bool) -> None:
    assert _run(is_async, _speak, b"ID3-sound", content_type) == b"ID3-sound"


@pytest.mark.parametrize("is_async", [False, True])
def test_a_delete_that_is_confirmed_succeeds(is_async: bool) -> None:
    assert _run(is_async, _delete, b'{"id": "resp-1", "deleted": true}', "application/json") is None
