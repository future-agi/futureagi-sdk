"""Approvals can be read and decided from what the client returns, on a console and on an agent server."""

from __future__ import annotations

from typing import Any, Dict

import httpx

from fi.fleet import FleetApproval, FleetAuthError, FleetEvent, FleetRun

from tests._fleet_calls import body, on_both

REQUEST: Dict[str, Any] = {
    "id": "appr_1",
    "conversationId": "conv_1",
    "title": "Approve command: shell ls",
    "requestedAt": "2026-12-30T10:00:00Z",
    "review": {"tool": "shell", "arguments": {"command": "ls"}},
}
WAITING: Dict[str, Any] = {
    "approval": REQUEST,
    "conversationId": "conv_1",
    "taskId": "task_1",
    "runId": "task_1",
    "agentId": "triage",
    "status": "waiting_approval",
    "allowed": ["approve", "deny"],
}
RECORD: Dict[str, Any] = {
    "id": "run_1:tool:call_1",
    "runId": "run_1",
    "title": "Run cancel_order",
    "subject": {"tool": "cancel_order", "arguments": {"orderId": "A-1"}},
    "status": "pending",
    "allowed": ["approve", "deny", "edit"],
    "times": {"requestedAt": "2026-12-30T10:00:00Z", "expiresAt": "2026-12-31T10:00:00Z"},
}


def test_console_approval_is_listed_and_decided() -> None:
    def answer(request: httpx.Request) -> Any:
        if request.method == "GET":
            return 200, {"approvals": [WAITING]}
        return 200, {"approvalId": "appr_1", "decision": body(request)["decision"], "at": "2026-12-30T10:01:00Z"}

    found, _ = on_both("approvals", answer)
    approval = found[0]
    assert (approval.id, approval.tool, approval.arguments) == ("appr_1", "shell", {"command": "ls"})
    assert approval.summary == "Approve command: shell ls"
    assert approval.created_at == "2026-12-30T10:00:00Z"
    assert approval.run_id == approval.conversation_id == "conv_1"
    assert approval.approval == REQUEST

    decided, sent = on_both("approve", answer, approval.id, arguments={"command": "pwd"}, reason="checked")
    assert decided.decision == "approve"
    assert sent[0].url.path == "/workspace/approvals/appr_1"
    assert body(sent[0]) == {"decision": "approve", "reason": "checked", "arguments": {"command": "pwd"}}
    _, sent = on_both("reject", answer, approval.id, reason="no")
    assert body(sent[0]) == {"decision": "deny", "reason": "no"}


def test_agent_server_approval_is_listed_and_decided() -> None:
    def answer(request: httpx.Request) -> Any:
        if request.method == "GET":
            return 200, {"approvals": [RECORD], "pending": 1}
        resolution = {"decision": "edit", "reason": "checked", "actor": {"kind": "user", "display": "Ada"}}
        times = {**RECORD["times"], "decidedAt": "2026-12-30T10:01:00Z"}
        return 202, {"approval": {**RECORD, "status": "resolved", "resolution": resolution, "times": times}}

    found, _ = on_both("approvals", answer, mode="studio")
    approval = found[0]
    assert (approval.tool, approval.arguments) == ("cancel_order", {"orderId": "A-1"})
    assert (approval.summary, approval.expires_at) == ("Run cancel_order", "2026-12-31T10:00:00Z")

    decided, sent = on_both(
        "approve", answer, approval.id, arguments={"orderId": "B-2"}, reason="checked", mode="studio"
    )
    assert body(sent[0]) == {"decision": "edit", "edits": {"orderId": "B-2"}, "reason": "checked"}
    # The answer comes when the decision is taken, not when the run has ended.
    assert sent[0].headers["prefer"] == "respond-async"
    assert (decided.decision, decided.reason, decided.at) == ("edit", "checked", "2026-12-30T10:01:00Z")
    assert decided.decided_by["display"] == "Ada"


def test_approved_and_denied_are_told_apart_on_every_page() -> None:
    def console(request: httpx.Request) -> Any:
        assert request.url.params["state"] == "decided"
        if "cursor" not in request.url.params:
            return 200, {"approvals": [{**WAITING, "decision": "deny"}], "nextCursor": "c2"}
        return 200, {"approvals": [{**WAITING, "decision": "approve"}, {**WAITING, "decision": "deny"}]}

    approved, sent = on_both("approvals", console, status="approved")
    assert [a.decision for a in approved] == ["approve"]
    assert len(sent) == 2
    denied, _ = on_both("approvals", console, status="denied")
    assert [a.decision for a in denied] == ["deny", "deny"]
    one, sent = on_both("approvals", console, status="denied", limit=1)
    assert (len(one), len(sent)) == (1, 1)

    def studio(request: httpx.Request) -> Any:
        assert request.url.params["status"] == "resolved"
        if "cursor" not in request.url.params:
            return 200, {"approvals": [{**RECORD, "resolution": {"decision": "edit"}}], "next": "c2"}
        return 200, {"approvals": [{**RECORD, "resolution": {"decision": "deny"}}]}

    approved, _ = on_both("approvals", studio, status="approved", mode="studio")
    assert [a.decision for a in approved] == ["edit"]


def test_a_refused_decision_keeps_the_words_of_the_server() -> None:
    refusal = {"error": {"code": "session_required", "message": "A person has to decide this."}}
    error, _ = on_both("approve", lambda request: (403, refusal), "appr_1")
    assert isinstance(error, FleetAuthError)
    assert (error.code, error.message) == ("session_required", "A person has to decide this.")


def test_a_waiting_run_and_its_event_name_the_approval() -> None:
    def answer(request: httpx.Request) -> Any:
        conversation = {"id": "conv_1", "agentId": "triage", "status": "waiting_approval"}
        return 200, {"conversation": conversation, "messages": [], "pendingApproval": REQUEST}

    run, _ = on_both("get_run", answer, "conv_1")
    assert isinstance(run, FleetRun)
    assert isinstance(run.pending_approval, FleetApproval)
    assert (run.pending_approval.id, run.pending_approval.tool) == ("appr_1", "shell")
    assert FleetEvent.model_validate({"type": "approval_request", "approval": REQUEST}).approval_id == "appr_1"
