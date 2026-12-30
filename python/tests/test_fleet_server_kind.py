"""With `mode="auto"` every call finds the routes of the server it talks to, also the first one."""

from __future__ import annotations

import asyncio
from typing import Any, List

import httpx
import pytest

from fi.fleet import AsyncFleetClient, FleetClient, FleetError
from tests._fleet_calls import on_both

MISSING = 404, {"error": {"code": "not_found", "message": "No such route."}}


def agent_server(request: httpx.Request) -> Any:
    path = request.url.path
    if not path.startswith("/studio/v1/"):
        return MISSING
    if path == "/studio/v1/entries":
        return 200, {"entries": [{"id": "greet"}]}
    run = {"id": "run_1", "status": "succeeded", "entryId": "greet", "steps": [{"nodeId": "a", "message": "x"}]}
    return 200, {**run, "runs": [run], "approvals": [], "crons": [], "calls": [{"message": "x"}]}


@pytest.mark.parametrize(
    ("method", "arguments"),
    [
        ("get_run", ("run_1",)),
        ("logs", ("run_1",)),
        ("runs", ("greet",)),
        ("approvals", ()),
        ("approve", ("a1",)),
        ("schedules.list", ()),
        ("schedules.run_now", ("cron_1",)),
        ("deploy", ("greet",)),
    ],
)
def test_the_first_call_reaches_an_agent_server(method: str, arguments: Any) -> None:
    result, sent = on_both(method, agent_server, *arguments, mode="auto")
    assert not isinstance(result, FleetError)
    assert [r.url.path.startswith("/studio/v1/") for r in sent] == [True] * len(sent)


def test_what_invoke_found_is_kept() -> None:
    paths: List[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        status, body = agent_server(request)
        return httpx.Response(status, json=body)

    transport = httpx.MockTransport(answer)
    client = FleetClient("http://127.0.0.1:4100", transport=transport)
    assert client.get_run(client.invoke("greet", "hi", wait=False).id).id == "run_1"
    assert list(client.runs())[0].id == "run_1"
    assert paths[-2:] == ["/studio/v1/runs/run_1", "/studio/v1/runs"]
    assert paths.count("/studio/v1/entries") == 0  # the start of the run told it

    async def use() -> None:
        async with AsyncFleetClient("http://127.0.0.1:4100", transport=transport) as other:
            run = await other.invoke("greet", "hi", wait=False)
            assert (await other.get_run(run.id)).id == "run_1"

    asyncio.run(use())


def test_an_agent_server_without_agents_has_empty_lists() -> None:
    def answer(request: httpx.Request) -> Any:
        found = {"/studio/v1/entries": {"entries": []}, "/studio/v1/runs": {"runs": []}}.get(request.url.path)
        return (200, found) if found is not None else MISSING

    for method in ("list", "runs"):
        result, _ = on_both(method, answer, mode="auto")
        assert result == []


@pytest.mark.parametrize("code", ["insufficient_scope", "forbidden"])
def test_a_run_starts_for_a_caller_who_may_not_list_the_agents(code: str) -> None:
    def answer(request: httpx.Request) -> Any:
        if request.url.path.startswith("/studio/v1/entries"):
            return 403, {"error": {"code": code, "message": "You may not list the agents."}}
        return agent_server(request)

    run, _ = on_both("invoke", answer, "greet", "hi", mode="auto")
    assert run.id == "run_1"
    for method, arguments in (("list", ()), ("get", ("greet",))):
        error, _ = on_both(method, answer, *arguments, mode="auto")
        assert (error.status_code, error.message) == (403, "You may not list the agents.")


def test_an_unknown_agent_of_an_agent_server_is_reported_by_it() -> None:
    def answer(request: httpx.Request) -> Any:
        if request.url.path in ("/studio/v1/runs", "/studio/v1/entries/x"):
            return 404, {"error": {"code": "entry_not_found", "message": 'No entry has the id "x"'}}
        return MISSING

    for method, arguments in (("get", ("x",)), ("invoke", ("x", "hi"))):
        error, _ = on_both(method, answer, *arguments, mode="auto")
        assert error.message == 'No entry has the id "x"'


def test_a_console_is_asked_once_and_used_as_before() -> None:
    paths: List[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.startswith("/studio/"):
            return httpx.Response(MISSING[0], json=MISSING[1])
        return httpx.Response(200, json={"approvals": [], "conversations": []})

    client = FleetClient("http://127.0.0.1:4100", transport=httpx.MockTransport(answer))
    client.approvals()
    client.runs()
    assert paths == ["/studio/v1/entries", "/workspace/approvals", "/workspace/conversations"]


def test_an_unknown_agent_of_a_console_is_reported_by_the_console() -> None:
    def answer(request: httpx.Request) -> Any:
        if request.url.path == "/workspace/conversations":
            error = {"code": "not_found", "message": "Agent not found: x.", "detail": {"agentId": "x"}}
            return 404, {"schemaVersion": "omega-workspace/v1", "error": error}
        return MISSING

    for title in (None, "T"):
        error, _ = on_both("invoke", answer, "x", "hi", title=title, mode="auto")
        assert error.message == "Agent not found: x."


@pytest.mark.parametrize(
    "refusal",
    [
        {"code": "forbidden", "message": "This read requires an operator credential."},
        {"error": {"code": "scope_denied", "message": "The console requires a team."}},
        {"error": "route_not_allowed", "reason": "route_not_in_manifest"},
    ],
    ids=["person", "person without a team", "gateway that passes on the workspace only"],
)
def test_where_the_console_routes_are_closed_the_workspace_is_used(refusal: Any) -> None:
    def answer(request: httpx.Request) -> Any:
        if request.url.path == "/workspace/workforce":
            return 200, {"agents": [{"id": "agent_1", "name": "Billing"}]}
        if request.url.path == "/workspace/conversations":
            return 200, {"conversations": [{"id": "conv_1", "agentId": "agent_1"}]}
        return 403, refusal

    agents, _ = on_both("list", answer, mode="auto")
    assert [a.name for a in agents] == ["Billing"]
    runs, _ = on_both("runs", answer, "agent_1", mode="auto")
    assert [run.id for run in runs] == ["conv_1"]


def test_a_refusal_of_the_workspace_is_reported() -> None:
    refusal = {"error": {"code": "forbidden", "message": "Viewers cannot do this."}}
    for call in (("runs", "agent_1"), ("list",), ("invoke", "agent_1", "hi"), ("get", "agent_1")):
        method, *arguments = call
        error, sent = on_both(method, lambda request: (403, refusal), *arguments, mode="auto")
        assert (error.status_code, error.message) == (403, "Viewers cannot do this."), method
        assert not any(r.method == "POST" and r.url.path.startswith("/studio/") for r in sent)


def test_a_web_page_is_not_an_agent_server() -> None:
    def answer(request: httpx.Request) -> Any:
        if request.url.path.startswith("/studio/"):
            return 200, "<!doctype html>"
        return 200, {"approvals": [{"id": "a1"}]}

    found, sent = on_both("approvals", answer, mode="auto")
    assert (found[0].id, sent[-1].url.path) == ("a1", "/workspace/approvals")

    def nothing_else(request: httpx.Request) -> Any:
        return (200, "<!doctype html>") if request.url.path.startswith("/studio/") else MISSING

    for method, arguments in (("list", ()), ("get", ("greet",)), ("invoke", ("greet", "hi"))):
        error, _ = on_both(method, nothing_else, *arguments, mode="auto")
        assert (error.status_code, error.message) == (404, "No such route."), method
