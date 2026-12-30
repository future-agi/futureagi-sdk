"""A fork starts at the point that was asked for, or is refused before anything is sent."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from fi.fleet import FleetValidationError
from tests import _fleet_calls
from tests._fleet_calls import body


def on_both(*args: Any, **options: Any) -> Any:
    """`mode="auto"` may first look which server it talks to: that request is not part of the fork."""
    result, sent = _fleet_calls.on_both(*args, **options)
    return result, [request for request in sent if request.url.path != "/studio/v1/entries"]


CHECKPOINTS = [
    {"id": "cp_input", "phase": "after_superstep", "superstep": 0},
    {"id": "cp_wait", "phase": "waiting", "superstep": 1},
    {"id": "cp_after", "phase": "after_superstep", "superstep": 1},
    {"id": "cp_open", "phase": "waiting", "superstep": 2},
]


def studio(request: httpx.Request) -> Any:
    if request.method == "GET":
        return 200, {"id": "run_1", "status": "waiting", "checkpoints": CHECKPOINTS}
    plan = {"kind": "replay", "checkpointId": body(request)["checkpointId"], "step": 2}
    return 202, {"run": {"id": "run_2", "status": "running"}, "plan": plan}


def console(request: httpx.Request) -> Any:
    if request.method == "GET":
        named = [("m1", "user"), ("decision_1", "agent"), ("task_1:final", "agent"), ("task_1:truncated", "agent")]
        messages = [{"id": name, "role": role} for name, role in [*named, ("m3", "user")]]
        return 200, {"conversation": {"id": "conv_1", "status": "done"}, "messages": messages}
    return 201, {"conversation": {"id": "conv_2", "status": "done"}}


@pytest.mark.parametrize("method", ["fork", "rewind"])
@pytest.mark.parametrize("mode", ["studio", "auto"])
def test_agent_server_forks_at_a_step(method: str, mode: str) -> None:
    result, sent = on_both(method, studio, "run_1", step=2, mode=mode)
    assert [r.url.path for r in sent] == ["/studio/v1/runs/run_1", "/studio/v1/runs/run_1/fork"]
    assert body(sent[1]) == {"checkpointId": "cp_after"}
    assert sent[1].headers["prefer"] == "respond-async"
    assert (result.id, result.step, result.checkpoint_id, result.source_run_id) == ("run_2", 2, "cp_after", "run_1")


def test_agent_server_forks_at_a_checkpoint() -> None:
    _, sent = on_both("fork", studio, "run_1", checkpoint_id="cp_input", idempotency_key="k", mode="studio")
    assert [r.url.path for r in sent] == ["/studio/v1/runs/run_1/fork"]
    assert body(sent[0]) == {"checkpointId": "cp_input"}
    assert sent[0].headers["idempotency-key"] == "k"


def test_a_step_that_the_run_does_not_have_is_refused() -> None:
    error, sent = on_both("fork", studio, "run_1", step=7, mode="studio")
    assert error.code == "unknown_step"
    assert "1, 2, 3" in error.message
    assert [r.method for r in sent] == ["GET"]


@pytest.mark.parametrize("mode", ["console", "workspace", "auto"])
def test_console_forks_at_a_message(mode: str) -> None:
    # The answer of a task has one id in the list of messages, and others that the console takes for it.
    # It does not take the id of a decision or a notice, so the question that they belong to is sent.
    known = {name: name for name in ("m1", "m3", "task_1:final", "task_1:answer", "task_1:unnarrated")}
    for message, sent_as in {**known, "decision_1": "m1", "task_1:truncated": "m1"}.items():
        result, sent = on_both("fork", console, "conv_1", up_to_message_id=message, mode=mode)
        assert [r.url.path for r in sent] == ["/workspace/conversations/conv_1", "/workspace/conversations/conv_1/fork"]
        assert body(sent[1]) == {"upToMessageId": sent_as}
        assert (result.id, result.up_to_message_id, result.source_run_id) == ("conv_2", message, "conv_1")
    _, sent = on_both("fork", console, "conv_1", mode=mode)
    assert [body(r) for r in sent] == [{}]


@pytest.mark.parametrize("method", ["fork", "rewind"])
@pytest.mark.parametrize("message", ["msg_typo", "", "task_1:typo", "task_2:final", ":final"])
def test_a_message_that_the_run_does_not_have_is_refused(method: str, message: str) -> None:
    error, sent = on_both(method, console, "conv_1", up_to_message_id=message)
    assert isinstance(error, FleetValidationError)
    assert error.code == "unknown_message"
    assert "get_run(run_id).messages" in error.message
    assert [r.method for r in sent] == ["GET"]


@pytest.mark.parametrize(
    ("mode", "point"),
    [
        ("console", {"step": 3}),
        ("workspace", {"checkpoint_id": "cp_1"}),
        ("studio", {"up_to_message_id": "m3"}),
        ("studio", {}),
        ("auto", {"step": 3, "up_to_message_id": "m3"}),
    ],
)
def test_a_point_that_the_server_does_not_know_is_refused_before_sending(mode: str, point: Any) -> None:
    error, sent = on_both("fork", console, "run_1", mode=mode, **point)
    assert isinstance(error, FleetValidationError)
    assert error.code == "unsupported_argument"
    assert sent == []


def test_rewind_needs_a_point() -> None:
    error, sent = on_both("rewind", console, "conv_1")
    assert "up_to_message_id" in error.message
    assert sent == []
