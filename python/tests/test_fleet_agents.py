"""Creating, stopping and deleting agents: every argument reaches the server or is refused before anything is sent."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import httpx
import pytest

from fi.fleet import FleetNotFoundError, FleetValidationError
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


@pytest.mark.parametrize(
    "front_matter",
    [
        "name: triage",
        'name: "triage"',
        "name: 'triage'  # c",
        "name:   triage  # the first one",
        "name : triage",
        "description: d\nname: triage   ",
        "  # c\n\n  name: triage",
        "model:\n  name: other\nname: triage",
    ],
)
def test_the_name_of_the_definition_may_be_given_too(front_matter: str) -> None:
    markdown = f"---\n{front_matter}\n---\nname: other"
    assert definition(name="triage", markdown=markdown) == markdown
    error, sent = on_both("create", made, name="other", markdown=markdown)
    assert ("does not take `name`" in error.message, sent) == (True, [])


@pytest.mark.parametrize("front_matter", ["description: d", '"name": triage', "name: >-\n  triage", 'name: "tri\\u0061ge"'])
def test_a_name_that_only_the_server_can_read_is_left_to_it(front_matter: str) -> None:
    markdown = f"---\n{front_matter}\n---\nname: other"
    assert definition(name="triage", markdown=markdown) == markdown


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
@pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r"])
def test_a_definition_from_a_file(tmp_path: Path, encoding: str, line_end: str) -> None:
    lines = ["---", "name: triage", "description: Prüft", "approvals:", "  unattended: false", "---", "Help.", ""]
    file = tmp_path / "triage.md"
    file.write_bytes(line_end.join(lines).encode(encoding))
    markdown = file.read_bytes().decode("utf-8")
    assert markdown.startswith("\ufeff") == (encoding == "utf-8-sig")
    for mode in ("console", "auto"):
        for name in (None, "triage"):
            assert definition(name=name, markdown=markdown, mode=mode) == line_end.join(lines)
        error, sent = on_both("create", made, name="other", markdown=markdown, mode=mode)
        assert ("does not take `name`" in error.message, sent) == (True, [])


@pytest.mark.parametrize("encoding", ["cp1252", "cp1251"])
@pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r"])
def test_a_definition_read_in_another_encoding_is_refused(tmp_path: Path, encoding: str, line_end: str) -> None:
    file = tmp_path / "triage.md"
    file.write_bytes(line_end.join(["---", "name: triage", "tools: [file_read]", "---", "Help.", ""]).encode("utf-8-sig"))
    markdown = file.read_text(encoding=encoding)
    for mode in ("console", "auto"):
        for name in (None, "triage", "other"):
            error, sent = on_both("create", made, name=name, markdown=markdown, mode=mode)
            assert isinstance(error, FleetValidationError)
            assert ("read the file with encoding='utf-8-sig'" in error.message, sent) == (True, [])


FRONT_MATTER = "---\nname: triage\ndescription: d\ntools: [file_read]\napprovals:\n  riskyActions: deny\n---\nHelp.\n"


@pytest.mark.parametrize(
    "markdown",
    [
        "# My agent\n" + FRONT_MATTER,
        "<!-- keep this file -->\n\n" + FRONT_MATTER,
        "My agent\n---\nHelp.\n" + FRONT_MATTER,
        "```\n" + FRONT_MATTER + "```\n",
        "# My agent\n" + FRONT_MATTER.replace("name: triage\n", ""),
        "# My agent\n" + FRONT_MATTER.replace("name:", '"name" :'),
        "\ufffd\ufffd" + FRONT_MATTER,
        "# My agent\n" + FRONT_MATTER.replace("description: d", "description: d ---"),
    ],
)
@pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r"])
def test_front_matter_that_is_not_first_is_refused(markdown: str, line_end: str) -> None:
    for mode in ("console", "auto"):
        for name in (None, "triage"):
            error, sent = on_both("create", made, name=name, markdown=markdown.replace("\n", line_end), mode=mode)
            assert isinstance(error, FleetValidationError)
            assert ("Something stands before the front matter" in error.message, sent) == (True, [])


@pytest.mark.parametrize("encoding", ["cp1252", "cp1251", "latin-1", "cp437", "utf-16"])
def test_a_definition_from_a_utf_16_file(tmp_path: Path, encoding: str) -> None:
    file = tmp_path / "triage.md"
    file.write_text(FRONT_MATTER, encoding="utf-16")
    markdown = file.read_text(encoding=encoding)
    if encoding == "utf-16":
        assert definition(name="triage", markdown=markdown) == FRONT_MATTER
        return
    for name in (None, "triage"):
        error, sent = on_both("create", made, name=name, markdown=markdown)
        assert isinstance(error, FleetValidationError)
        assert ("encoding='utf-16'" in error.message, sent) == (True, [])


@pytest.mark.parametrize(
    "instructions",
    [
        "Help.\n---\nBe kind.",
        "Help.\n\n---\n\nBe kind.\n\n---\n\nAsk for the name: it is needed.",
        "Rules\n---\nBe kind.\n\nTone\n---\nCalm.",
        "| name | tools |\n|---|---|\n| a | b |\n\n---\nHelp.",
        "name | tools\n--- | ---\na | b\n\n---\nHelp.",
        "name: the name of the customer\ntools: none\n---\nHelp.",
        "Help.\n---\nname: the name of the customer",
        "***\nHelp.\n***",
    ],
)
def test_instructions_may_hold_rules_tables_and_headings(instructions: str) -> None:
    for mode in ("console", "auto"):
        assert instructions in definition(name="a", markdown=instructions, mode=mode)


@pytest.mark.parametrize("markdown", [b"---\nname: a\n---\nx", b"", Path("a.md")])
def test_markdown_that_is_no_text_is_refused(markdown: Any) -> None:
    for mode in ("console", "auto", "workspace"):
        error, sent = on_both("create", made, name="a", markdown=markdown, mode=mode)
        assert isinstance(error, FleetValidationError)
        assert ("`markdown` takes text, not " in error.message, sent) == (True, [])


def test_instructions_from_a_file_with_a_byte_order_mark() -> None:
    assert definition(name="a", markdown="\ufeffHelp.") == definition(name="a", markdown="Help.")


@pytest.mark.parametrize("empty", ["", "\ufeff"])
@pytest.mark.parametrize("options", [{}, {"purpose": "p"}, {"work_mode": "always_on"}])
def test_an_empty_text_is_no_markdown(empty: str, options: Dict[str, Any]) -> None:
    for mode in ("auto", "console", "workspace"):
        result, sent = on_both("create", made, name="a", markdown=empty, mode=mode, **options)
        expected, sent_without = on_both("create", made, name="a", mode=mode, **options)
        assert (str(result), [r.content for r in sent]) == (str(expected), [r.content for r in sent_without])


def test_an_example_of_a_front_matter_needs_one_before_it() -> None:
    example = "Write definitions like this:\n" + FRONT_MATTER
    error, _ = on_both("create", made, name="a", markdown=example)
    assert "If it is only an example in your instructions" in error.message
    own = "---\nname: a\ndescription: d\n---\n" + example
    assert definition(markdown=own) == own


def test_auto_goes_to_the_console_when_the_workforce_is_closed_to_the_key() -> None:
    def operator(request: httpx.Request) -> Any:
        if "workforce" not in request.url.path:
            return made(request)
        return 403, {"error": {"code": "unauthenticated", "message": "Explicit workspace authority is required."}}

    agent, sent = on_both("create", operator, name="triage", role="Support", unattended=True, mode="auto")
    assert (agent.name, [r.url.path for r in sent]) == ("triage", ["/workspace/workforce/agents", "/os/agents"])
    assert "Role: Support" in body(sent[1])["markdown"]
    error, sent = on_both("create", operator, name="triage", work_mode="always_on", mode="auto")
    assert (error.status_code, len(sent)) == (403, 1)


def test_an_agent_server_undeploys_no_agents() -> None:
    error, sent = on_both("undeploy", made, "greet", mode="studio")
    assert (error.code, sent) == ("unsupported_in_studio_mode", [])


@pytest.mark.parametrize("method", ["delete", "pause", "resume"])
def test_the_name_of_an_agent_is_no_run(method: str) -> None:
    refusal = {"error": {"code": "not_found", "message": "run greet was not found"}}
    error, sent = on_both(method, lambda request: (404, refusal), "greet", mode="studio")
    assert isinstance(error, FleetNotFoundError)
    assert (error.status_code, error.code, len(sent)) == (404, "not_found", 1)
    assert error.message == (
        "run greet was not found. An agent server pauses, resumes and deletes runs, not agents: pass the id of a run."
    )


@pytest.mark.parametrize("options", [{}, {"target_kind": "run"}])
def test_runs_of_an_agent_server_are_paused_resumed_and_deleted(options: Dict[str, Any]) -> None:
    def answer(request: httpx.Request) -> Any:
        return (200, {"deleted": "run_1"}) if request.method == "DELETE" else (202, {"id": "run_1", "status": "running"})

    _, sent = on_both("pause", answer, "run_1", reason="lunch", mode="studio", **options)
    assert (sent[0].url.path, body(sent[0])) == ("/studio/v1/runs/run_1/pause", {"reason": "lunch"})
    _, sent = on_both("resume", answer, "run_1", mode="studio", **options)
    # The answer comes when the run goes on, not when it has ended.
    assert sent[0].headers["prefer"] == "respond-async"
    result, sent = on_both("delete", answer, "run_1", mode="studio")
    assert (result, sent[0].method, sent[0].url.path) == ({"deleted": "run_1"}, "DELETE", "/studio/v1/runs/run_1")


def test_workforce_takes_no_reason_for_a_pause() -> None:
    error, sent = on_both("pause", made, "agent_1", reason="lunch", mode="workspace")
    assert (error.code, sent) == ("unsupported_argument", [])


def test_undeploy_stops_an_agent_of_the_console() -> None:
    agent, sent = on_both("undeploy", made, "triage")
    assert (sent[0].method, sent[0].url.path) == ("POST", "/os/agents/triage/undeploy")
    assert agent.status == "registered"
    error, sent = on_both("undeploy", made, "agent_1", mode="workspace")
    assert (error.code, sent) == ("unsupported_in_workspace_mode", [])
