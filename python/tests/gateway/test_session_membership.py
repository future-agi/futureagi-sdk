"""Which session a request made inside `client.session()` is sent with and counted in."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from fi.gateway import AsyncGateway, Gateway

BASE = "https://gateway.test"
HEADER = "x-agentcc-session-id"
CHAT = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
}
FILE = {"id": "f1", "object": "file", "bytes": 1, "created_at": 1, "filename": "a", "purpose": "batch"}


@pytest.fixture(params=["sync", "async"])
def run(request):
    """`run(scenario)` calls `scenario(client, call)`; `call` finishes a request of either client."""

    def go(scenario):
        with respx.mock:
            respx.post(url__startswith=BASE).mock(side_effect=_answer)
            respx.get(url__startswith=BASE).mock(side_effect=_answer)
            if request.param == "sync":
                with Gateway(api_key="test", base_url=BASE) as client:
                    scenario(client, lambda value: value)
            else:
                loop = asyncio.new_event_loop()
                client = AsyncGateway(api_key="test", base_url=BASE)
                scenario(client, loop.run_until_complete)
                loop.run_until_complete(client.aclose())
                loop.close()
            return [call.request.headers.get(HEADER) for call in respx.calls]

    return go


def _answer(request):
    headers = {"x-agentcc-cost": "0.5"}
    if request.url.path.endswith(("/speech", "/content")):
        return httpx.Response(200, content=b"bytes", headers={**headers, "content-type": "audio/mpeg"})
    return httpx.Response(200, json=FILE if request.url.path.endswith("/files") else CHAT, headers=headers)


def _chat(client, **params):
    return client.chat.completions.create(model="m", messages=[{"role": "user", "content": "q"}], **params)


def test_a_session_id_on_the_call_wins_over_the_block(run):
    def scenario(client, call):
        with client.session("block") as session:
            call(_chat(client, session_id="mine"))
            call(client.files.create(file=b"x", purpose="batch", session_id="mine"))
            call(client.audio.speech.create(model="m", input="x", voice="v", session_id="mine"))
            call(_chat(client, session_id=None))
            call(_chat(client, extra_headers={HEADER: "header"}))
            call(_chat(client))
        assert session.request_count == 6

    assert run(scenario) == ["mine", "mine", "mine", "block", "header", "block"]


def test_a_copy_made_by_with_options_is_in_the_session_of_its_client(run):
    def scenario(client, call):
        early = client.with_options(timeout=5)
        with client.session("block") as session:
            call(_chat(client.with_options(timeout=5).with_options(max_retries=0)))
            call(_chat(early))
            assert (session.request_count, session.total_tokens, session.total_cost) == (2, 6, 1.0)
        call(_chat(early))

    assert run(scenario) == ["block", "block", None]


def test_a_copy_keeps_a_session_of_its_own(run):
    def scenario(client, call):
        copy = client.with_options(timeout=5)
        with client.session("block") as outer, copy.session("copy") as inner:
            call(_chat(copy))
            call(_chat(client))
            assert (outer.request_count, inner.request_count) == (1, 1)
        with client.session("block") as outer:
            call(_chat(client.with_options(session_id="mine")))
            call(_chat(client.with_options(session_id="mine").with_options(timeout=5)))
            call(_chat(client.with_options(extra_headers={HEADER: "header"})))
            assert outer.request_count == 0

    assert run(scenario) == ["copy", "block", "mine", "mine", "header"]


def test_answers_in_bytes_are_counted(run):
    def scenario(client, call):
        with client.session("block") as session:
            assert call(client.audio.speech.create(model="m", input="x", voice="v")) == b"bytes"
            assert call(client.files.content("f1")) == b"bytes"
        assert (session.request_count, session.total_cost, client.current_cost) == (2, 1.0, 1.0)

    # Reading a stored file has no session header, like the other calls that do not run a model.
    assert run(scenario) == ["block", None]


def test_the_same_session_entered_twice_ends_with_the_outer_block(run):
    def scenario(client, call):
        block = client.session("block")
        with block:
            with block:
                call(_chat(client))
            call(_chat(client))
        call(_chat(client))

    assert run(scenario) == ["block", "block", None]
