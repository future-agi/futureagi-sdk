"""Runs can be read page by page, and each run of a list can be opened."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from fi.fleet import FleetNotFoundError, FleetRunPage
from tests._fleet_calls import on_both


@pytest.mark.parametrize(
    ("mode", "agent", "path", "query"),
    [
        ("console", "triage", "/os/agents/triage/runs", {}),
        ("console", None, "/workspace/conversations", {}),
        ("workspace", "triage", "/workspace/conversations", {"agentId": "triage"}),
    ],
)
def test_console_pages_with_a_cursor(mode: str, agent: Any, path: str, query: Any) -> None:
    def answer(request: httpx.Request) -> Any:
        name = "runs" if "/os/" in request.url.path else "conversations"
        if "cursor" not in request.url.params:
            return 200, {name: [{"id": "conv_1", "agentId": "triage"}], "nextCursor": "c2"}
        return 200, {name: [{"id": "conv_2", "agentId": "triage"}]}

    page, sent = on_both("runs", answer, agent, status="done", limit=1, mode=mode)
    assert (sent[0].url.path, dict(sent[0].url.params)) == (path, {"status": "done", "limit": "1", **query})
    assert isinstance(page, list) and isinstance(page, FleetRunPage)
    assert ([run.id for run in page], page.next_cursor) == (["conv_1"], "c2")
    page, _ = on_both("runs", answer, agent, status="done", limit=1, cursor=page.next_cursor, mode=mode)
    assert ([run.id for run in page], page.next_cursor) == (["conv_2"], None)


def test_agent_server_pages_with_the_same_argument() -> None:
    def answer(request: httpx.Request) -> Any:
        assert "cursor" not in request.url.params
        offset = int(request.url.params.get("offset", 0))
        return 200, {"runs": [{"id": f"run_{offset}", "entryId": "greet"}], "nextOffset": 1 if offset == 0 else None}

    page, _ = on_both("runs", answer, "greet", limit=1, mode="studio")
    assert (page[0].id, page[0].agent_id, page.next_cursor) == ("run_0", "greet", "1")
    page, _ = on_both("runs", answer, "greet", limit=1, cursor=page.next_cursor, mode="studio")
    assert (page[0].id, page.next_cursor) == ("run_1", None)


@pytest.mark.parametrize("mode", ["workspace", "studio"])
def test_get_run_with_an_agent_opens_a_run_of_that_agent_only(mode: str) -> None:
    def answer(request: httpx.Request) -> Any:
        assert request.url.path in ("/workspace/conversations/r1", "/studio/v1/runs/r1")
        if mode == "studio":
            return 200, {"id": "r1", "status": "succeeded", "entryId": "greet"}
        return 200, {"conversation": {"id": "r1", "status": "done", "agentId": "greet"}, "messages": []}

    run, _ = on_both("get_run", answer, "r1", agent="greet", mode=mode)
    assert (run.id, run.agent_id) == ("r1", "greet")
    error, _ = on_both("get_run", answer, "r1", agent="other", mode=mode)
    assert isinstance(error, FleetNotFoundError)
    assert error.message == "Run r1 is a run of greet, not of other."
