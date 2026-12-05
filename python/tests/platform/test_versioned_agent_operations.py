"""The versioned agent and environment operations on client.agents and client.simulation, against
an in-process httpx MockTransport (no backend)."""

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
ENV = "11111111-1111-4111-8111-11111111111a"
RUN = "44444444-4444-4444-8444-44444444444a"
CALL = "55555555-5555-4555-8555-55555555555a"
SCAN = "66666666-6666-4666-8666-66666666666a"
A = f"/simulate/agent-definitions/{AGENT}/"
H = f"/simulate/api/harness-environments/{ENV}/"
V3 = f"/simulate/v3/test-executions/{RUN}/"


def _client(sent: list[httpx.Request], status: int = 200) -> fp.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if status == 204:
            return httpx.Response(204)
        return httpx.Response(status, json={"status": True, "result": {}})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    return fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=http)


CASES = [
    (lambda c: c.agents.connect(kind="github", name="support", repository="acme/agent", subfolder="bot", entry="main.py"),
     "POST", "/simulate/agents/connect/", {"kind": "github", "name": "support", "repository": "acme/agent", "subfolder": "bot", "entry": "main.py"}, {}, 201),
    (lambda c: c.agents.scans.create(kind="archive", archive_artifact_id="art-1"),
     "POST", "/simulate/agents/scan/", {"kind": "archive", "archive_artifact_id": "art-1"}, {}, 202),
    (lambda c: c.agents.scans.get(SCAN), "GET", f"/simulate/agents/scan/{SCAN}/", None, {}, 200),
    (lambda c: c.agents.build_preflight(AGENT, version_id=VERSION), "GET", A + "build-preflight/", None, {"version_id": VERSION}, 200),
    (lambda c: c.agents.confirm_found_check(AGENT), "POST", A + "found-check/", {}, {}, 200),
    (lambda c: c.agents.versions.change(AGENT, kind="credentials", secret_values={"API_TOKEN": "t"}, remove_names=["OLD"]),
     "POST", A + "versions/change/", {"kind": "credentials", "secret_values": {"API_TOKEN": "t"}, "remove_names": ["OLD"]}, {}, 202),
    (lambda c: c.agents.versions.values(AGENT, VERSION), "GET", A + f"versions/{VERSION}/values/", None, {}, 200),
    (lambda c: c.agents.versions.retry(AGENT, VERSION), "POST", A + f"versions/{VERSION}/retry/", {}, {}, 202),
    (lambda c: c.agents.versions.discard(AGENT, VERSION), "POST", A + f"versions/{VERSION}/discard/", {}, {}, 200),
    (lambda c: c.agents.versions.set_production(AGENT, VERSION), "POST", A + f"versions/{VERSION}/production/", {}, {}, 200),
    (lambda c: c.simulation.environments.set_agent_policy(ENV, policy="pinned", version_id=VERSION),
     "POST", H + "agent-policy/", {"policy": "pinned", "version_id": VERSION}, {}, 200),
    (lambda c: c.simulation.environments.compare_runs(ENV, runs=f"{RUN},{CALL}", group_by="goal", page=2, page_size=50),
     "GET", H + "compare-runs/", None, {"runs": f"{RUN},{CALL}", "group_by": "goal", "page": "2", "page_size": "50"}, 200),
    (lambda c: c.simulation.environments.drafts.decide(ENV, expected_revisions={"suite": 3}, decisions=[{"remaining": True, "decision": "accepted"}]),
     "POST", H + "drafts/review/decisions/", {"expected_revisions": {"suite": 3}, "decisions": [{"remaining": True, "decision": "accepted"}]}, {}, 200),
    (lambda c: c.simulation.environments.drafts.discard(ENV, "suite"), "DELETE", H + "drafts/suite/", None, {}, 204),
    (lambda c: c.simulation.environments.versions.discard_agent(ENV, VERSION), "POST", H + f"versions/agent/{VERSION}/discard/", {}, {}, 200),
    (lambda c: c.simulation.environments.versions.lock_preview(ENV), "GET", H + "versions/lock-preview/", None, {}, 200),
    (lambda c: c.simulation.environments.versions.lock(ENV, environment_version_id="ev1", suite_version_id="sv1"),
     "POST", H + "versions/lock/", {"environment_version_id": "ev1", "suite_version_id": "sv1"}, {}, 200),
    (lambda c: c.simulation.environments.versions.unlock(ENV, locked_version_id="lv1"),
     "POST", H + "versions/unlock/", {"locked_version_id": "lv1"}, {}, 200),
    (lambda c: c.simulation.environments.scenarios.starting_records(ENV, "refund-flow"),
     "GET", H + "scenarios/refund-flow/starting-records/", None, {}, 200),
    (lambda c: c.simulation.environments.scenarios.rework_starting_record(ENV, "refund-flow", path=["customer"], table="customers", key="c-2"),
     "POST", H + "scenarios/refund-flow/starting-records/rework/", {"path": ["customer"], "table": "customers", "key": "c-2"}, {}, 202),
    (lambda c: c.simulation.jobs.scenarios.coverage(ENV), "GET", f"/simulate/api/harness-jobs/{ENV}/scenarios/coverage/", None, {}, 200),
    (lambda c: c.simulation.executions.run_analytics(RUN), "GET", V3 + "analytics/", None, {}, 200),
    (lambda c: c.simulation.executions.reliability(RUN), "GET", V3 + "reliability/", None, {}, 200),
    (lambda c: c.simulation.executions.trial_routes(RUN, scenario_key="refund-flow", tool_calls=True, compare="3,1"),
     "GET", V3 + "trial-routes/", None, {"scenario_key": "refund-flow", "tool_calls": "true", "compare": "3,1"}, 200),
    (lambda c: c.simulation.executions.call_traces(RUN, call_execution_id=CALL), "GET", V3 + "traces/", None, {"call_execution_id": CALL}, 200),
]


