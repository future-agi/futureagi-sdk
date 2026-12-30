"""Comprehensive tests for the Future AGI Fleet SDK (``fi.fleet``).

Covers both sync ``FleetClient`` and async ``AsyncFleetClient`` against a real
local loopback HTTP + chunked SSE server as well as ``httpx.MockTransport`` for
deterministic retry, surface routing, studio/workspace mode, and error tests.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest

import fi
from fi.fleet import (
    REDACTED,
    AsyncFleetClient,
    FleetAgent,
    FleetApproval,
    FleetApprovalDecision,
    FleetAuthError,
    FleetBudgetCap,
    FleetBudgetExceededError,
    FleetBudgetSnapshot,
    FleetClient,
    FleetConflictError,
    FleetControlResult,
    FleetError,
    FleetEvent,
    FleetForkResult,
    FleetLogEntry,
    FleetNotFoundError,
    FleetRateLimitError,
    FleetRun,
    FleetSchedule,
    FleetServerError,
    FleetTrigger,
    FleetTriggerReceipt,
    FleetValidationError,
    mask_secrets,
    sign_trigger_payload,
)


def _synth_token(prefix: str, tail_len: int = 24) -> str:
    """Build synthetic credential-shaped strings at runtime for masking tests."""
    return prefix + ("a1b2c3d4" * ((tail_len // 8) + 1))[:tail_len]


def _verify_signed_webhook(
    *,
    secret_hex: str,
    trigger_id: str,
    event_id: str,
    timestamp: str,
    raw_body: bytes,
    signature: str,
) -> bool:
    digest = hashlib.sha256(raw_body).hexdigest()
    mac = hmac.new(bytes.fromhex(secret_hex), digestmod=hashlib.sha256)
    for field in ("signed-webhook-v1", timestamp, trigger_id, event_id, digest):
        encoded = field.encode("utf-8")
        mac.update(struct.pack(">I", len(encoded)))
        mac.update(encoded)
    return hmac.compare_digest(signature, mac.hexdigest())


class _FakeConsoleState:
    """Stateful in-memory Omega Console server backing the real HTTP/SSE test server."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.expected_bearer = "console-test-token-value"
        self.agents: Dict[str, Dict[str, Any]] = {
            "archived-bot": {
                "name": "archived-bot",
                "id": "archived-bot",
                "status": "archived",
                "archived": True,
                "version": 1,
                "extraServerField": "keep-me",
            }
        }
        self.workforce_agents: Dict[str, Dict[str, Any]] = {}
        self.runs: Dict[str, Dict[str, Any]] = {}
        self.run_polls: Dict[str, int] = {}
        self.approvals: Dict[str, Dict[str, Any]] = {
            "appr_1": {
                "id": "appr_1",
                "conversationId": "run_seed",
                "status": "pending",
                "tool": "shell.exec",
                "arguments": {"cmd": "echo hi"},
                "allowed": ["approve", "deny"],
            },
            "appr_2": {
                "id": "appr_2",
                "conversationId": "run_seed",
                "status": "pending",
                "tool": "deploy.prod",
                "arguments": {"env": "prod"},
                "allowed": ["approve", "deny"],
            },
        }
        self.triggers: Dict[str, Dict[str, Any]] = {}
        self.trigger_secrets: Dict[str, str] = {}
        self.trigger_receipts: Dict[str, List[Dict[str, Any]]] = {}
        self.schedules: Dict[str, Dict[str, Any]] = {}
        self.budget_revision = "rev_1"
        self.budget_limit = 5_000_000
        self.requests: List[Tuple[str, str, Dict[str, str]]] = []
        self._counter = 0

    def next_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}_{self._counter}"


