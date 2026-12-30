"""A web page answered with status 200, such as a proxy's sign-in page, is not a result."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from fi.gateway import AgentCC, APIStatusError, AsyncAgentCC

PAGE = b"<html>Sign in</html>"


def _run(is_async: bool, call: Callable[[Any], Any]) -> Any:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=PAGE, headers={"content-type": "text/html; charset=utf-8"})
    )
    key = {"api_key": "sk-agentcc-test", "base_url": "https://gateway.test"}
    if not is_async:
        return call(AgentCC(**key, http_client=httpx.Client(transport=transport)))

    async def scenario() -> Any:
        result = call(AsyncAgentCC(**key, http_client=httpx.AsyncClient(transport=transport)))
        assert inspect.isawaitable(result)
        return await result

    return asyncio.run(scenario())


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    "call",
    [
        lambda client: client.audio.speech.create(model="tts-1", input="hi", voice="alloy"),
        lambda client: client.responses.delete("resp-1"),
    ],
)
def test_speech_and_delete_raise(call: Callable[[Any], Any], is_async: bool) -> None:
    with pytest.raises(APIStatusError, match="base_url"):
        _run(is_async, call)


@pytest.mark.parametrize("is_async", [False, True])
def test_a_stored_web_page_is_returned(is_async: bool) -> None:
    assert _run(is_async, lambda client: client.files.content("file-1")) == PAGE
