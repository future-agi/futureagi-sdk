"""How a run ends reaches the caller: refused, waiting, finished before the first look, or cut off."""

from __future__ import annotations

import asyncio
import json
from typing import Any, List

import httpx
import pytest

from fi.fleet import AsyncFleetClient, FleetClient, FleetError, FleetEvent, FleetRun
from tests._fleet_calls import on_both


def test_a_refused_run_is_over() -> None:
    def answer(request: httpx.Request) -> Any:
        status = "running" if request.method == "POST" else "refused"
        return 200, {"id": "run_1", "status": status}

    run, sent = on_both("invoke", answer, "greet", "hi", mode="studio", timeout=5)
    assert (run.status, run.is_terminal, len(sent)) == ("refused", True, 2)


def test_agent_server_starts_in_the_background_so_a_waiting_run_comes_back() -> None:
    def answer(request: httpx.Request) -> Any:
        if request.method == "POST":
            assert request.headers["prefer"] == "respond-async"
        return 202, {"id": "run_1", "status": "running" if request.method == "POST" else "waiting"}

    run, _ = on_both("invoke", answer, "orders", "cancel", mode="studio", timeout=5)
    assert (run.id, run.is_waiting) == ("run_1", True)


def test_a_console_run_that_is_over_at_once_has_its_answer() -> None:
    conversation = {"id": "conv_1", "status": "done"}
    messages = [{"role": "user", "text": "hi"}, {"role": "agent", "text": "Hello."}]

    def answer(request: httpx.Request) -> Any:
        if request.method == "POST":
            return 201, {"run": conversation, "firstMessage": messages[0]}
        return 200, {"run": conversation, "messages": messages}

    run, _ = on_both("invoke", answer, "triage", "hi")
    assert (run.output, len(run.messages)) == ("Hello.", 2)


def test_a_failed_start_inside_a_200_is_an_error() -> None:
    refusal = {"status": 409, "error": {"code": "stopped", "message": "The deployment is stopped."}}
    error, _ = on_both("invoke", lambda request: (200, refusal), "greet", "hi", mode="studio")
    assert (error.status_code, error.code, error.message) == (409, "stopped", "The deployment is stopped.")


def test_an_agent_server_run_takes_no_title() -> None:
    error, sent = on_both("invoke", lambda request: (200, {}), "greet", "hi", title="T", mode="studio")
    assert (error.code, sent) == ("unsupported_argument", [])


def test_empty_and_unexpected_fields_are_read() -> None:
    run = FleetRun.model_validate({"id": "r", "messages": None, "steps": None, "metadata": None, "tokens": {"in": 1}})
    assert (run.messages, run.steps, run.metadata, run.tokens) == ([], [], {}, {"in": 1})
    event = FleetEvent.model_validate({"type": "x", "step": "draft", "tokens": None})
    assert (event.step, event.tokens) == ("draft", None)


def read_stream(chunks: List[Any], mode: str, runs: Any = None, **options: Any) -> List[FleetEvent]:
    """The events of ``stream_run`` when the server sends ``chunks`` and then closes, or the connection fails with an
    error among them; the same on both clients."""

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.rpartition("/")[2] in ("events", "stream"):
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Chunks(chunks))
        return httpx.Response(200, json=runs)

    def client(client_class: Any) -> Any:
        return client_class("http://127.0.0.1:4100", mode=mode, transport=httpx.MockTransport(answer))

    async def collect() -> List[FleetEvent]:
        return [event async for event in client(AsyncFleetClient).stream_run("run_1", **options)]

    outcomes: List[Any] = []
    for read in (lambda: list(client(FleetClient).stream_run("run_1", **options)), lambda: asyncio.run(collect())):
        try:
            outcomes.append(read())
        except FleetError as error:
            outcomes.append(error)
    assert str(outcomes[0]) == str(outcomes[1])
    if isinstance(outcomes[0], FleetError):
        raise outcomes[0]
    return outcomes[0]


class Chunks(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, chunks: List[Any]) -> None:
        self.chunks = chunks

    def __iter__(self) -> Any:
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    async def __aiter__(self) -> Any:
        for chunk in self:
            yield chunk


def frame(number: int, end: str = "\n", **event: Any) -> str:
    text = json.dumps(event, ensure_ascii=False)
    return f"id: {number}{end}event: {event['type']}{end}data: {text}{end}{end}"


@pytest.mark.parametrize("end", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("size", [1, 7, 4096])
def test_line_breaks_inside_an_event_are_text(end: str, size: int) -> None:
    text = "a\u2028b\u2029c\u0085d\x1c\u00e9"
    sent = (frame(1, end, type="delta", delta=text) + frame(2, end, type="done")).encode()
    events = read_stream([sent[at : at + size] for at in range(0, len(sent), size)], "workspace")
    assert [(e.id, e.type, e.delta) for e in events] == [("1", "delta", text), ("2", "done", None)]


def test_an_agent_server_stream_ends_with_its_own_event() -> None:
    last = 'event: studio.end\ndata: {"kind":"studio.end","status":"waiting"}\n\n'
    events = read_stream([frame(1, type="workflow.started").encode(), last.encode()], "studio")
    assert [e.type for e in events] == ["workflow.started", "studio.end"]


@pytest.mark.parametrize("mode", ["workspace", "studio"])
@pytest.mark.parametrize(
    "cut",
    [
        [],
        [httpx.RemoteProtocolError("peer closed connection without sending complete message body")],
        [httpx.ReadError("connection reset")],
        [httpx.ReadTimeout("timed out")],
    ],
    ids=["closed", "chunks that end early", "reset", "silent"],
)
def test_a_cut_stream_is_an_error_that_says_how_to_go_on(mode: str, cut: List[Any]) -> None:
    first = frame(1, type="status", status="active").encode()
    with pytest.raises(FleetError) as caught:
        read_stream([first, b'id: 2\ndata: {"type":"del', *cut], mode, runs={"id": "run_1", "status": "done"})
    assert caught.value.code == "stream_interrupted"
    assert "stream_run('run_1', last_event_id='1')" in caught.value.message
    assert caught.value.details == {"runId": "run_1", "lastEventId": "1"}


def test_a_stream_that_cannot_be_opened_names_its_run() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            raise httpx.ConnectError("connection refused")
        return httpx.Response(202, json={"id": "run_1", "status": "running"})

    client = FleetClient("http://127.0.0.1:4100", mode="studio", transport=httpx.MockTransport(answer))
    with pytest.raises(FleetError) as caught:
        list(client.stream("greet", "hi"))
    assert (caught.value.code, caught.value.message) == ("stream_error", "connection refused")
    assert caught.value.details == {"runId": "run_1", "lastEventId": None}


def test_a_stream_resumed_at_the_end_of_a_run_is_empty() -> None:
    assert read_stream([], "workspace", runs={"id": "run_1", "status": "done"}, last_event_id=9) == []
    with pytest.raises(FleetError) as caught:
        read_stream([], "workspace", runs={"id": "run_1", "status": "active"}, last_event_id=9)
    assert caught.value.code == "stream_interrupted"