def _make_handler(state: _FakeConsoleState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, body: Any) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.send_header("X-Omega-Request-Id", "req_0123456789abcdef0123456789abcdef")
            self.end_headers()
            self.wfile.write(raw)
            self.close_connection = True

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or "0")
            return self.rfile.read(length) if length > 0 else b""

        def _require_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            if auth != f"Bearer {state.expected_bearer}":
                self._send_json(
                    401,
                    {
                        "error": {
                            "code": "unauthenticated",
                            "message": f"Invalid auth header: {auth}",
                        }
                    },
                )
                return False
            return True

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            raw_body = self._read_body()
            headers_lower = {k.lower(): v for k, v in self.headers.items()}
            with state.lock:
                state.requests.append((method, self.path, headers_lower))

            segs = [unquote(s) for s in path.split("/") if s]

            # Public signature-only trigger ingress: POST /workspace/triggers/:id/events
            if (
                method == "POST"
                and len(segs) == 4
                and segs[0] == "workspace"
                and segs[1] == "triggers"
                and segs[3] == "events"
            ):
                trig_id = segs[2]
                sig = headers_lower.get("x-omega-trigger-signature", "")
                event_id = headers_lower.get("x-omega-event-id", "")
                ts = headers_lower.get("x-omega-timestamp", "")
                with state.lock:
                    secret_hex = state.trigger_secrets.get(trig_id)
                if not secret_hex:
                    self._send_json(
                        404, {"error": {"code": "not_found", "message": "Trigger not found."}}
                    )
                    return
                if not _verify_signed_webhook(
                    secret_hex=secret_hex,
                    trigger_id=trig_id,
                    event_id=event_id,
                    timestamp=ts,
                    raw_body=raw_body,
                    signature=sig,
                ):
                    self._send_json(
                        401,
                        {
                            "error": {
                                "code": "invalid_signature",
                                "message": f"Signature refused for signature={sig}",
                            }
                        },
                    )
                    return
                with state.lock:
                    receipt = {
                        "id": state.next_id("rcpt"),
                        "at": "2026-12-03T00:00:00Z",
                        "status": "run_started",
                        "stages": ["received", "verified", "run_started"],
                        "secret": "current",
                        "runId": state.next_id("run"),
                        "conversationId": state.next_id("conv"),
                        "hadAuthorizationHeader": "authorization" in headers_lower,
                    }
                    state.trigger_receipts.setdefault(trig_id, []).append(receipt)
                self._send_json(201, {"receipt": receipt})
                return

            if not self._require_auth():
                return

            body_json: Any = {}
            if raw_body:
                try:
                    body_json = json.loads(raw_body.decode("utf-8"))
                except ValueError:
                    body_json = {}

            # --- /os/agents ---
            if segs == ["os", "agents"]:
                if method == "GET":
                    inc = qs.get("includeArchived", ["false"])[0] == "true"
                    with state.lock:
                        items = [
                            a
                            for a in state.agents.values()
                            if inc or not a.get("archived")
                        ]
                    self._send_json(200, {"agents": items})
                    return
                if method == "POST":
                    md = body_json.get("markdown", "")
                    name = "unnamed"
                    for line in md.splitlines():
                        if line.startswith("name:"):
                            name = line.split(":", 1)[1].strip()
                            break
                    with state.lock:
                        if name in state.agents:
                            self._send_json(
                                409,
                                {"error": {"code": "agent_exists", "message": "Exists"}},
                            )
                            return
                        agent = {
                            "name": name,
                            "id": name,
                            "status": "registered",
                            "version": 1,
                            "markdown": md,
                            "additiveMarker": "console-v1",
                        }
                        state.agents[name] = agent
                    self._send_json(201, {"agent": agent, "markdown": md})
                    return

            if len(segs) == 3 and segs[:2] == ["os", "agents"]:
                name = segs[2]
                if method == "GET":
                    with state.lock:
                        agent = state.agents.get(name)
                    if not agent:
                        self._send_json(
                            404,
                            {"error": {"code": "not_found", "message": "Agent not found"}},
                        )
                        return
                    self._send_json(200, {"agent": agent})
                    return
                if method == "DELETE":
                    with state.lock:
                        removed = state.agents.pop(name, None)
                    if not removed:
                        self._send_json(
                            404,
                            {"error": {"code": "not_found", "message": "Agent not found"}},
                        )
                        return
                    self._send_json(200, {"deleted": True, "name": name})
                    return

            if len(segs) == 4 and segs[:2] == ["os", "agents"]:
                name, action = segs[2], segs[3]
                if action in ("deploy", "pause", "resume") and method == "POST":
                    with state.lock:
                        agent = state.agents.get(name)
                        if not agent:
                            self._send_json(
                                404,
                                {"error": {"code": "not_found", "message": "Agent not found"}},
                            )
                            return
                        if action == "deploy":
                            agent["status"] = "deployed"
                            agent["deployedVersion"] = agent.get("version", 1)
                            self._send_json(200, {"agent": agent})
                            return
                        if action == "pause":
                            agent["status"] = "paused"
                            self._send_json(
                                200,
                                {
                                    "ok": True,
                                    "action": "pause",
                                    "status": "paused",
                                    "reason": body_json.get("reason"),
                                    "agent": agent,
                                },
                            )
                            return
                        if action == "resume":
                            agent["status"] = "deployed"
                            self._send_json(
                                200,
                                {
                                    "ok": True,
                                    "action": "resume",
                                    "status": "deployed",
                                    "reason": body_json.get("reason"),
                                    "agent": agent,
                                },
                            )
                            return
                if action == "runs":
                    if method == "POST":
                        with state.lock:
                            if name not in state.agents:
                                self._send_json(
                                    404,
                                    {
                                        "schemaVersion": "omega-workspace/v1",
                                        "error": {
                                            "code": "agent_not_found",
                                            "message": "Agent not found",
                                        },
                                    },
                                )
                                return
                            run_id = state.next_id("run")
                            run = {
                                "id": run_id,
                                "agentId": name,
                                "status": "active",
                                "title": body_json.get("title") or "Untitled",
                                "input": body_json.get("input"),
                                "metadata": body_json.get("metadata") or {},
                                "idempotencyKey": headers_lower.get("idempotency-key"),
                            }
                            state.runs[run_id] = run
                            state.run_polls[run_id] = 0
                        self._send_json(201, {"run": run})
                        return
                    if method == "GET":
                        status_filter = qs.get("status", [None])[0]
                        limit = qs.get("limit", [None])[0]
                        with state.lock:
                            items = [
                                r
                                for r in state.runs.values()
                                if r.get("agentId") == name
                                and (status_filter is None or r.get("status") == status_filter)
                            ]
                        if limit is not None:
                            items = items[: int(limit)]
                        self._send_json(200, {"runs": items})
                        return

            if len(segs) == 5 and segs[:2] == ["os", "agents"] and segs[3] == "runs":
                name, run_id = segs[2], segs[4]
                if method == "GET":
                    with state.lock:
                        run = state.runs.get(run_id)
                        if not run:
                            self._send_json(
                                404,
                                {"error": {"code": "not_found", "message": "Run not found"}},
                            )
                            return
                        state.run_polls[run_id] = state.run_polls.get(run_id, 0) + 1
                        if state.run_polls[run_id] >= 1 and run["status"] == "active":
                            run["status"] = "done"
                            run["output"] = f"echo:{run.get('input')}"
                            run["spend"] = {"tokens": 128, "costUsd": 0.0012}
                        snapshot = dict(run)
                    self._send_json(200, {"run": snapshot})
                    return

            # Real chunked SSE stream:
            # GET /os/agents/:name/runs/:id/events OR GET /workspace/conversations/:id/events
            is_os_events = (
                method == "GET"
                and len(segs) == 6
                and segs[:2] == ["os", "agents"]
                and segs[3] == "runs"
                and segs[5] == "events"
            )
            is_ws_events = (
                method == "GET"
                and len(segs) == 4
                and segs[:2] == ["workspace", "conversations"]
                and segs[3] == "events"
            )
            if is_os_events or is_ws_events:
                run_id = segs[4] if is_os_events else segs[2]
                last_ev = headers_lower.get("last-event-id")
                start_seq = int(last_ev) if (last_ev and last_ev.isdigit()) else 0
                frames = [
                    (1, "status", {"type": "status", "status": "active", "runId": run_id}),
                    (
                        2,
                        "message_delta",
                        {
                            "type": "message_delta",
                            "messageId": "msg_1",
                            "role": "agent",
                            "delta": "Hello ",
                        },
                    ),
                    (
                        3,
                        "message_delta",
                        {
                            "type": "message_delta",
                            "messageId": "msg_1",
                            "role": "agent",
                            "delta": "Fleet!",
                        },
                    ),
                    (4, "cost", {"type": "cost", "costUsd": 0.002, "tokens": 64}),
                    (5, "done", {"type": "done"}),
                ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                for seq, ev_type, payload in frames:
                    if seq <= start_seq:
                        continue
                    chunk = (
                        f"id: {seq}\n"
                        f"event: {ev_type}\n"
                        f"data: {json.dumps(payload)}\n\n"
                    ).encode("utf-8")
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    time.sleep(0.005)
                self.close_connection = True
                return

            # --- /workspace/workforce ---
            if segs == ["workspace", "workforce"] and method == "GET":
                with state.lock:
                    items = list(state.workforce_agents.values())
                self._send_json(200, {"agents": items})
                return

            if segs == ["workspace", "workforce", "agents"] and method == "POST":
                with state.lock:
                    agent_id = state.next_id("wf_agent")
                    agent = {
                        "id": agent_id,
                        "name": body_json["name"],
                        "role": body_json.get("role"),
                        "purpose": body_json.get("purpose"),
                        "responsibilities": body_json.get("responsibilities", []),
                        "modelId": body_json.get("modelId"),
                        "workMode": body_json.get("workMode", "on_demand"),
                        "status": "idle",
                        "version": 1,
                    }
                    state.workforce_agents[agent_id] = agent
                self._send_json(201, {"schemaVersion": "omega-workforce/v1", "agent": agent})
                return

            if len(segs) == 4 and segs[:3] == ["workspace", "workforce", "agents"]:
                agent_id = segs[3]
                if method == "GET":
                    with state.lock:
                        agent = state.workforce_agents.get(agent_id)
                    if not agent:
                        self._send_json(
                            404,
                            {
                                "schemaVersion": "omega-workspace/v1",
                                "error": {"code": "not_found", "message": "Not found"},
                            },
                        )
                        return
                    self._send_json(200, {"agent": agent})
                    return
                if method == "DELETE":
                    with state.lock:
                        removed = state.workforce_agents.pop(agent_id, None)
                    if not removed:
                        self._send_json(
                            404,
                            {"error": {"code": "not_found", "message": "Not found"}},
                        )
                        return
                    self._send_json(200, {"deleted": True, "id": agent_id})
                    return

            if (
                len(segs) == 5
                and segs[:3] == ["workspace", "workforce", "agents"]
                and segs[4] == "control"
                and method == "POST"
            ):
                agent_id = segs[3]
                action = body_json.get("action")
                with state.lock:
                    agent = state.workforce_agents.get(agent_id)
                    if not agent:
                        self._send_json(
                            404,
                            {"error": {"code": "not_found", "message": "Not found"}},
                        )
                        return
                    agent["status"] = "working" if action == "start" else "paused"
                    snap = dict(agent)
                self._send_json(200, {"agent": snap, "action": action, "ok": True})
                return

            # --- /workspace/conversations ---
            if segs == ["workspace", "conversations"]:
                if method == "GET":
                    agent_filter = qs.get("agentId", [None])[0]
                    status_filter = qs.get("status", [None])[0]
                    limit = qs.get("limit", [None])[0]
                    with state.lock:
                        items = [
                            r
                            for r in state.runs.values()
                            if (agent_filter is None or r.get("agentId") == agent_filter)
                            and (status_filter is None or r.get("status") == status_filter)
                        ]
                    if limit is not None:
                        items = items[: int(limit)]
                    self._send_json(200, {"conversations": items})
                    return
                if method == "POST":
                    with state.lock:
                        run_id = state.next_id("conv")
                        run = {
                            "id": run_id,
                            "conversationId": run_id,
                            "agentId": body_json.get("agentId"),
                            "status": "done",
                            "title": body_json.get("title") or "Conv",
                            "input": body_json.get("input"),
                            "output": f"ws:{body_json.get('input')}",
                            "metadata": body_json.get("metadata") or {},
                        }
                        state.runs[run_id] = run
                    self._send_json(201, {"conversation": run})
                    return

            if len(segs) == 3 and segs[:2] == ["workspace", "conversations"] and method == "GET":
                run_id = segs[2]
                with state.lock:
                    run = state.runs.get(run_id)
                if not run:
                    self._send_json(
                        404, {"error": {"code": "not_found", "message": "Not found"}}
                    )
                    return
                self._send_json(200, {"conversation": run})
                return

            if len(segs) == 4 and segs[:2] == ["workspace", "conversations"]:
                run_id, action = segs[2], segs[3]
                if action == "transcript" and method == "GET":
                    entries = [
                        {
                            "id": "m1",
                            "seq": 1,
                            "role": "user",
                            "content": "Start audit",
                            "createdAt": "2026-12-03T00:00:01Z",
                        },
                        {
                            "id": "m2",
                            "seq": 2,
                            "role": "assistant",
                            "content": "Running step 1",
                            "createdAt": "2026-12-03T00:00:02Z",
                        },
                        {
                            "id": "m3",
                            "seq": 3,
                            "role": "assistant",
                            "content": "Audit complete",
                            "createdAt": "2026-12-03T00:00:03Z",
                        },
                    ]
                    self._send_json(200, {"transcript": entries})
                    return
                if action == "fork" and method == "POST":
                    with state.lock:
                        new_id = state.next_id("fork")
                    self._send_json(
                        201,
                        {
                            "id": new_id,
                            "conversationId": new_id,
                            "sourceConversationId": run_id,
                            "upToMessageId": body_json.get("upToMessageId"),
                            "step": body_json.get("step"),
                            "status": "active",
                            "idempotencyKeyEcho": headers_lower.get("idempotency-key"),
                        },
                    )
                    return
                if action in ("pause", "resume") and method == "POST":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "action": action,
                            "conversationId": run_id,
                            "status": "paused" if action == "pause" else "active",
                            "reason": body_json.get("reason"),
                        },
                    )
                    return

            # --- /workspace/approvals ---
            if segs == ["workspace", "approvals"] and method == "GET":
                conv_id = qs.get("conversationId", [None])[0]
                st = qs.get("state", ["pending"])[0]
                with state.lock:
                    items = [
                        a
                        for a in state.approvals.values()
                        if (conv_id is None or a.get("conversationId") == conv_id)
                        and (
                            (st == "pending" and a.get("status") == "pending")
                            or (st == "decided" and a.get("status") != "pending")
                        )
                    ]
                self._send_json(200, {"approvals": items})
                return

            if len(segs) == 3 and segs[:2] == ["workspace", "approvals"] and method == "POST":
                appr_id = segs[2]
                with state.lock:
                    appr = state.approvals.get(appr_id)
                    if not appr:
                        self._send_json(
                            404, {"error": {"code": "not_found", "message": "Not found"}}
                        )
                        return
                    decision = body_json.get("decision")
                    appr["status"] = "decided"
                    appr["decision"] = decision
                    appr["reason"] = body_json.get("reason")
                self._send_json(
                    200,
                    {
                        "schemaVersion": "omega-workspace/v1",
                        "approvalId": appr_id,
                        "decision": decision,
                        "reason": body_json.get("reason"),
                        "arguments": body_json.get("arguments"),
                        "at": "2026-12-03T00:01:00Z",
                        "duplicate": False,
                    },
                )
                return

            # --- /workspace/triggers ---
            if segs == ["workspace", "triggers"]:
                if method == "GET":
                    agent_filter = qs.get("agentId", [None])[0]
                    with state.lock:
                        items = [
                            t
                            for t in state.triggers.values()
                            if not agent_filter or t.get("agentId") == agent_filter
                        ]
                    self._send_json(200, {"triggers": items})
                    return
                if method == "POST":
                    with state.lock:
                        trig_id = state.next_id("trig")
                        secret_hex = hashlib.sha256(trig_id.encode("utf-8")).hexdigest()
                        trig = {
                            "id": trig_id,
                            "agentId": body_json["agentId"],
                            "protocol": "signed-webhook-v1",
                            "version": 1,
                            "createdAt": "2026-12-03T00:00:00Z",
                            "hasSecret": True,
                        }
                        state.triggers[trig_id] = trig
                        state.trigger_secrets[trig_id] = secret_hex
                    self._send_json(201, {"trigger": trig, "secret": secret_hex})
                    return

            if len(segs) == 3 and segs[:2] == ["workspace", "triggers"]:
                trig_id = segs[2]
                if method == "GET":
                    with state.lock:
                        trig = state.triggers.get(trig_id)
                    if not trig:
                        self._send_json(
                            404, {"error": {"code": "not_found", "message": "Not found"}}
                        )
                        return
                    self._send_json(200, {"trigger": trig})
                    return
                if method == "DELETE":
                    with state.lock:
                        removed = state.triggers.pop(trig_id, None)
                        state.trigger_secrets.pop(trig_id, None)
                    if not removed:
                        self._send_json(
                            404, {"error": {"code": "not_found", "message": "Not found"}}
                        )
                        return
                    self._send_json(200, {"deleted": True})
                    return

            if len(segs) == 4 and segs[:2] == ["workspace", "triggers"]:
                trig_id, sub = segs[2], segs[3]
                if sub == "receipts" and method == "GET":
                    with state.lock:
                        rcpts = list(state.trigger_receipts.get(trig_id, []))
                    self._send_json(200, {"receipts": rcpts})
                    return
                if sub == "rotate" and method == "POST":
                    with state.lock:
                        trig = state.triggers.get(trig_id)
                        if not trig:
                            self._send_json(
                                404,
                                {"error": {"code": "not_found", "message": "Not found"}},
                            )
                            return
                        trig["version"] += 1
                        new_secret = hashlib.sha256(
                            f"{trig_id}:{trig['version']}".encode("utf-8")
                        ).hexdigest()
                        state.trigger_secrets[trig_id] = new_secret
                        grace = body_json.get("previousSecretGraceSeconds", 3600)
                        valid_until = "2026-12-03T01:00:00Z" if grace else None
                        snap = dict(trig)
                    self._send_json(
                        200,
                        {
                            "trigger": snap,
                            "secret": new_secret,
                            "previousSecretValidUntil": valid_until,
                        },
                    )
                    return
                if sub == "previous-secret" and method == "DELETE":
                    with state.lock:
                        trig = state.triggers.get(trig_id)
                        snap = dict(trig) if trig else None
                    if not snap:
                        self._send_json(
                            404, {"error": {"code": "not_found", "message": "Not found"}}
                        )
                        return
                    self._send_json(200, {"trigger": snap, "previousSecret": None})
                    return

            # --- /workspace/schedules ---
            if segs == ["workspace", "schedules"]:
                if method == "GET":
                    with state.lock:
                        items = list(state.schedules.values())
                    self._send_json(200, {"schedules": items})
                    return
                if method == "POST":
                    if not headers_lower.get("idempotency-key"):
                        self._send_json(
                            400,
                            {
                                "error": {
                                    "code": "validation",
                                    "message": "Schedule create requires an Idempotency-Key header.",
                                }
                            },
                        )
                        return
                    with state.lock:
                        sched_id = state.next_id("sched")
                        sched = {
                            "id": sched_id,
                            "prompt": body_json["prompt"],
                            "cadence": body_json["cadence"],
                            "title": body_json.get("title"),
                            "enabled": body_json.get("enabled", True),
                        }
                        state.schedules[sched_id] = sched
                    self._send_json(
                        201, {"schedule": sched, "duplicate": False}
                    )
                    return

            if len(segs) == 3 and segs[:2] == ["workspace", "schedules"]:
                sched_id = segs[2]
                if method == "GET":
                    with state.lock:
                        sched = state.schedules.get(sched_id)
                    if not sched:
                        self._send_json(
                            404, {"error": {"code": "not_found", "message": "Not found"}}
                        )
                        return
                    self._send_json(200, {"schedule": sched, "runs": [{"id": "srun_1"}]})
                    return
                if method == "PATCH":
                    with state.lock:
                        sched = state.schedules.get(sched_id)
                        if not sched:
                            self._send_json(
                                404,
                                {"error": {"code": "not_found", "message": "Not found"}},
                            )
                            return
                        sched.update(body_json)
                        snap = dict(sched)
                    self._send_json(200, {"schedule": snap})
                    return
                if method == "DELETE":
                    with state.lock:
                        removed = state.schedules.pop(sched_id, None)
                    if not removed:
                        self._send_json(
                            404, {"error": {"code": "not_found", "message": "Not found"}}
                        )
                        return
                    self._send_json(200, {"deleted": True, "id": sched_id})
                    return

            if (
                len(segs) == 4
                and segs[:2] == ["workspace", "schedules"]
                and segs[3] == "run"
                and method == "POST"
            ):
                sched_id = segs[2]
                with state.lock:
                    sched = state.schedules.get(sched_id)
                    if not sched:
                        self._send_json(
                            404, {"error": {"code": "not_found", "message": "Not found"}}
                        )
                        return
                    run_id = state.next_id("srun")
                    run = {"id": run_id, "status": "queued", "title": sched.get("title")}
                self._send_json(
                    202, {"schedule": sched, "run": run, "duplicate": False}
                )
                return

            # --- /workspace/cost-caps ---
            if segs == ["workspace", "cost-caps"]:
                if method == "GET":
                    agent_id = qs.get("agentId", [None])[0]
                    run_id = qs.get("runId", [None])[0]
                    with state.lock:
                        rev = state.budget_revision
                        limit_val = state.budget_limit
                    self._send_json(
                        200,
                        {
                            "subject": {"orgId": "org_1", "workspaceId": "ws_1"},
                            "selection": {"agentId": agent_id, "runId": run_id},
                            "source": {"kind": "mock", "asOf": "2026-12-03T00:00:00Z"},
                            "availability": "available",
                            "revision": rev,
                            "caps": [
                                {
                                    "capId": "cap_ws_daily",
                                    "scope": {"kind": "workspace"},
                                    "window": {
                                        "kind": "daily",
                                        "timezone": "UTC",
                                        "resetsAt": "2026-12-04T00:00:00Z",
                                    },
                                    "availability": "available",
                                    "unit": "usd_micros",
                                    "limit": limit_val,
                                    "policyRevision": rev,
                                    "editable": True,
                                    "constraints": {
                                        "maximum": 100_000_000,
                                        "canUnset": True,
                                    },
                                    "existingRuns": "next_admission",
                                }
                            ],
                            "propagation": {
                                "state": "applied",
                                "desiredRevision": rev,
                                "effectiveRevision": rev,
                                "checkedAt": "2026-12-03T00:00:00Z",
                            },
                        },
                    )
                    return
                if method == "PATCH":
                    if body_json.get("schema") != "omega-ee/cost-caps-patch/v1":
                        self._send_json(
                            400,
                            {
                                "error": {
                                    "code": "cost_caps_invalid_request",
                                    "message": "Missing cost-caps schema",
                                }
                            },
                        )
                        return
                    changes = body_json.get("changes", [])
                    with state.lock:
                        if body_json.get("expectedRevision") != state.budget_revision:
                            self._send_json(
                                409,
                                {
                                    "error": {
                                        "code": "cost_caps_conflict",
                                        "message": "Revision mismatch",
                                    }
                                },
                            )
                            return
                        state.budget_limit = changes[0]["limit"]
                        state.budget_revision = "rev_2"
                        rev = state.budget_revision
                        limit_val = state.budget_limit
                    self._send_json(
                        200,
                        {
                            "subject": {"orgId": "org_1", "workspaceId": "ws_1"},
                            "selection": body_json.get("selection"),
                            "source": {"kind": "mock", "asOf": "2026-12-03T00:00:05Z"},
                            "availability": "available",
                            "revision": rev,
                            "caps": [
                                {
                                    "capId": changes[0]["capId"],
                                    "availability": "available",
                                    "unit": "usd_micros",
                                    "limit": limit_val,
                                    "policyRevision": rev,
                                    "editable": True,
                                }
                            ],
                            "propagation": {
                                "state": "applied",
                                "desiredRevision": rev,
                                "effectiveRevision": rev,
                                "checkedAt": "2026-12-03T00:00:05Z",
                            },
                        },
                    )
                    return

            self._send_json(
                404, {"error": {"code": "not_found", "message": f"Unknown route {path}"}}
            )

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PATCH(self) -> None:
            self._dispatch("PATCH")

        def do_DELETE(self) -> None:
            self._dispatch("DELETE")

    return Handler


