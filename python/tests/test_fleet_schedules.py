"""Schedules take the same arguments on a console and on an agent server, and `run_now` returns the run."""

from __future__ import annotations

from typing import Any, Dict

import httpx
import pytest

from tests._fleet_calls import body, on_both

PLAN: Dict[str, Any] = {"actions": [{"kind": "run_agent", "agentId": "triage"}]}


def test_console_schedule_runs_the_agent_that_was_named() -> None:
    def answer(request: httpx.Request) -> Any:
        return 201, {"schedule": {"id": "sched_1", "enabled": True, "automation": PLAN}, "duplicate": False}

    made, sent = on_both("schedules.create", answer, "Check", "0 9 * * *", agent_id="triage", title="Daily")
    assert body(sent[0]) == {
        "prompt": "Check", "cadence": "0 9 * * *", "enabled": True, "title": "Daily", "agentId": "triage"
    }
    assert (made.agent_id, made.enabled, made.paused) == ("triage", True, False)
    _, sent = on_both("schedules.create", answer, "Check", "0 9 * * *", automation=PLAN)
    assert body(sent[0])["automation"] == PLAN
    _, sent = on_both("schedules.update", answer, "sched_1", enabled=False, agent_id="other", run_time_ms=60000)
    assert body(sent[0]) == {"enabled": False, "agentId": "other", "runTimeMs": 60000}


def test_agent_server_gets_its_own_names() -> None:
    def answer(request: httpx.Request) -> Any:
        return 200, {"id": "cron_1", "entry": "greet", "schedule": "0 9 * * *", "paused": body(request)["paused"]}

    made, sent = on_both(
        "schedules.create", answer, {"name": "Ada"}, "0 9 * * *", agent_id="greet", enabled=False, mode="studio"
    )
    assert body(sent[0]) == {"input": {"name": "Ada"}, "schedule": "0 9 * * *", "entry": "greet", "paused": True}
    assert (made.agent_id, made.enabled, made.paused) == ("greet", False, True)
    _, sent = on_both(
        "schedules.update", answer, "cron_1", enabled=True, prompt="x", cadence="0 8 * * *", timezone="UTC",
        mode="studio",
    )
    assert body(sent[0]) == {"paused": False, "input": "x", "schedule": "0 8 * * *", "timezone": "UTC"}


@pytest.mark.parametrize("enabled", [None, "false", 0])
def test_enabled_that_is_not_true_or_false_is_left_to_the_server(enabled: Any) -> None:
    def answer(request: httpx.Request) -> Any:
        return 400, {"error": {"code": "invalid_cron", "message": "paused must be true or false."}}

    for method, arguments in (("schedules.update", ("cron_1",)), ("schedules.create", ("x", "0 9 * * *"))):
        error, sent = on_both(method, answer, *arguments, enabled=enabled, mode="studio")
        assert (body(sent[0])["paused"], error.message) == (enabled, "paused must be true or false.")
        _, sent = on_both(method, answer, *arguments, enabled=enabled)
        assert body(sent[0])["enabled"] == enabled


def test_what_an_agent_server_does_not_have_reaches_it_and_is_refused() -> None:
    def answer(request: httpx.Request) -> Any:
        field = "title" if request.method == "POST" else "agent_id"
        assert field in body(request)
        return 400, {"error": {"code": "invalid_cron", "message": f"cron request has no field {field}"}}

    error, _ = on_both("schedules.create", answer, "x", "0 9 * * *", title="Daily", mode="studio")
    assert error.message == "cron request has no field title"
    error, _ = on_both("schedules.update", answer, "cron_1", agent_id="greet", mode="studio")
    assert error.message == "cron request has no field agent_id"


def test_run_now_returns_the_run() -> None:
    firing = {
        "id": "run_f1", "scheduleId": "sched_1", "status": "fired", "firedAt": "2026-12-30T10:00:00Z",
        "conversationId": "conv_1",
    }
    run, _ = on_both("schedules.run_now", lambda r: (202, {"schedule": {}, "run": firing}), "sched_1")
    assert (run.id, run.firing_id, run.status, run.created_at) == (
        "conv_1", "run_f1", "fired", "2026-12-30T10:00:00Z"
    )

    skipped = {"id": "run_f2", "scheduleId": "sched_1", "status": "skipped", "note": "Paused."}
    run, _ = on_both("schedules.run_now", lambda r: (202, {"schedule": {}, "run": skipped}), "sched_1")
    assert (run.id, run.status, run.note) == ("", "skipped", "Paused.")

    started = {"id": "run_1", "status": "running", "entryId": "greet"}
    run, _ = on_both("schedules.run_now", lambda r: (202, started), "cron_1", mode="studio")
    assert (run.id, run.agent_id) == ("run_1", "greet")