@pytest.mark.parametrize("call,method,path,body,query,status", CASES)
def test_each_operation_sends_its_method_path_query_and_body(call, method, path, body, query, status):
    sent: list[httpx.Request] = []
    call(_client(sent, status))
    request = sent[0]
    assert (request.method, request.url.path) == (method, path)
    assert dict(request.url.params) == query
    if body is None:
        assert request.content in (b"", b"{}")
    else:
        assert json.loads(request.content or b"{}") == body


MCP_TOOLS = {
    "connect_agent": "agents.connect",
    "scan_agent_source": "agents.scans.create",
    "get_agent_scan": "agents.scans.get",
    "get_build_preflight": "agents.build_preflight",
    "confirm_agent_found_check": "agents.confirm_found_check",
    "change_agent_version": "agents.versions.change",
    "get_agent_version_values": "agents.versions.values",
    "retry_agent_version": "agents.versions.retry",
    "discard_agent_version": "agents.versions.discard",
    "set_production_version": "agents.versions.set_production",
    "set_environment_agent_policy": "simulation.environments.set_agent_policy",
    "compare_environment_runs": "simulation.environments.compare_runs",
    "decide_environment_draft_changes": "simulation.environments.drafts.decide",
    "discard_environment_draft": "simulation.environments.drafts.discard",
    "discard_environment_agent_version": "simulation.environments.versions.discard_agent",
    "preview_environment_lock": "simulation.environments.versions.lock_preview",
    "lock_environment_versions": "simulation.environments.versions.lock",
    "unlock_environment_version": "simulation.environments.versions.unlock",
    "get_scenario_starting_records": "simulation.environments.scenarios.starting_records",
    "rework_scenario_starting_record": "simulation.environments.scenarios.rework_starting_record",
    "get_scenario_coverage": "simulation.jobs.scenarios.coverage",
    "get_run_analytics": "simulation.executions.run_analytics",
    "get_run_reliability": "simulation.executions.reliability",
    "get_run_trial_routes": "simulation.executions.trial_routes",
    "get_run_call_traces": "simulation.executions.call_traces",
}
DESTRUCTIVE = {"discard_agent_version", "discard_environment_draft", "discard_environment_agent_version"}


def test_each_operation_names_its_mcp_tool_and_access():
    catalog = yaml.safe_load((Path(__file__).resolve().parents[3] / "sdkgen/catalog/operations.yaml").read_text())
    mapped = {e["surfaces"]["mcp"]["name"]: e for e in catalog["operations"] if isinstance(e["surfaces"].get("mcp"), dict)}
    assert len(MCP_TOOLS) == len(CASES) == 25
    for tool, op_id in MCP_TOOLS.items():
        entry = mapped[tool]
        assert entry["id"] == op_id and entry["surfaces"]["mcp"]["group"] == "simulation"
        access = entry["surfaces"]["mcp"]["access"]
        expected = "destructive" if tool in DESTRUCTIVE else "read" if entry["operation"]["method"] == "GET" else "write"
        assert access == expected, tool
        assert "pagination" not in entry, tool