@pytest.fixture()
def console_server() -> Tuple[str, _FakeConsoleState]:
    state = _FakeConsoleState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


# ---------------------------------------------------------------------------
# 1. Full Sync E2E against real local HTTP/SSE server
# ---------------------------------------------------------------------------


def test_sync_full_lifecycle_real_http_and_sse(
    console_server: Tuple[str, _FakeConsoleState],
) -> None:
    base_url, state = console_server

    with FleetClient(
        url=base_url,
        api_key=state.expected_bearer,
        poll_interval=0.01,
        retry_base_delay=0.01,
    ) as client:
        assert client.fleet is client

        # List excludes archived by default; include_archived=True includes it.
        assert client.list() == []
        archived_list = client.list(include_archived=True)
        assert len(archived_list) == 1
        assert archived_list[0].id == "archived-bot"
        assert archived_list[0].extraServerField == "keep-me"  # type: ignore[attr-defined]

        # Create via markdown (/os/agents) & get & deploy.
        created = client.create(
            markdown="---\nname: triage-agent\n---\nTriage incoming issues.\n"
        )
        assert isinstance(created, FleetAgent)
        assert created.name == "triage-agent"
        assert created.id == "triage-agent"

        fetched = client.get("triage-agent")
        assert fetched.name == "triage-agent"

        deployed = client.deploy("triage-agent")
        assert deployed.status == "deployed"

        # Invoke (wait=True polls active -> done).
        run = client.invoke(
            "triage-agent",
            "Inspect build failure",
            title="CI Triage",
            metadata={"externalCorrelationId": "ci-99"},
            idempotency_key="idem-invoke-1",
        )
        assert isinstance(run, FleetRun)
        assert run.status == "done"
        assert run.is_terminal is True
        assert run.output == "echo:Inspect build failure"

        # Invoke async_run=True returns immediately without polling.
        bg_run = client.invoke("triage-agent", "Background task", async_run=True)
        assert bg_run.status == "active"

        # Invoke via workspace surface explicitly.
        ws_run = client.invoke(
            "triage-agent", "Workspace turn", surface="workspace", wait=True
        )
        assert ws_run.output == "ws:Workspace turn"

        # True incremental SSE streaming (both full stream & Last-Event-ID resume).
        events = list(client.stream("triage-agent", "Stream please"))
        assert [e.type for e in events] == [
            "status",
            "message_delta",
            "message_delta",
            "cost",
            "done",
        ]
        assert "".join(e.delta or "" for e in events if e.type == "message_delta") == "Hello Fleet!"
        assert events[3].cost_usd == pytest.approx(0.002)
        assert events[3].tokens == 64

        resumed_events = list(
            client.stream("triage-agent", "Resume stream", last_event_id=2)
        )
        assert [e.seq for e in resumed_events] == [3, 4, 5]

        # Runs listing, get_run, logs, fork, rewind.
        agent_runs = client.runs("triage-agent", limit=5)
        assert len(agent_runs) >= 3
        all_runs = client.runs(status="done")
        assert any(r.id == run.id for r in all_runs)

        fetched_run = client.get_run(run.id, agent="triage-agent")
        assert fetched_run.id == run.id

        log_entries = client.logs(run.id, since=1, limit=2)
        assert len(log_entries) == 2
        assert all(isinstance(entry, FleetLogEntry) for entry in log_entries)
        assert [entry.seq for entry in log_entries] == [2, 3]

        forked = client.fork(
            run.id, up_to_message_id="m2", idempotency_key="idem-fork-1"
        )
        assert isinstance(forked, FleetForkResult)
        assert forked.source_run_id == run.id
        assert forked.up_to_message_id == "m2"

        rewound = client.rewind(run.id, up_to_message_id="m1", idempotency_key="idem-rewind-1")
        assert isinstance(rewound, FleetForkResult)
        assert rewound.up_to_message_id == "m1"

        # Approvals: list, approve with edited arguments, reject with reason.
        pending = client.approvals(conversation_id="run_seed")
        assert [a.id for a in pending] == ["appr_1", "appr_2"]

        approved = client.approve(
            "appr_1",
            reason="safe command",
            arguments={"cmd": "echo safe"},
            idempotency_key="idem-appr-1",
        )
        assert isinstance(approved, FleetApprovalDecision)
        assert approved.approval_id == "appr_1"
        assert approved.decision == "approve"

        rejected = client.reject(
            "appr_2", reason="not during freeze", idempotency_key="idem-appr-2"
        )
        assert rejected.decision == "deny"
        assert rejected.reason == "not during freeze"

        decided = client.approvals(status="decided")
        assert len(decided) == 2

        # Pause & resume for both agent and run targets.
        paused_agent = client.pause("triage-agent", reason="maintenance")
        assert isinstance(paused_agent, FleetControlResult)
        assert paused_agent.status == "paused"
        resumed_agent = client.resume("triage-agent", reason="done")
        assert resumed_agent.status == "deployed"

        paused_run = client.pause(run.id, target_kind="run", reason="inspect")
        assert paused_run.status == "paused"
        resumed_run = client.resume(run.id, target_kind="run")
        assert resumed_run.status == "active"

        # Triggers: create, list, get, HMAC-SHA256 fire, bad sig -> 401, receipts, rotate, delete.
        trig = client.triggers.create("triage-agent")
        assert isinstance(trig, FleetTrigger)
        assert trig.secret is not None
        assert trig.secret not in repr(trig)

        assert any(t.id == trig.id for t in client.triggers.list(agent_id="triage-agent"))
        assert client.triggers.get(trig.id).id == trig.id

        receipt = client.triggers.fire(
            trig.id,
            {"event": "issue.opened", "number": 42},
            secret=trig.secret,
            event_id="evt-42",
            timestamp=1733184000,
        )
        assert isinstance(receipt, FleetTriggerReceipt)
        assert receipt.status == "run_started"
        # Signature-only ingress must not attach the caller's Bearer token.
        assert receipt.hadAuthorizationHeader is False  # type: ignore[attr-defined]

        # Wrong secret must fail with FleetAuthError and mask the bad secret.
        bad_secret = "ff" * 32
        with pytest.raises(FleetAuthError) as exc_info:
            client.triggers.fire(
                trig.id,
                {"event": "bad"},
                secret=bad_secret,
                event_id="evt-bad",
                timestamp=1733184000,
            )
        assert bad_secret not in str(exc_info.value)

        receipts = client.triggers.receipts(trig.id)
        assert len(receipts) == 1
        assert receipts[0].id == receipt.id

        rotated = client.triggers.rotate(trig.id, previous_secret_grace_seconds=600)
        assert rotated.version == 2
        assert rotated.secret is not None
        assert rotated.secret != trig.secret
        assert rotated.previous_secret_valid_until == "2026-12-03T01:00:00Z"

        # Fire with rotated secret succeeds.
        receipt2 = client.triggers.fire(
            trig.id, {"event": "after-rotate"}, secret=rotated.secret, event_id="evt-43"
        )
        assert receipt2.status == "run_started"

        client.triggers.revoke_previous_secret(trig.id)
        deleted_trig = client.triggers.delete(trig.id)
        assert deleted_trig["deleted"] is True

        # Schedules: create, list, get, update, run_now, delete.
        sched = client.schedules.create(
            "Check nightly alerts",
            "0 8 * * *",
            title="Nightly Check",
            enabled=True,
        )
        assert isinstance(sched, FleetSchedule)
        assert sched.title == "Nightly Check"
        assert len(client.schedules.list()) == 1

        got_sched = client.schedules.get(sched.id)
        assert len(got_sched.runs) == 1

        updated_sched = client.schedules.update(sched.id, enabled=False)
        assert updated_sched.enabled is False

        fired_run = client.schedules.run_now(sched.id, idempotency_key="idem-sched-run")
        assert isinstance(fired_run, FleetRun)
        assert fired_run.status == "queued"

        del_sched = client.schedules.delete(sched.id)
        assert del_sched["deleted"] is True

        # Budgets: get and set (snake_case normalized to omega-ee/cost-caps-patch/v1).
        snap = client.budgets.get(agent_id="triage-agent")
        assert isinstance(snap, FleetBudgetSnapshot)
        assert snap.revision == "rev_1"
        assert len(snap.caps) == 1
        assert isinstance(snap.caps[0], FleetBudgetCap)

        updated_snap = client.budgets.set(
            {
                "agent_id": "triage-agent",
                "run_id": None,
                "expected_revision": snap.revision,
                "changes": [{"cap_id": "cap_ws_daily", "limit": 9_500_000}],
            }
        )
        assert updated_snap.revision == "rev_2"
        assert updated_snap.caps[0].limit == 9_500_000

        # Workforce create via structured kwargs in auto mode.
        wf_agent = client.create(
            name="Support Analyst",
            role="Support",
            purpose="Handle tier-1 support tickets",
            responsibilities=["Read ticket", "Draft reply"],
            model_id="gpt-4.1",
        )
        assert wf_agent.id.startswith("wf_agent_")
        assert wf_agent.role == "Support"

        # Delete console agent.
        deleted = client.delete("triage-agent")
        assert deleted["deleted"] is True


