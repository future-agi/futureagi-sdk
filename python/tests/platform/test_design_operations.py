from __future__ import annotations

import asyncio
import json
from pathlib import Path

import fi.platform as fp
import httpx
import pytest
import yaml

BASE = "http://backend.test"
AGENT = "22222222-2222-4222-8222-22222222222a"
VERSION = "33333333-3333-4333-8333-33333333333a"
OTHER = "33333333-3333-4333-8333-33333333333b"
ENV = "11111111-1111-4111-8111-11111111111a"
EDIT = "0123456789abcdef0123456789abcdef"
REVISION = "a" * 64
A = f"/simulate/agent-definitions/{AGENT}/versions/{VERSION}/"
H = f"/simulate/api/harness-environments/{ENV}/"


def _client(sent: list[httpx.Request], status: int = 200) -> fp.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, json={"status": True, "result": {}})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    return fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=http)


CASES = [
    (lambda c: c.simulation.environments.design_review.get(ENV), "GET", H + "design-review/", None, [], 200),
    (lambda c: c.simulation.environments.design_review.edit(ENV, op="edit", kind="rule", item_id="r1", text="Refund within 30 days"),
     "POST", H + "design-review/edits/", {"op": "edit", "kind": "rule", "id": "r1", "text": "Refund within 30 days"}, [], 200),
    (lambda c: c.simulation.environments.design_review.undo_edit(ENV, EDIT), "DELETE", H + f"design-review/edits/{EDIT}/", None, [], 200),
    (lambda c: c.simulation.environments.design_review.impact(ENV, kind="table", item_id="orders"),
     "GET", H + "design-review/impact/", None, [("kind", "table"), ("id", "orders")], 200),
    (lambda c: c.simulation.environments.design_review.approve(ENV, revision=REVISION),
     "POST", H + "design-review/approve/", {"revision": REVISION}, [], 200),
    (lambda c: c.simulation.environments.design_review.retry_source(ENV), "POST", H + "design-review/sources/retry/", {}, [], 200),
    (lambda c: c.simulation.environments.design_review.remove_source(ENV, key="doc-1"),
     "POST", H + "design-review/sources/remove/", {"key": "doc-1"}, [], 200),
    (lambda c: c.simulation.environments.design_review.discard(ENV), "POST", H + "design-review/discard/", {}, [], 200),
    (lambda c: c.simulation.environments.scratch_design.get(ENV), "GET", H + "design-edits/", None, [], 200),
    (lambda c: c.simulation.environments.scratch_design.edit(ENV, op="remove", section="tools", index=2),
     "POST", H + "design-edits/edits/", {"op": "remove", "section": "tools", "index": 2}, [], 200),
    (lambda c: c.simulation.environments.scratch_design.undo_edit(ENV, EDIT), "DELETE", H + f"design-edits/edits/{EDIT}/", None, [], 200),
    (lambda c: c.simulation.environments.scratch_design.impact(ENV, section="records", index=0),
     "GET", H + "design-edits/impact/", None, [("section", "records"), ("index", "0")], 200),
    (lambda c: c.simulation.environments.scratch_design.approve(ENV, revision=REVISION),
     "POST", H + "design-edits/approve/", {"revision": REVISION}, [], 200),
    (lambda c: c.simulation.environments.retry_build(ENV), "POST", H + "build/retry/", {}, [], 202),
    (lambda c: c.simulation.environments.scenario_tags.list(ENV), "GET", H + "scenario-tags/", None, [], 200),
    (lambda c: c.simulation.environments.scenario_tags.change(ENV, scenario_keys=["refund-flow"], add=["smoke"], remove=["old"]),
     "POST", H + "scenario-tags/change/", {"scenario_keys": ["refund-flow"], "add": ["smoke"], "remove": ["old"]}, [], 200),
    (lambda c: c.simulation.environments.scenario_tags.set(ENV, "refund-flow", tags=["smoke", "billing"]),
     "PUT", H + "scenario-tags/scenarios/refund-flow/", {"tags": ["smoke", "billing"]}, [], 200),
    (lambda c: c.agents.connected(connector="vapi", assistant_id="asst-1"),
     "GET", "/simulate/agents/connected/", None, [("connector", "vapi"), ("assistant_id", "asst-1")], 200),
    (lambda c: c.agents.versions.compatibility(AGENT, VERSION, environment_id=ENV),
     "GET", A + "compatibility/", None, [("environment_id", ENV)], 200),
    (lambda c: c.agents.connect_availability(), "GET", "/simulate/agents/connect/availability/", None, [], 200),
    (lambda c: c.agents.versions.code.tree(AGENT, VERSION), "GET", A + "code/tree/", None, [], 200),
    (lambda c: c.agents.versions.code.file(AGENT, VERSION, path="src/main.py"),
     "GET", A + "code/file/", None, [("path", "src/main.py")], 200),
    (lambda c: c.agents.versions.code.changes(AGENT, VERSION, against=OTHER),
     "GET", A + "code/changes/", None, [("against", OTHER)], 200),
    (lambda c: c.agents.versions.code.compare(AGENT, VERSION, against=OTHER),
     "GET", A + "code/compare/", None, [("against", OTHER)], 200),
    (lambda c: c.agents.versions.code.patches(AGENT, VERSION, path=["src/main.py", "src/tools.py"], against=OTHER),
     "GET", A + "code/compare/patches/", None, [("path", "src/main.py"), ("path", "src/tools.py"), ("against", OTHER)], 200),
]


