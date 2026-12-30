"""The log of a run: its events on a console, its steps on an agent server."""

from __future__ import annotations

import json
from typing import Any, Dict, List

import httpx
import pytest

from fi.fleet import FleetValidationError
from tests._fleet_calls import on_both

EVENTS: List[Dict[str, Any]] = [
    {"type": "activity", "step": {"id": "s0", "title": "shell ls", "status": "start"}},
    {"type": "activity_output", "stepId": "s0", "stream": "stdout", "chunk": "a\u2028b\n"},
    {"type": "activity", "step": {"id": "s0", "title": "shell ls", "status": "error"}},
    {"type": "message_complete", "message": {"id": "m1", "text": "Done."}},
    {"type": "error", "message": "The run failed."},
    {"type": "done"},
]


def console(request: httpx.Request) -> Any:
    """The events route as a console answers it: numbered events after `Last-Event-ID`, output without a number."""
    assert request.url.path == "/workspace/conversations/conv_1/events"
    assert request.url.params["transport"] == "poll"
    after, number, text = int(request.headers.get("last-event-id", 0)), 0, ": keep-alive\n\n"
    for event in EVENTS:
        numbered = event["type"] != "activity_output"
        number += numbered
        if number > after:
            text += f"id: {number}\n" if numbered else ""
            sent = {**event, "at": f"2026-12-30T10:00:0{number}Z"}
            text += f"event: {event['type']}\ndata: {json.dumps(sent, ensure_ascii=False)}\n\n"
    return 200, text


def test_console_log_has_the_events_of_the_run() -> None:
    entries, _ = on_both("logs", console, "conv_1")
    assert [(e.seq, e.level, e.message, e.step_id) for e in entries] == [
        (1, "info", "shell ls (start)", "s0"),
        (1, "stdout", "a\u2028b\n", "s0"),
        (2, "error", "shell ls (error)", "s0"),
        (3, "info", "Done.", None),
        (4, "error", "The run failed.", None),
        (5, "info", None, None),
    ]
    assert entries[3].data["message"]["id"] == "m1"


def test_console_log_goes_on_after_the_last_entry_or_a_time() -> None:
    entries, _ = on_both("logs", console, "conv_1", since=2, limit=2)
    assert [e.seq for e in entries] == [3, 4]
    entries, _ = on_both("logs", console, "conv_1", since="2026-12-30T10:00:03Z")
    assert [e.seq for e in entries] == [4, 5]
    entries, _ = on_both("logs", console, "conv_1", since=5)
    assert entries == []


@pytest.mark.parametrize(
    ("since", "seen"),
    [
        ("2026-12-30T10:00:01Z", [1, 2, 3]),
        ("2026-12-30T10:00:01.100Z", [2, 3]),
        ("2026-12-30T15:30:01+05:30", [1, 2, 3]),
        ("2026-12-30T02:00:03-08:00", []),
        ("2026-12-30T10:00:02", [3]),
        ("2026-12-30", [1, 2, 3]),
        ("1", [2, 3]),
    ],
)
def test_since_is_compared_as_a_time(since: str, seen: List[int]) -> None:
    steps = [
        {"nodeId": "a", "status": "succeeded", "endedAt": "2026-12-30T10:00:01.100Z"},
        {"nodeId": "b", "status": "succeeded", "endedAt": "2026-12-30T10:00:01.900Z"},
        {"nodeId": "c", "status": "succeeded", "endedAt": "2026-12-30T10:00:02.500Z"},
    ]
    entries, _ = on_both("logs", lambda request: (200, {"id": "run_1", "steps": steps}), "run_1", since=since, mode="studio")
    assert [e.seq for e in entries] == seen


def test_an_entry_without_a_time_belongs_to_the_one_before_it() -> None:
    steps = [{"nodeId": "a", "endedAt": "2026-12-30T10:00:01Z"}, {"nodeId": "b"}, {"nodeId": "c", "startedAt": "2026-12-30T10:00:03Z"}, {"nodeId": "d"}]
    entries, _ = on_both(
        "logs", lambda request: (200, {"id": "run_1", "steps": steps}), "run_1", since="2026-12-30T10:00:02Z", mode="studio"
    )
    assert [e.step_id for e in entries] == ["c", "d"]


@pytest.mark.parametrize("since", ["yesterday", "", -1, "-1"])
@pytest.mark.parametrize("mode", ["console", "studio"])
def test_since_that_is_no_number_and_no_time_is_refused(since: Any, mode: str) -> None:
    error, sent = on_both("logs", console, "conv_1", since=since, mode=mode)
    assert isinstance(error, FleetValidationError)
    assert "`since` is the `seq` of an entry or a time" in error.message
    assert sent == []


def test_agent_server_log_has_the_steps_of_the_run() -> None:
    steps = [
        {"nodeId": "draft", "kind": "tool", "status": "succeeded", "endedAt": "2026-12-30T10:00:01Z"},
        {"nodeId": "check", "kind": "tool", "status": "failed", "error": {"message": "No file."}},
        {"nodeId": "ask", "kind": "approval", "status": "waiting", "waiting": {"reason": "Read the notes."}},
    ]

    def studio(request: httpx.Request) -> Any:
        assert request.url.path == "/studio/v1/runs/run_1"
        return 200, {"id": "run_1", "status": "waiting", "steps": steps}

    entries, _ = on_both("logs", studio, "run_1", mode="studio")
    assert [(e.seq, e.level, e.message) for e in entries] == [
        (1, "info", "draft (succeeded)"),
        (2, "error", "check (failed): No file."),
        (3, "info", "ask (waiting): Read the notes."),
    ]
    assert entries[0].timestamp == "2026-12-30T10:00:01Z"
    entries, _ = on_both("logs", studio, "run_1", since=1, limit=1, mode="studio")
    assert [e.step_id for e in entries] == ["check"]


def test_an_unknown_run_is_an_error() -> None:
    error, _ = on_both("logs", lambda request: (404, {"error": {"code": "not_found", "message": "No run."}}), "x")
    assert (error.status_code, error.message) == (404, "No run.")