def test_compare_runs_returns_the_whole_page_with_its_header():
    def handler(request: httpx.Request) -> httpx.Response:
        page = {"baseline_execution_id": RUN, "runs": [{"id": RUN}], "page": 1, "page_size": 50, "total_pages": 3, "rows": [{"scenario_key": "refund-flow"}]}
        return httpx.Response(200, json={"status": True, "result": page})

    client = fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    page = client.simulation.environments.compare_runs(ENV, runs=RUN)
    assert page.baseline_execution_id == RUN and page.total_pages == 3 and len(page.rows) == 1


def test_a_builder_job_sends_an_idempotency_key_given_or_new():
    sent: list[httpx.Request] = []
    client = _client(sent)
    source = {"kind": "archive", "archive_artifact_id": "art-1"}
    client.simulation.jobs.create(agent={"kind": "existing"}, artifacts={"level": "standard"}, source=source, idempotency_key="job-1")
    client.simulation.jobs.create(agent={"kind": "existing"}, artifacts={"level": "standard"}, source=source)
    client.simulation.jobs.create(agent={"kind": "existing"}, artifacts={"level": "standard"}, source=source,
                                  options=fp.RequestOptions(headers={"Idempotency-Key": "from-options"}))
    keys = [request.headers.get("idempotency-key") for request in sent]
    assert keys[0] == "job-1" and keys[1] and keys[1] not in ("job-1", "from-options") and keys[2] == "from-options"
    assert all("idempotency_key" not in json.loads(request.content) for request in sent)


def test_a_builder_job_uses_the_options_idempotency_key():
    # RequestOptions(idempotency_key=...) is the same key: it must be sent, not a second one beside it.
    sent: list[httpx.Request] = []
    client = _client(sent)
    client.simulation.jobs.create(agent={"kind": "existing"}, artifacts={"level": "standard"},
                                  options=fp.RequestOptions(idempotency_key="opt-1"))
    assert [request.headers.get("idempotency-key") for request in sent] == ["opt-1"]


def test_async_runs_and_builder_jobs_send_an_idempotency_key_given_or_new():
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(202 if request.url.path.endswith("/run/") else 200, json={"status": True, "result": {}})

    async def go():
        client = fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        await client.simulation.environments.run(ENV, scenario_ids=["refund-flow"], idempotency_key="run-1")
        await client.simulation.environments.run(ENV, scenario_ids=["refund-flow"])
        await client.simulation.jobs.create(agent={"kind": "existing"}, artifacts={"level": "standard"}, idempotency_key="job-1")
        await client.simulation.jobs.create(agent={"kind": "existing"}, artifacts={"level": "standard"})

    asyncio.run(go())
    keys = [request.headers.get("idempotency-key") for request in sent]
    assert keys[0] == "run-1" and keys[2] == "job-1"
    assert keys[1] and keys[3] and len(set(keys)) == 4


# The product dropped these MCP tools, but their routes still exist; the SDK keeps each
# method on its route as an SDK-only operation.
KEPT_SDK_ONLY = {
    "simulation.scenarios.list": ("GET", "/simulate/scenarios/"),
    "simulation.scenarios.get": ("GET", "/simulate/scenarios/{scenario_id}/"),
    "simulation.scenarios.create": ("POST", "/simulate/scenarios/create/"),
    "simulation.scenarios.update": ("PUT", "/simulate/scenarios/{scenario_id}/edit/"),
    "simulation.tests.list": ("GET", "/simulate/run-tests/"),
    "simulation.tests.get": ("GET", "/simulate/run-tests/{run_test_id}/"),
    "simulation.tests.create": ("POST", "/simulate/run-tests/create/"),
    "simulation.tests.run": ("POST", "/simulate/run-tests/{run_test_id}/execute/"),
    "simulation.executions.get": ("GET", "/simulate/test-executions/{test_execution_id}/"),
    "simulation.executions.analytics": ("GET", "/simulate/test-executions/{test_execution_id}/analytics/"),
    "agents.versions.create": ("POST", "/simulate/agent-definitions/{agent_id}/versions/create/"),
}


def test_methods_whose_mcp_tool_was_retired_keep_their_routes():
    from fi.platform import _operations

    catalog = yaml.safe_load((Path(__file__).resolve().parents[3] / "sdkgen/catalog/operations.yaml").read_text())
    entries = {e["id"]: e for e in catalog["operations"]}
    generated = {op.id: op for op in vars(_operations).values() if isinstance(op, _operations.Operation)}
    for op_id, (method, route) in KEPT_SDK_ONLY.items():
        entry = entries[op_id]
        assert (entry["operation"]["method"], entry["operation"]["path"]) == (method, route), op_id
        assert entry["surfaces"].get("sdk") is not None and entry["surfaces"].get("mcp") is False, op_id
        assert (generated[op_id].method, generated[op_id].path) == (method, route), op_id
