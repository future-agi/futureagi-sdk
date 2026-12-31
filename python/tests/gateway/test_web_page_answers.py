"""A web page answered with status 200, such as a proxy's sign-in page, is not a result."""

from __future__ import annotations

import asyncio
import codecs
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


TEXT = PAGE.decode()
PAGES = {
    "utf-8": PAGE,
    "utf-8-mark": codecs.BOM_UTF8 + PAGE,
    "utf-16-le": TEXT.encode("utf-16-le"),
    "utf-16-le-mark": codecs.BOM_UTF16_LE + TEXT.encode("utf-16-le"),
    "utf-16-be": TEXT.encode("utf-16-be"),
    "utf-16-be-mark": codecs.BOM_UTF16_BE + TEXT.encode("utf-16-be"),
}
FORMS = pytest.mark.parametrize("page", PAGES.values(), ids=PAGES)


@pytest.mark.parametrize("is_async", [False, True])
@FORMS
@pytest.mark.parametrize("call", [_speak, _delete])
def test_speech_and_delete_raise(call: Callable[[Any], Any], page: bytes, is_async: bool) -> None:
    with pytest.raises(APIStatusError, match="web page .*base_url") as raised:
        _run(is_async, call, page)
    assert (raised.value.status_code, raised.value.response.content) == (200, page)


@pytest.mark.parametrize("is_async", [False, True])
@FORMS
def test_a_stored_web_page_is_returned(page: bytes, is_async: bool) -> None:
    assert _run(is_async, lambda client: client.files.content("file-1"), page) == page


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("content_type", ["audio/mpeg", HTML])
@pytest.mark.parametrize(
    "sound",
    [b"ID3-sound", b"\xff\xfb\x90<", b"\xff\xf3<\x00", b"\x00\x00\x00\x00<\x00", b"RIFF\x00<", b""],
    ids=["id3", "mp3", "mp3-low-rate", "silence", "wav", "empty"],
)
def test_sound_is_returned(sound: bytes, content_type: str, is_async: bool) -> None:
    assert _run(is_async, _speak, sound, content_type) == sound


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("content_type", ["application/json", HTML])
@pytest.mark.parametrize("body", [b'{"id": "resp-1", "deleted": true}', b"", b"\r\n"], ids=["json", "empty", "blank"])
def test_a_delete_that_is_confirmed_succeeds(body: bytes, content_type: str, is_async: bool) -> None:
    assert _run(is_async, _delete, body, content_type) is None


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("body", [b"Access denied", b"Zugriff verweigert \xfc"], ids=["ascii", "latin-1"])
def test_a_delete_answered_with_other_text_labelled_as_a_page_raises(body: bytes, is_async: bool) -> None:
    with pytest.raises(APIStatusError, match="not JSON .*base_url") as raised:
        _run(is_async, _delete, body)
    assert (raised.value.status_code, raised.value.response.content) == (200, body)