# ---------------------------------------------------------------------------
# 2. Full Async E2E against real local HTTP/SSE server
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_full_lifecycle_real_http_and_sse(
    console_server: Tuple[str, _FakeConsoleState],
) -> None:
    base_url, state = console_server

    async with AsyncFleetClient(
        url=base_url,
        api_key=state.expected_bearer,
        poll_interval=0.01,
        retry_base_delay=0.01,
    ) as client:
        assert client.fleet is client

        created = await client.create(
            markdown="---\nname: async-agent\n---\nAsync fleet test.\n"
        )
        assert created.name == "async-agent"
        assert any(a.name == "async-agent" for a in await client.list())
        assert (await client.get("async-agent")).name == "async-agent"
        assert (await client.deploy("async-agent")).status == "deployed"

        run = await client.invoke("async-agent", "Async ping")
        assert run.status == "done"
        assert run.output == "echo:Async ping"

        streamed: List[FleetEvent] = []
        async for ev in client.stream("async-agent", "Async stream"):
            streamed.append(ev)
        assert [e.type for e in streamed] == [
            "status",
            "message_delta",
            "message_delta",
            "cost",
            "done",
        ]
        assert "".join(e.delta or "" for e in streamed if e.type == "message_delta") == "Hello Fleet!"

        runs = await client.runs("async-agent")
        assert len(runs) >= 2
        assert (await client.get_run(run.id, agent="async-agent")).id == run.id

        logs = await client.logs(run.id, limit=2)
        assert len(logs) == 2

        forked = await client.fork(run.id, up_to_message_id="m1")
        assert forked.source_run_id == run.id
        rewound = await client.rewind(run.id, up_to_message_id="m1")
        assert rewound.up_to_message_id == "m1"

        pending = await client.approvals()
        assert len(pending) == 2
        assert (await client.approve("appr_1", reason="ok")).decision == "approve"
        assert (await client.reject("appr_2", reason="nope")).decision == "deny"

        assert (await client.pause("async-agent")).status == "paused"
        assert (await client.resume("async-agent")).status == "deployed"
        assert (await client.pause(run.id, target_kind="run")).status == "paused"
        assert (await client.resume(run.id, target_kind="run")).status == "active"

        trig = await client.triggers.create("async-agent")
        assert trig.secret is not None
        rcpt = await client.triggers.fire(
            trig.id, {"ok": True}, secret=trig.secret, event_id="evt-async-1"
        )
        assert rcpt.status == "run_started"
        assert len(await client.triggers.receipts(trig.id)) == 1
        rotated = await client.triggers.rotate(trig.id, previous_secret_grace_seconds=120)
        assert rotated.version == 2
        assert (await client.triggers.delete(trig.id))["deleted"] is True

        sched = await client.schedules.create("Async heartbeat", "@hourly", title="HB")
        assert len(await client.schedules.list()) == 1
        assert (await client.schedules.get(sched.id)).id == sched.id
        assert (await client.schedules.update(sched.id, enabled=False)).enabled is False
        assert (await client.schedules.run_now(sched.id)).status == "queued"
        assert (await client.schedules.delete(sched.id))["deleted"] is True

        snap = await client.budgets.get()
        updated = await client.budgets.set(
            {
                "selection": {"agentId": None, "runId": None},
                "expectedRevision": snap.revision,
                "changes": [{"capId": "cap_ws_daily", "limit": 2_000_000}],
            }
        )
        assert updated.caps[0].limit == 2_000_000

        assert (await client.delete("async-agent"))["deleted"] is True