@pytest.mark.parametrize("call,method,path,body,query,status", CASES)
def test_each_operation_sends_its_method_path_query_and_body(call, method, path, body, query, status):
    sent: list[httpx.Request] = []
    call(_client(sent, status))
    request = sent[0]
    assert (request.method, request.url.path) == (method, path)
    assert sorted(request.url.params.multi_items()) == sorted(query)
    if body is None:
        assert request.content in (b"", b"{}")
    else:
        assert json.loads(request.content or b"{}") == body


MCP_TOOLS = {
    "get_environment_design_review": "simulation.environments.design_review.get",
    "edit_environment_design": "simulation.environments.design_review.edit",
    "undo_environment_design_edit": "simulation.environments.design_review.undo_edit",
    "get_environment_design_impact": "simulation.environments.design_review.impact",
    "approve_environment_design": "simulation.environments.design_review.approve",
    "retry_environment_design_source": "simulation.environments.design_review.retry_source",
    "remove_environment_design_source": "simulation.environments.design_review.remove_source",
    "discard_environment_design": "simulation.environments.design_review.discard",
    "get_scratch_design_edits": "simulation.environments.scratch_design.get",
    "edit_scratch_design": "simulation.environments.scratch_design.edit",
    "undo_scratch_design_edit": "simulation.environments.scratch_design.undo_edit",
    "get_scratch_design_impact": "simulation.environments.scratch_design.impact",
    "approve_scratch_design": "simulation.environments.scratch_design.approve",
    "retry_environment_build": "simulation.environments.retry_build",
    "list_environment_scenario_tags": "simulation.environments.scenario_tags.list",
    "change_environment_scenario_tags": "simulation.environments.scenario_tags.change",
    "set_scenario_tags": "simulation.environments.scenario_tags.set",
    "find_connected_agent": "agents.connected",
    "check_agent_version_compatibility": "agents.versions.compatibility",
    "get_agent_connect_availability": "agents.connect_availability",
    "get_agent_version_code_tree": "agents.versions.code.tree",
    "get_agent_version_code_file": "agents.versions.code.file",
    "list_agent_version_code_changes": "agents.versions.code.changes",
    "compare_agent_version_code": "agents.versions.code.compare",
    "get_agent_version_code_patches": "agents.versions.code.patches",
}
DESTRUCTIVE = {"remove_environment_design_source", "discard_environment_design"}
OPEN_WORLD = {
    "approve_environment_design",
    "retry_environment_design_source",
    "remove_environment_design_source",
    "approve_scratch_design",
    "retry_environment_build",
}


def test_each_operation_names_its_mcp_tool_and_access():
    catalog = yaml.safe_load((Path(__file__).resolve().parents[3] / "sdkgen/catalog/operations.yaml").read_text())
    mapped = {e["surfaces"]["mcp"]["name"]: e for e in catalog["operations"] if isinstance(e["surfaces"].get("mcp"), dict)}
    assert len(MCP_TOOLS) == len(CASES) == 25
    for tool, op_id in MCP_TOOLS.items():
        entry = mapped[tool]
        mcp = entry["surfaces"]["mcp"]
        assert entry["id"] == op_id and mcp["group"] == "simulation", tool
        expected = "destructive" if tool in DESTRUCTIVE else "read" if entry["operation"]["method"] == "GET" else "write"
        assert mcp["access"] == expected, tool
        assert bool(mcp.get("open_world")) == (tool in OPEN_WORLD), tool
        assert "pagination" not in entry, tool


def test_typed_results_read_the_design_and_the_build_retry():
    results = {
        H + "design-review/": {
            "environment_id": ENV, "status": "awaiting_approval", "agent_version_id": None, "agent_changed": False,
            "scenario_count": 3, "tables": [], "tools": [], "rules": [], "use_cases": [],
            "brief": {}, "actors": [], "unsupported": [], "edits": [], "revision": REVISION,
            "created_at": None, "approved_at": None,
        },
        H + "build/retry/": {"environment_id": ENV, "state": "queued", "resume_from": "checks"},
        H + "design-review/sources/remove/": {"source_review_id": None},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        status = 202 if request.url.path.endswith("/build/retry/") else 200
        return httpx.Response(status, json={"status": True, "result": results[request.url.path]})

    client = fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    design = client.simulation.environments.design_review.get(ENV)
    assert design.revision == REVISION and design.scenario_count == 3
    retry = client.simulation.environments.retry_build(ENV)
    assert retry.state == "queued" and retry.resume_from == "checks"
    assert client.simulation.environments.design_review.remove_source(ENV, key="doc-1").source_review_id is None


def test_async_client_sends_the_renamed_design_item_as_id():
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"status": True, "result": {}})

    async def go():
        client = fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        await client.simulation.environments.design_review.edit(ENV, op="remove", kind="tool", item_id="refund")
        await client.simulation.environments.design_review.impact(ENV, kind="tool", item_id="refund")

    asyncio.run(go())
    assert json.loads(sent[0].content) == {"op": "remove", "kind": "tool", "id": "refund"}
    assert sorted(sent[1].url.params.multi_items()) == [("id", "refund"), ("kind", "tool")]
