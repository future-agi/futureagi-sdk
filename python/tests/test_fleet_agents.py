"""Creating, stopping and deleting agents: every argument reaches the server or is refused before anything is sent."""

from __future__ import annotations

from typing import Any, Dict

import httpx
import pytest

from fi.fleet import FleetValidationError
from tests import _fleet_calls
from tests._fleet_calls import body


def on_both(*args: Any, **options: Any) -> Any:
    """`mode="auto"` may first look which server it talks to: that request is not part of the call."""
    result, sent = _fleet_calls.on_both(*args, **options)
    return result, [request for request in sent if request.url.path != "/studio/v1/entries"]


def made(request: httpx.Request) -> Any:
    return 201, {"name": "triage", "status": "registered"}


def definition(**options: Any) -> str:
    _, sent = on_both("create", made, **options)
    assert sent[0].url.path == "/os/agents"
    return body(sent[0])["markdown"]


def test_console_definition_has_the_required_parts() -> None:
    assert definition(name="triage") == (
        '---\nname: "triage"\ndescription: "Managed Fleet agent `triage`."\n---\n\nManaged Fleet agent `triage`.\n'
    )


def test_console_definition_holds_every_field() -> None:
    text = definition(
        name="triage", role="Support: tier 1 #x", purpose='Label "new"\nissues', responsibilities=["Read: all"],
        model_id="m-1", unattended=True, markdown="Label each issue.",
    )
    assert text == (
        '---\nname: "triage"\ndescription: "Label \\"new\\" issues"\nmodel: "m-1"\n'
        "approvals:\n  unattended: true\n---\n\n"
        'Role: Support: tier 1 #x\n\nLabel "new"\nissues\n\nLabel each issue.\n\n## Responsibilities\n- Read: all\n'
    )


def test_a_whole_definition_is_sent_as_it_is() -> None:
    markdown = "---\nname: triage\ndescription: d\n---\nHelp."
    assert definition(markdown=markdown) == markdown
    assert definition(markdown=markdown, mode="auto") == markdown


@pytest.mark.parametrize(
    ("mode", "options", "named"),
    [
        ("console", {"name": "a", "work_mode": "on_demand"}, "`work_mode`"),
        ("console", {"name": "a", "connector_binding_ids": ["c"], "sharing": {}}, "`connector_binding_ids`, `sharing`"),
        ("console", {"markdown": "---\nname: a\n---\nx", "role": "r"}, "`role`"),
        ("console", {"markdown": "Help."}, "`name`"),
        ("workspace", {"name": "a", "markdown": "Help."}, "`markdown`"),
        ("auto", {"name": "a", "markdown": "Help.", "work_mode": "always_on"}, "`work_mode`"),
        ("studio", {"name": "a"}, "An agent server creates no agents"),
    ],
)
def test_what_the_server_does_not_take_is_refused(mode: str, options: Dict[str, Any], named: str) -> None:
    error, sent = on_both("create", made, mode=mode, **options)
    assert isinstance(error, FleetValidationError)
    assert named in error.message
    assert sent == []


def test_one_text_is_a_list_of_one() -> None:
    assert definition(name="triage", responsibilities="Read") == definition(name="triage", responsibilities=["Read"])
    _, sent = on_both(
        "create", made, name="a", responsibilities="Read", connector_binding_ids="slack", mode="workspace"
    )
    assert (body(sent[0])["responsibilities"], body(sent[0])["connectorBindingIds"]) == (["Read"], ["slack"])


def test_lists_are_read_once_for_all_requests() -> None:
    class Texts:
        reads = 0

        def __iter__(self) -> Any:
            self.reads += 1
            return iter(["Read"])

    def console_only(request: httpx.Request) -> Any:
        return made(request) if request.url.path == "/os/agents" else (404, {})

    texts = Texts()
    _, sent = on_both("create", console_only, name="a", responsibilities=texts, mode="auto")
    assert [request.url.path for request in sent] == ["/workspace/workforce/agents", "/os/agents"]
    assert "- Read" in body(sent[1])["markdown"]
    assert texts.reads == 2  # once by each of the two clients


def test_workforce_gets_its_fields() -> None:
    for mode in ("workspace", "auto"):
        _, sent = on_both("create", made, name="Billing", role="Finance", work_mode="always_on", mode=mode)
        assert sent[0].url.path == "/workspace/workforce/agents"
        assert (body(sent[0])["workMode"], body(sent[0])["role"]) == ("always_on", "Finance")
    _, sent = on_both("create", made, name="Billing", mode="workspace")
    assert body(sent[0])["workMode"] == "on_demand"


def test_auto_goes_to_the_other_routes_when_the_first_are_missing() -> None:
    def console_only(request: httpx.Request) -> Any:
        return (404, {"code": "not_found"}) if "workforce" in request.url.path else made(request)

    _, sent = on_both("create", console_only, name="triage", role="Support", mode="auto")
    assert [r.url.path for r in sent] == ["/workspace/workforce/agents", "/os/agents"]
    assert "Role: Support" in body(sent[1])["markdown"]

    def workforce_only(request: httpx.Request) -> Any:
        return (404, {"code": "not_found"}) if "/os/" in request.url.path else made(request)

    _, sent = on_both("create", workforce_only, name="triage", mode="auto")
    assert [r.url.path for r in sent] == ["/os/agents", "/workspace/workforce/agents"]


@pytest.mark.parametrize("method", ["delete", "pause", "resume", "undeploy"])
def test_an_agent_name_is_never_used_as_a_run_id(method: str) -> None:
    error, sent = on_both(method, made, "greet", mode="studio")
    assert error.code == "unsupported_in_studio_mode"
    assert sent == []


def test_runs_of_an_agent_server_pause_and_resume() -> None:
    def answer(request: httpx.Request) -> Any:
        return 202, {"id": "run_1", "status": "running"}

    _, sent = on_both("pause", answer, "run_1", target_kind="run", reason="lunch", mode="studio")
    assert (sent[0].url.path, body(sent[0])) == ("/studio/v1/runs/run_1/pause", {"reason": "lunch"})
    _, sent = on_both("resume", answer, "run_1", target_kind="run", mode="studio")
    # The answer comes when the run goes on, not when it has ended.
    assert sent[0].headers["prefer"] == "respond-async"


def test_workforce_takes_no_reason_for_a_pause() -> None:
    error, sent = on_both("pause", made, "agent_1", reason="lunch", mode="workspace")
    assert (error.code, sent) == ("unsupported_argument", [])


def test_undeploy_stops_an_agent_of_the_console() -> None:
    agent, sent = on_both("undeploy", made, "triage")
    assert (sent[0].method, sent[0].url.path) == ("POST", "/os/agents/triage/undeploy")
    assert agent.status == "registered"
    error, sent = on_both("undeploy", made, "agent_1", mode="workspace")
    assert (error.code, sent) == ("unsupported_in_workspace_mode", [])