# ---------------------------------------------------------------------------
# 3. Studio Mode & Workspace Mode Routing (Sync + Async)
# ---------------------------------------------------------------------------


def _studio_mock_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    method = request.method
    if method == "GET" and path == "/studio/v1/runs/srun_1":
        run = {
            "id": "srun_1",
            "status": "succeeded",
            "steps": [{"nodeId": "greeter", "kind": "agent", "status": "succeeded"}],
            "checkpoints": [{"id": "cp_1", "phase": "after_superstep", "superstep": 0}],
        }
        return httpx.Response(200, json=run)
    if method == "GET" and path == "/studio/v1/entries":
        return httpx.Response(200, json={"entries": [{"id": "greet", "name": "greet"}]})
    if method == "GET" and path == "/studio/v1/entries/greet":
        return httpx.Response(200, json={"id": "greet", "name": "greet", "status": "ready"})
    if method == "POST" and path == "/studio/v1/runs":
        prefer = request.headers.get("prefer", "")
        status = "queued" if "respond-async" in prefer else "succeeded"
        return httpx.Response(
            202 if status == "queued" else 200,
            json={"id": "srun_1", "entry": "greet", "status": status, "output": "hi"},
        )
    if method == "GET" and path == "/studio/v1/runs":
        return httpx.Response(200, json={"runs": [{"id": "srun_1", "status": "succeeded"}]})
    if method == "GET" and path == "/studio/v1/runs/srun_1":
        return httpx.Response(200, json={"id": "srun_1", "status": "succeeded"})
    if method == "GET" and path == "/studio/v1/runs/srun_1/calls":
        return httpx.Response(
            200, json={"calls": [{"id": "c1", "type": "llm", "message": "hello"}]}
        )
    if method == "GET" and path == "/studio/v1/runs/srun_1/stream":
        sse = (
            'id: 1\nevent: message_delta\ndata: {"type":"message_delta","delta":"studio"}\n\n'
            'id: 2\nevent: done\ndata: {"type":"done"}\n\n'
        )
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=sse.encode("utf-8"),
        )
    if method == "POST" and path == "/studio/v1/runs/srun_1/fork":
        plan = {"checkpointId": json.loads(request.content)["checkpointId"], "step": 1}
        return httpx.Response(202, json={"run": {"id": "srun_fork", "status": "running"}, "plan": plan})
    if method == "GET" and path == "/studio/v1/approvals":
        return httpx.Response(200, json={"approvals": [{"interruptId": "int_1", "status": "pending"}]})
    if method == "POST" and path == "/studio/v1/approvals/int_1/decide":
        payload = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200, json={"approvalId": "int_1", "decision": payload["decision"]}
        )
    if method == "POST" and path in ("/studio/v1/runs/srun_1/pause", "/studio/v1/runs/srun_1/resume"):
        verb = path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"ok": True, "action": verb, "status": verb})
    if method == "GET" and path == "/studio/v1/crons":
        return httpx.Response(200, json={"crons": [{"id": "cron_1", "schedule": "@hourly"}]})
    if method == "POST" and path == "/studio/v1/crons":
        return httpx.Response(201, json={"id": "cron_1", "schedule": "@hourly"})
    if method == "DELETE" and path == "/studio/v1/crons/cron_1":
        return httpx.Response(200, json={"deleted": True, "id": "cron_1"})
    return httpx.Response(404, json={"code": "not_found", "message": path})


