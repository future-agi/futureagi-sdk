"""`stream(mock_response=...)`, and the name of a pre-call rule in the error."""

from __future__ import annotations

import asyncio
import functools

import pytest

from fi.gateway import AgentCCError, AsyncGateway, Gateway

MSG = [{"role": "user", "content": "q"}]
OPTIONS = {"api_key": "test", "base_url": "http://127.0.0.1:9"}  # nothing listens there


def test_stream_answers_with_the_mock_response_and_sends_nothing():
    with Gateway(**OPTIONS) as client:
        with client.chat.completions.stream(model="m", messages=MSG, mock_response="one two") as stream:
            assert list(stream.text_stream) == ["one", " two"]
            assert stream.get_final_text() == "one two"
        with client.chat.completions.stream(model="m", messages=MSG, mock_response="one") as stream:
            assert [(event.type, event.text) for event in stream] == [("content", "one"), ("usage", None), ("done", None)]


def test_async_stream_answers_with_the_mock_response_and_sends_nothing():
    async def scenario():
        async with AsyncGateway(**OPTIONS) as client:
            async with await client.chat.completions.stream(model="m", messages=MSG, mock_response="one two") as stream:
                assert [text async for text in stream.text_stream()] == ["one", " two"]
                assert await stream.get_final_text() == "one two"
            async with await client.chat.completions.stream(model="m", messages=MSG, mock_response="one") as stream:
                assert [event.type async for event in stream] == ["content", "usage", "done"]

    asyncio.run(scenario())


def _refuse(limit, model, messages, kwargs):
    return False


class _Rule:
    def __call__(self, model, messages, kwargs):
        return False


@pytest.mark.parametrize(
    ("rule", "name"),
    [
        (functools.partial(_refuse, 1), "_refuse"),
        (_Rule(), "_Rule"),
        (functools.partial(_Rule()), "_Rule"),
        (lambda model, messages, kwargs: False, "<lambda>"),
    ],
)
def test_the_error_of_a_pre_call_rule_names_it(rule, name):
    with Gateway(**OPTIONS, pre_call_rules=[rule]) as client:
        with pytest.raises(AgentCCError) as caught:
            client.chat.completions.create(model="m", messages=MSG)
    assert str(caught.value) == f"Request blocked by pre-call rule: {name}"