def test_studio_mode_sync() -> None:
    transport = httpx.MockTransport(_studio_mock_handler)
    with FleetClient(
        url="http://127.0.0.1:4242",
        mode="studio",
        transport=transport,
        retry_base_delay=0.0,
    ) as client:
        assert [a.id for a in client.list()] == ["greet"]
        assert client.get("greet").status == "ready"
        assert client.deploy("greet").id == "greet"

        with pytest.raises(FleetValidationError):
            client.create(name="nope")

        run = client.invoke("greet", {"name": "Ada"})
        assert run.id == "srun_1"
        assert run.status == "succeeded"

        streamed = list(client.stream("greet", {"name": "Ada"}))
        assert [e.type for e in streamed] == ["message_delta", "done"]
        assert streamed[0].delta == "studio"

        assert len(client.runs("greet")) == 1
        assert client.get_run("srun_1").id == "srun_1"
        assert client.logs("srun_1")[0].message == "hello"
        assert client.fork("srun_1", step=1).id == "srun_fork"
        assert client.approvals()[0].id == "int_1"
        assert client.approve("int_1").decision == "approve"
        assert client.reject("int_1", reason="no").decision == "deny"
        assert client.pause("srun_1", target_kind="run").action == "pause"
        assert client.resume("srun_1", target_kind="run").action == "resume"

        cron = client.schedules.create("ping", "@hourly", agent_id="greet")
        assert cron.id == "cron_1"
        assert len(client.schedules.list()) == 1
        assert client.schedules.delete("cron_1")["deleted"] is True


@pytest.mark.asyncio
async def test_workspace_mode_async(
    console_server: Tuple[str, _FakeConsoleState],
) -> None:
    base_url, state = console_server
    async with AsyncFleetClient(
        url=base_url,
        api_key=state.expected_bearer,
        mode="workspace",
    ) as client:
        agent = await client.create(
            name="Billing Bot",
            role="Finance",
            purpose="Reconcile invoices",
            responsibilities=["Compare ledger"],
            model_id="gpt-4.1-mini",
        )
        assert agent.name == "Billing Bot"
        assert len(await client.list()) == 1
        assert (await client.get(agent.id)).id == agent.id
        assert (await client.deploy(agent.id)).status == "working"
        assert (await client.pause(agent.id)).status == "paused"
        assert (await client.resume(agent.id)).status == "working"
        assert (await client.delete(agent.id))["deleted"] is True


# ---------------------------------------------------------------------------
# 4. Retries & Idempotency Policy
# ---------------------------------------------------------------------------


def test_retries_on_idempotent_reads_and_keyed_writes_only() -> None:
    calls: Dict[str, int] = {"get": 0, "post_keyed": 0, "post_unkeyed": 0, "net": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/os/agents" and request.method == "GET":
            calls["get"] += 1
            if calls["get"] == 1:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "0"},
                    json={"error": {"code": "rate_limited", "message": "slow down"}},
                )
            if calls["get"] == 2:
                return httpx.Response(503, json={"error": {"code": "unavailable", "message": "retry"}})
            return httpx.Response(200, json={"agents": [{"name": "recovered"}]})

        if path == "/os/agents/a1/runs" and request.method == "POST":
            if request.headers.get("idempotency-key"):
                calls["post_keyed"] += 1
                if calls["post_keyed"] == 1:
                    return httpx.Response(502, json={"error": {"code": "bad_gateway", "message": "blip"}})
                return httpx.Response(201, json={"run": {"id": "r_ok", "status": "done"}})
            calls["post_unkeyed"] += 1
            return httpx.Response(503, json={"error": {"code": "unavailable", "message": "down"}})

        if path == "/os/agents/net-err" and request.method == "GET":
            calls["net"] += 1
            if calls["net"] == 1:
                raise httpx.ConnectError("transient socket reset")
            return httpx.Response(200, json={"agent": {"name": "net-err"}})

        return httpx.Response(404, json={"error": {"code": "not_found", "message": "missing"}})

    with FleetClient(
        url="http://fleet.local",
        mode="console",
        max_retries=2,
        retry_base_delay=0.0,
        transport=httpx.MockTransport(handler),
    ) as client:
        # GET retries 429 + 503 and succeeds on attempt 3.
        agents = client.list()
        assert [a.name for a in agents] == ["recovered"]
        assert calls["get"] == 3

        # Keyed POST retries 502 and succeeds on attempt 2.
        run = client.invoke("a1", "hello", idempotency_key="idem-retry-1")
        assert run.id == "r_ok"
        assert calls["post_keyed"] == 2

        # Unkeyed POST must NOT auto-retry on 503.
        with pytest.raises(FleetServerError):
            client.invoke("a1", "hello")
        assert calls["post_unkeyed"] == 1

        # Network error on GET retries and succeeds.
        assert client.get("net-err").name == "net-err"
        assert calls["net"] == 2


@pytest.mark.asyncio
async def test_async_retry_exhaustion_raises_typed_error() -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            429,
            headers={"Retry-After": "0"},
            json={"error": {"code": "rate_limited", "message": "too many requests"}},
        )

    async with AsyncFleetClient(
        url="http://fleet.local",
        mode="console",
        max_retries=2,
        retry_base_delay=0.0,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(FleetRateLimitError) as exc_info:
            await client.list()
        assert exc_info.value.status_code == 429
        assert attempts == 3


# ---------------------------------------------------------------------------
# 5. Typed Error Hierarchy & Strict Secret Masking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "expected_cls"),
    [
        (400, FleetValidationError),
        (401, FleetAuthError),
        (402, FleetBudgetExceededError),
        (403, FleetAuthError),
        (404, FleetNotFoundError),
        (409, FleetConflictError),
        (422, FleetValidationError),
        (429, FleetRateLimitError),
        (500, FleetServerError),
        (503, FleetServerError),
    ],
)
def test_error_status_mapping_and_secret_masking(
    status_code: int, expected_cls: type[FleetError]
) -> None:
    fake_api_key = _synth_token("fi-key-")
    fake_sk = _synth_token("sk-")
    fake_jwt = "eyJhbGciOiJIUzI1NiJ9." + ("a" * 16) + "." + ("b" * 16)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            json={
                "error": {
                    "code": f"err_{status_code}",
                    "message": (
                        f"Rejected Bearer {fake_api_key} with token {fake_sk}, "
                        f"jwt={fake_jwt}, url=https://x.test?api_key=leakvalue999"
                    ),
                    "detail": {
                        "api_key": fake_api_key,
                        "nested": {"signing_secret": "never-expose", "note": f"Bearer {fake_sk}"},
                    },
                }
            },
        )

    with FleetClient(
        url="http://fleet.local",
        api_key=fake_api_key,
        mode="console",
        max_retries=0,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(expected_cls) as exc_info:
            client.get("secret-test")

    err = exc_info.value
    assert err.status_code == status_code
    assert err.code == f"err_{status_code}"
    rendered = f"{err} {repr(err)} {json.dumps(err.details)}"
    for leaked in (fake_api_key, fake_sk, fake_jwt, "leakvalue999", "never-expose"):
        assert leaked not in rendered
    assert REDACTED in err.message
    assert err.details["api_key"] == REDACTED
    assert err.details["nested"]["signing_secret"] == REDACTED


def test_mask_secrets_direct() -> None:
    custom = "my-custom-runtime-secret-42"
    raw = f"Authorization: Bearer tok_9876543210abcdef api_key={custom}"
    masked = mask_secrets(raw, extra_secrets=(custom,))
    assert custom not in masked
    assert "tok_9876543210abcdef" not in masked
    assert masked.count(REDACTED) >= 2


# ---------------------------------------------------------------------------
# 6. Pydantic v2 Models & HMAC Signing Unit Tests
# ---------------------------------------------------------------------------


def test_pydantic_models_extra_allow_and_aliases() -> None:
    agent = FleetAgent.model_validate(
        {"agentId": "ag_1", "workMode": "always_on", "futureField": {"x": 1}}
    )
    assert agent.id == "ag_1"
    assert agent.name == "ag_1"
    assert agent.work_mode == "always_on"
    assert agent.futureField == {"x": 1}  # type: ignore[attr-defined]

    run = FleetRun.model_validate(
        {"conversationId": "c_1", "agentName": "ag_1", "costUsd": 0.15, "status": "done"}
    )
    assert run.id == "c_1"
    assert run.agent_id == "ag_1"
    assert run.cost_usd == 0.15
    assert run.is_terminal is True

    ev = FleetEvent.model_validate(
        {"eventId": "e1", "event": "activity", "stepId": "s1", "extra": True}
    )
    assert ev.id == "e1"
    assert ev.type == "activity"
    assert ev.step_id == "s1"

    appr = FleetApproval.model_validate(
        {"approvalId": "ap1", "toolName": "sql.run", "state": "pending"}
    )
    assert appr.id == "ap1"
    assert appr.tool == "sql.run"

    snap = FleetBudgetSnapshot.model_validate(
        {
            "revision": "r1",
            "caps": [{"capId": "c1", "limit": 1000, "policyRevision": "r1"}],
            "unknownTop": "ok",
        }
    )
    assert snap.caps[0].cap_id == "c1"
    assert snap.unknownTop == "ok"  # type: ignore[attr-defined]

    # Trigger HMAC helper matches Go kernel wire format deterministically.
    secret_hex = bytes(range(32)).hex()
    sig = sign_trigger_payload(
        secret=secret_hex,
        trigger_id="trig_9",
        event_id="evt_9",
        timestamp="1733184000",
        raw_body=b'{"hello":"world"}',
    )
    assert _verify_signed_webhook(
        secret_hex=secret_hex,
        trigger_id="trig_9",
        event_id="evt_9",
        timestamp="1733184000",
        raw_body=b'{"hello":"world"}',
        signature=sig,
    )


# ---------------------------------------------------------------------------
# 7. Lazy Exports on `fi` and `.fleet` on `fi.Client` / `fi.AsyncClient`
# ---------------------------------------------------------------------------


def test_lazy_imports_and_platform_client_fleet_wiring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fresh interpreter check: `import fi` must NOT eagerly import `fi.fleet`.
    python_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    code = (
        "import sys, fi; "
        "assert 'fi.fleet' not in sys.modules, 'fi.fleet imported eagerly'; "
        "cls = fi.FleetClient; "
        "assert 'fi.fleet' in sys.modules; "
        "assert fi.AsyncFleetClient.__name__ == 'AsyncFleetClient'; "
        "assert fi.fleet.FleetClient is cls"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = python_dir + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    # Verify `.fleet` lazy property on fi.Client and fi.AsyncClient.
    monkeypatch.setenv("OMEGA_CONSOLE_URL", "http://127.0.0.1:4199")
    monkeypatch.setenv("OMEGA_API_KEY", "lazy-fleet-token")

    with fi.Client(
        api_key="plat-key",
        secret_key="plat-secret",
        base_url="http://127.0.0.1:8000",
    ) as plat_client:
        assert plat_client._fleet_client is None
        fleet_client = plat_client.fleet
        assert isinstance(fleet_client, FleetClient)
        assert fleet_client.url == "http://127.0.0.1:4199"
        assert plat_client.fleet is fleet_client


@pytest.mark.asyncio
async def test_async_platform_client_fleet_wiring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMEGA_CONSOLE_URL", "http://127.0.0.1:4199")
    monkeypatch.setenv("OMEGA_API_KEY", "lazy-async-token")

    async with fi.AsyncClient(
        api_key="plat-key",
        secret_key="plat-secret",
        base_url="http://127.0.0.1:8000",
    ) as plat_client:
        assert plat_client._fleet_client is None
        fleet_client = plat_client.fleet
        assert isinstance(fleet_client, AsyncFleetClient)
        assert fleet_client.url == "http://127.0.0.1:4199"
        assert plat_client.fleet is fleet_client


@pytest.mark.asyncio
async def test_studio_mode_async_and_auto_fallback() -> None:
    async def async_studio(request: httpx.Request) -> httpx.Response:
        return _studio_mock_handler(request)

    # Auto mode seamlessly discovers Studio when /os/agents and /workspace/workforce 404.
    async with AsyncFleetClient(
        url="http://127.0.0.1:4242",
        mode="auto",
        transport=httpx.MockTransport(async_studio),
        retry_base_delay=0.0,
    ) as client:
        entries = await client.list()
        assert [a.id for a in entries] == ["greet"]
        assert client._resolved_mode == "studio"

        run = await client.invoke("greet", {"name": "Grace"})
        assert run.id == "srun_1"

        events = [ev async for ev in client.stream("greet", {"name": "Grace"})]
        assert [e.type for e in events] == ["message_delta", "done"]
        assert (await client.logs("srun_1"))[0].message == "hello"
        assert (await client.fork("srun_1", step=1)).id == "srun_fork"
        assert (await client.approve("int_1")).decision == "approve"
        assert (await client.reject("int_1", reason="blocked")).decision == "deny"
        assert (await client.pause("srun_1", target_kind="run")).action == "pause"
        assert (await client.resume("srun_1", target_kind="run")).action == "resume"
        assert (await client.schedules.create("ping", "@hourly", agent_id="greet")).id == "cron_1"


def test_invoke_timeout_and_validation_guards() -> None:
    def always_active(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json={"run": {"id": "run_slow", "status": "active"}})
        return httpx.Response(200, json={"run": {"id": "run_slow", "status": "active"}})

    with pytest.raises(ValueError):
        FleetClient(url="http://fleet.local", mode="invalid")  # type: ignore[arg-type]

    with FleetClient(
        url="http://fleet.local",
        mode="console",
        poll_interval=0.01,
        transport=httpx.MockTransport(always_active),
    ) as client:
        with pytest.raises(FleetError) as exc_info:
            client.invoke("slow-agent", "wait", timeout=0.05)
        assert exc_info.value.status_code == 408
        assert exc_info.value.code == "run_timeout"

        with pytest.raises(FleetValidationError):
            client.pause("a1", target_kind="unknown")

        with pytest.raises(FleetValidationError):
            client.create()


def test_logs_fallback_and_stream_run_sync(
    console_server: Tuple[str, _FakeConsoleState],
) -> None:
    # Verify logs fallback when /transcript returns 404 and /logs succeeds.
    def logs_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/transcript"):
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "no transcript"}})
        if request.url.path.endswith("/logs"):
            return httpx.Response(
                200,
                json={
                    "logs": [
                        {"id": "l1", "seq": 1, "level": "info", "message": "boot"},
                        {"id": "l2", "seq": 2, "level": "info", "message": "done"},
                    ]
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "missing"}})

    with FleetClient(
        url="http://fleet.local",
        mode="console",
        transport=httpx.MockTransport(logs_handler),
    ) as client:
        entries = client.logs("run_99", since=1, limit=5)
        assert len(entries) == 1
        assert entries[0].message == "done"

    # Verify stream_run against real SSE server.
    base_url, state = console_server
    with FleetClient(url=base_url, api_key=state.expected_bearer) as client:
        events = list(client.stream_run("run_direct", surface="workspace", last_event_id=3))
        assert [e.seq for e in events] == [4, 5]
        assert events[-1].type == "done"

