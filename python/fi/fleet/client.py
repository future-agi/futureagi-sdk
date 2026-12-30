"""Sync ``FleetClient`` and async ``AsyncFleetClient`` for Omega Console and Agent Server."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import random
import struct
import time
import uuid
from typing import (
    Any,
    AsyncIterator,
    Dict,
    Iterable,
    Iterator,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)
from urllib.parse import quote

import httpx

from .errors import (
    FleetError,
    FleetValidationError,
    error_from_response,
    mask_secrets,
)
from .models import (
    FleetAgent,
    FleetApproval,
    FleetApprovalDecision,
    FleetBudgetSnapshot,
    FleetControlResult,
    FleetEvent,
    FleetForkResult,
    FleetLogEntry,
    FleetRun,
    FleetSchedule,
    FleetTrigger,
    FleetTriggerReceipt,
)

FleetMode = Literal["auto", "console", "workspace", "studio"]
InvokeSurface = Literal["auto", "console", "workspace", "studio"]

_VALID_MODES = frozenset({"auto", "console", "workspace", "studio"})
_VALID_TARGET_KINDS = frozenset({"agent", "run", "conversation"})
_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
_IDEMPOTENT_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_DEFAULT_FLEET_URL = "http://127.0.0.1:4100"
_COST_CAPS_PATCH_SCHEMA = "omega-ee/cost-caps-patch/v1"
_TRIGGER_PROTOCOL = "signed-webhook-v1"


def _quote_seg(value: str) -> str:
    return quote(str(value), safe="")


def _resolve_url(url: Optional[str], transport: Any = None) -> str:
    resolved = (
        url
        or os.environ.get("OMEGA_CONSOLE_URL")
        or os.environ.get("OMEGA_SERVER_URL")
    )
    if not resolved:
        resolved = "http://fleet.local" if transport is not None else _DEFAULT_FLEET_URL
    return resolved.rstrip("/")


def _resolve_api_key(api_key: Optional[str]) -> Optional[str]:
    if api_key is not None:
        return api_key or None
    return os.environ.get("OMEGA_API_KEY") or os.environ.get("FI_API_KEY") or None


def _build_default_headers(
    api_key: Optional[str],
    headers: Optional[Mapping[str, str]],
    org_id: Optional[str],
    workspace_id: Optional[str],
) -> Dict[str, str]:
    merged: Dict[str, str] = {"Accept": "application/json"}
    if api_key:
        merged["Authorization"] = f"Bearer {api_key}"
    resolved_org = org_id or os.environ.get("OMEGA_ORG_ID")
    if resolved_org:
        merged["X-Omega-Org"] = resolved_org
    resolved_ws = workspace_id or os.environ.get("OMEGA_WORKSPACE_ID")
    if resolved_ws:
        merged["X-Omega-Workspace"] = resolved_ws
    if headers:
        for k, v in headers.items():
            # Case-insensitive replacement so caller headers win cleanly.
            existing = next((ek for ek in merged if ek.lower() == k.lower()), None)
            if existing is not None:
                del merged[existing]
            merged[k] = v
    return merged


def _collect_secrets(
    api_key: Optional[str],
    headers: Mapping[str, str],
    extra: Iterable[str] = (),
) -> Tuple[str, ...]:
    found: List[str] = []
    if api_key:
        found.append(api_key)
    for k, v in headers.items():
        lowered = k.lower()
        if any(
            frag in lowered
            for frag in ("authorization", "api-key", "secret", "token", "signature")
        ):
            if v:
                found.append(v)
                if " " in v:
                    _, _, tail = v.partition(" ")
                    if tail:
                        found.append(tail)
    for item in extra:
        if item:
            found.append(item)
    return tuple(dict.fromkeys(found))


def _can_retry(
    method: str,
    headers: Mapping[str, str],
    status_code: Optional[int],
    attempt: int,
    max_retries: int,
) -> bool:
    if attempt >= max_retries:
        return False
    upper = method.upper()
    has_idempotency_key = any(
        k.lower() == "idempotency-key" and bool(v) for k, v in headers.items()
    )
    eligible = upper in _IDEMPOTENT_READ_METHODS or has_idempotency_key
    if not eligible:
        return False
    if status_code is None:
        return True
    return status_code in _RETRYABLE_STATUSES


def _retry_delay(
    attempt: int,
    response: Optional[httpx.Response],
    base_delay: float,
    max_delay: float = 8.0,
) -> float:
    if response is not None:
        retry_after = response.headers.get("retry-after")
        if retry_after:
            try:
                parsed = float(retry_after)
                if parsed >= 0:
                    return min(parsed, 15.0)
            except ValueError:
                pass
    if base_delay <= 0:
        return 0.0
    raw = min(base_delay * (2**attempt), max_delay)
    return raw * (0.75 + random.random() * 0.5)


def _decode_trigger_secret(secret: str) -> bytes:
    if len(secret) >= 2 and len(secret) % 2 == 0:
        try:
            return bytes.fromhex(secret)
        except ValueError:
            pass
    return secret.encode("utf-8")


def sign_trigger_payload(
    *,
    secret: str,
    trigger_id: str,
    event_id: str,
    timestamp: str,
    raw_body: bytes,
    protocol: str = _TRIGGER_PROTOCOL,
) -> str:
    """Compute the ``signed-webhook-v1`` HMAC-SHA256 hex digest for trigger ingress."""
    key = _decode_trigger_secret(secret)
    body_digest = hashlib.sha256(raw_body).hexdigest()
    mac = hmac.new(key, digestmod=hashlib.sha256)
    for part in (protocol, timestamp, trigger_id, event_id, body_digest):
        encoded = part.encode("utf-8")
        mac.update(struct.pack(">I", len(encoded)))
        mac.update(encoded)
    return mac.hexdigest()


def _serialize_trigger_body(payload: Any) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, bytearray):
        return bytes(payload)
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _render_agent_markdown(
    *,
    name: str,
    role: Optional[str] = None,
    purpose: Optional[str] = None,
    responsibilities: Optional[Sequence[str]] = None,
    model_id: Optional[str] = None,
) -> str:
    lines = ["---", f"name: {name}"]
    if role:
        lines.append(f"role: {role}")
    if model_id:
        lines.append(f"model: {model_id}")
    lines.append("---")
    lines.append("")
    if purpose:
        lines.append(purpose)
        lines.append("")
    if responsibilities:
        lines.append("## Responsibilities")
        for item in responsibilities:
            lines.append(f"- {item}")
        lines.append("")
    if not purpose and not responsibilities:
        lines.append(f"Managed Fleet agent `{name}`.")
        lines.append("")
    return "\n".join(lines)


def _is_route_missing_error(exc: FleetError) -> bool:
    return exc.status_code in (404, 405, 501)


def _is_workspace_envelope_error(exc: FleetError) -> bool:
    return isinstance(exc.details, dict) and str(
        exc.details.get("schemaVersion", "")
    ).startswith("omega-")


def _extract_list(data: Any, *keys: str) -> List[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in keys:
            val = data.get(key)
            if isinstance(val, list):
                return val
        for fallback in ("items", "data", "results"):
            val = data.get(fallback)
            if isinstance(val, list):
                return val
    return []


def _parse_agent(data: Any) -> FleetAgent:
    if isinstance(data, dict):
        inner = data.get("agent") or data.get("entry") or data.get("definition")
        if isinstance(inner, dict):
            merged = dict(inner)
            if "markdown" in data and "markdown" not in merged:
                merged["markdown"] = data["markdown"]
            if "version" in data and "version" not in merged:
                merged["version"] = data["version"]
            return FleetAgent.model_validate(merged)
        return FleetAgent.model_validate(data)
    return FleetAgent()


def _parse_run(data: Any, *, default_agent: Optional[str] = None) -> FleetRun:
    if isinstance(data, dict):
        inner = data.get("run") or data.get("conversation")
        if isinstance(inner, dict):
            merged = dict(inner)
            for passthrough in (
                "messages",
                "steps",
                "events",
                "spend",
                "output",
                "metadata",
                "control",
                "budget",
            ):
                if passthrough in data and passthrough not in merged:
                    merged[passthrough] = data[passthrough]
            if default_agent and not any(
                k in merged for k in ("agentId", "agent_id", "agentName", "entry")
            ):
                merged["agentId"] = default_agent
            return FleetRun.model_validate(merged)
        merged = dict(data)
        if default_agent and not any(
            k in merged for k in ("agentId", "agent_id", "agentName", "entry")
        ):
            merged["agentId"] = default_agent
        return FleetRun.model_validate(merged)
    return FleetRun(agent_id=default_agent)


def _parse_trigger(data: Any) -> FleetTrigger:
    if isinstance(data, dict):
        inner = data.get("trigger")
        merged = dict(inner) if isinstance(inner, dict) else dict(data)
        if "secret" in data and "secret" not in merged:
            merged["secret"] = data["secret"]
        if (
            "previousSecretValidUntil" in data
            and "previousSecretValidUntil" not in merged
        ):
            merged["previousSecretValidUntil"] = data["previousSecretValidUntil"]
        return FleetTrigger.model_validate(merged)
    return FleetTrigger()


def _parse_trigger_receipt(data: Any) -> FleetTriggerReceipt:
    if isinstance(data, dict):
        inner = data.get("receipt")
        if isinstance(inner, dict):
            return FleetTriggerReceipt.model_validate(inner)
        return FleetTriggerReceipt.model_validate(data)
    return FleetTriggerReceipt()


def _parse_schedule(data: Any) -> FleetSchedule:
    if isinstance(data, dict):
        inner = data.get("schedule") or data.get("cron")
        merged = dict(inner) if isinstance(inner, dict) else dict(data)
        if "runs" in data and isinstance(data["runs"], list) and "runs" not in merged:
            merged["runs"] = data["runs"]
        if "duplicate" in data and "duplicate" not in merged:
            merged["duplicate"] = data["duplicate"]
        return FleetSchedule.model_validate(merged)
    return FleetSchedule()


def _parse_approval_decision(
    data: Any, *, approval_id: str, default_decision: str
) -> FleetApprovalDecision:
    if isinstance(data, dict):
        inner = data.get("approval")
        merged = dict(inner) if isinstance(inner, dict) else dict(data)
        for k in ("approvalId", "decision", "at", "duplicate", "decidedBy", "grant"):
            if k in data and k not in merged:
                merged[k] = data[k]
        if not any(
            k in merged for k in ("approvalId", "approval_id", "id", "interruptId")
        ):
            merged["approvalId"] = approval_id
        if not merged.get("decision"):
            merged["decision"] = default_decision
        return FleetApprovalDecision.model_validate(merged)
    return FleetApprovalDecision(approval_id=approval_id, decision=default_decision)


def _fork_surface(
    mode: str,
    *,
    step: Optional[int],
    up_to_message_id: Optional[str],
    checkpoint_id: Optional[str],
) -> str:
    """Which server the arguments of a fork are for, or an error when ``mode`` does not take them."""

    def refuse(message: str) -> FleetValidationError:
        return FleetValidationError(400, "unsupported_argument", message)

    given = sum(value is not None for value in (step, up_to_message_id, checkpoint_id))
    if given > 1:
        raise refuse("Pass one of `step`, `checkpoint_id` and `up_to_message_id`.")
    if mode == "studio":
        if step is None and checkpoint_id is None:
            raise refuse("An agent server forks a run at a checkpoint: pass `step` or `checkpoint_id`.")
        return "studio"
    if step is None and checkpoint_id is None:
        return "workspace"
    if mode != "auto":
        raise refuse(
            "The console forks a run at a message, not at a step: pass `up_to_message_id`, "
            "the id of one of `get_run(run_id).messages`."
        )
    return "studio"  # only an agent server has steps and checkpoints


def _require_fork_point(*point: Any) -> None:
    if all(value is None for value in point):
        raise FleetValidationError(
            400,
            "validation",
            "Say where to go back to: `up_to_message_id` on the console, `step` or `checkpoint_id` on an agent server.",
        )


def _fork_message(run: Any, run_id: str, message_id: str) -> str:
    """The id by which a console finds ``message_id``. It copies the whole run for an id that it does not find.

    It finds a question, and the answer of a task by any of three endings. Other messages of an answer, such as a
    decision or a notice, are part of the turn that their question begins, so the question stands for them.
    """
    message_id = str(message_id)
    task, colon, ending = message_id.rpartition(":")
    is_answer = bool(task) and ending in ("final", "answer", "unnarrated")
    question: Optional[str] = None
    listed = [item for item in _extract_list(run, "messages") if isinstance(item, dict) and item.get("id")]
    for item in listed:
        name = str(item["id"])
        if item.get("role") == "user":
            question = name
        if name == message_id:
            return message_id if is_answer or question is None else question
        if is_answer and name.startswith(task + colon):
            return message_id
    if not listed:  # the console says what is wrong with it
        return message_id
    raise FleetValidationError(
        400,
        "unknown_message",
        f"Run {run_id} has no message {message_id}. Pass the id of one of `get_run(run_id).messages`.",
    )


def _checkpoint_at(run: Any, run_id: str, step: int) -> str:
    """The checkpoint an agent server wrote at ``step``; 1 is the first step."""
    found: Dict[int, str] = {}
    for item in _extract_list(run, "checkpoints"):
        if isinstance(item, dict) and isinstance(item.get("superstep"), int) and item.get("id"):
            number = item["superstep"] + 1
            # A step that waited for a person has more than one checkpoint: the one after it finished counts.
            if number not in found or item.get("phase") != "waiting":
                found[number] = str(item["id"])
    if step not in found:
        raise FleetValidationError(
            400,
            "unknown_step",
            f"Run {run_id} has no checkpoint at step {step}. Its steps: {', '.join(map(str, sorted(found))) or 'none'}.",
        )
    return found[step]


def _parse_fork_result(
    data: Any,
    *,
    source_run_id: str,
    step: Optional[int] = None,
    up_to_message_id: Optional[str] = None,
) -> FleetForkResult:
    if isinstance(data, dict):
        merged = dict(data)
        plan = merged.get("plan")
        if isinstance(plan, dict):  # an agent server says what it runs again, and from where
            for key in ("checkpointId", "step"):
                if plan.get(key) is not None:
                    merged.setdefault(key, plan[key])
        if "sourceRunId" not in merged and "source_run_id" not in merged:
            merged["sourceRunId"] = source_run_id
        if step is not None and "step" not in merged:
            merged["step"] = step
        if up_to_message_id is not None and "upToMessageId" not in merged:
            merged["upToMessageId"] = up_to_message_id
        return FleetForkResult.model_validate(merged)
    return FleetForkResult(
        source_run_id=source_run_id,
        step=step,
        up_to_message_id=up_to_message_id,
    )


def _parse_control_result(
    data: Any, *, action: str, target: str, target_kind: str, reason: Optional[str]
) -> FleetControlResult:
    if isinstance(data, dict):
        merged = dict(data)
        merged.setdefault("action", action)
        merged.setdefault("target", target)
        merged.setdefault("targetKind", target_kind)
        if reason is not None:
            merged.setdefault("reason", reason)
        if "agent" in merged and isinstance(merged["agent"], dict):
            if "status" not in merged and isinstance(merged["agent"].get("status"), str):
                merged["status"] = merged["agent"]["status"]
        return FleetControlResult.model_validate(merged)
    return FleetControlResult(
        ok=True, action=action, target=target, target_kind=target_kind, reason=reason
    )


def _parse_log_entries(
    data: Any, *, since: Optional[Any] = None, limit: Optional[int] = None
) -> List[FleetLogEntry]:
    raw_items: List[Any] = []
    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict):
        for key in ("logs", "entries", "transcript", "calls", "steps", "events", "messages", "records", "items"):
            candidate = data.get(key)
            if isinstance(candidate, list) and candidate:
                raw_items = candidate
                break
        if not raw_items and isinstance(data.get("conversation"), dict):
            conv = data["conversation"]
            for key in ("steps", "messages", "events", "logs"):
                candidate = conv.get(key)
                if isinstance(candidate, list) and candidate:
                    raw_items = candidate
                    break

    entries: List[FleetLogEntry] = []
    for idx, item in enumerate(raw_items):
        if isinstance(item, dict):
            entry = FleetLogEntry.model_validate(item)
            if entry.seq is None:
                entry.seq = idx + 1
            entries.append(entry)
        elif isinstance(item, str):
            entries.append(FleetLogEntry(seq=idx + 1, message=item))

    if since is not None:
        if isinstance(since, int) or (isinstance(since, str) and since.isdigit()):
            since_num = int(since)
            entries = [e for e in entries if e.seq is None or e.seq > since_num]
        elif isinstance(since, str):
            entries = [
                e for e in entries if e.timestamp is None or e.timestamp > since
            ]

    if limit is not None and limit >= 0:
        entries = entries[:limit]
    return entries


def _normalize_budget_patch(patch: Mapping[str, Any]) -> Dict[str, Any]:
    raw = dict(patch)
    body: Dict[str, Any] = {}
    body["schema"] = raw.get("schema") or _COST_CAPS_PATCH_SCHEMA

    if "selection" in raw and isinstance(raw["selection"], Mapping):
        sel = raw["selection"]
        body["selection"] = {
            "agentId": sel.get("agentId", sel.get("agent_id")),
            "runId": sel.get("runId", sel.get("run_id")),
        }
    else:
        body["selection"] = {
            "agentId": raw.get("agentId", raw.get("agent_id")),
            "runId": raw.get("runId", raw.get("run_id")),
        }

    expected_rev = raw.get("expectedRevision", raw.get("expected_revision"))
    if expected_rev is not None:
        body["expectedRevision"] = expected_rev

    raw_changes = raw.get("changes")
    if isinstance(raw_changes, Sequence) and not isinstance(raw_changes, (str, bytes)):
        normalized_changes: List[Dict[str, Any]] = []
        for change in raw_changes:
            if isinstance(change, Mapping):
                normalized_changes.append(
                    {
                        "capId": change.get("capId", change.get("cap_id")),
                        "limit": change.get("limit"),
                    }
                )
        body["changes"] = normalized_changes

    # Preserve any explicit extra fields caller included (except snake_case aliases already mapped).
    mapped_keys = {
        "schema",
        "selection",
        "agentId",
        "agent_id",
        "runId",
        "run_id",
        "expectedRevision",
        "expected_revision",
        "changes",
    }
    for k, v in raw.items():
        if k not in mapped_keys:
            body[k] = v
    return body


def _parse_sse_frame(
    *,
    event_name: Optional[str],
    event_id: Optional[str],
    data_lines: List[str],
    run_id: str,
) -> Optional[FleetEvent]:
    if not data_lines and event_name is None and event_id is None:
        return None
    raw_data = "\n".join(data_lines)
    if raw_data.strip() == "[DONE]":
        return None

    parsed: Any = None
    if raw_data:
        try:
            parsed = json.loads(raw_data)
        except (ValueError, json.JSONDecodeError):
            parsed = None

    if isinstance(parsed, dict):
        payload = dict(parsed)
        if event_id is not None:
            payload.setdefault("id", event_id)
            if "seq" not in payload and event_id.isdigit():
                payload["seq"] = int(event_id)
        if "type" not in payload and "event" not in payload:
            payload["type"] = event_name or "message"
        if "runId" not in payload and "run_id" not in payload:
            payload["runId"] = run_id
        payload.setdefault("raw", raw_data)
        return FleetEvent.model_validate(payload)

    seq_val = int(event_id) if (event_id is not None and event_id.isdigit()) else None
    return FleetEvent(
        id=event_id,
        seq=seq_val,
        type=event_name or "message",
        run_id=run_id,
        data=parsed if parsed is not None else raw_data,
        raw=raw_data,
    )


class _SSEDecoder:
    """Incremental WHATWG Server-Sent Events line-by-line decoder."""

    def __init__(self, run_id: str) -> None:
        self._run_id = run_id
        self._event_name: Optional[str] = None
        self._event_id: Optional[str] = None
        self._data_lines: List[str] = []

    def feed_line(self, line: str) -> Optional[FleetEvent]:
        if line == "":
            return self.flush()
        if line.startswith(":"):
            return None
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data_lines.append(value)
        elif field == "event":
            self._event_name = value
        elif field == "id":
            if "\x00" not in value:
                self._event_id = value
        return None

    def flush(self) -> Optional[FleetEvent]:
        event = _parse_sse_frame(
            event_name=self._event_name,
            event_id=self._event_id,
            data_lines=self._data_lines,
            run_id=self._run_id,
        )
        self._event_name = None
        self._event_id = None
        self._data_lines = []
        return event


def _events_path_for_surface(surface: str, agent: str, run_id: str) -> str:
    if surface == "studio":
        return f"/studio/v1/runs/{_quote_seg(run_id)}/stream"
    if surface == "workspace":
        return f"/workspace/conversations/{_quote_seg(run_id)}/events"
    return f"/os/agents/{_quote_seg(agent)}/runs/{_quote_seg(run_id)}/events"


def _build_start_payload(
    surface: str,
    agent: str,
    input_value: Any,
    *,
    title: Optional[str],
    metadata: Optional[Mapping[str, Any]],
) -> Tuple[str, Dict[str, Any]]:
    if surface == "studio":
        payload: Dict[str, Any] = {"entry": agent, "input": input_value}
        if metadata is not None:
            payload["metadata"] = dict(metadata)
        return "/studio/v1/runs", payload
    if surface == "workspace":
        payload = {"agentId": agent, "input": input_value}
        if title is not None:
            payload["title"] = title
        if metadata is not None:
            payload["metadata"] = dict(metadata)
        return "/workspace/conversations", payload
    payload = {"input": input_value}
    if title is not None:
        payload["title"] = title
    if metadata is not None:
        payload["metadata"] = dict(metadata)
    return f"/os/agents/{_quote_seg(agent)}/runs", payload


def _build_workforce_create_payload(
    *,
    name: str,
    role: Optional[str],
    purpose: Optional[str],
    responsibilities: Optional[Sequence[str]],
    model_id: Optional[str],
    work_mode: str,
    connector_binding_ids: Optional[Sequence[str]],
    sharing: Optional[Mapping[str, Any]],
    unattended: Optional[bool],
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "name": name,
        "role": role or "Agent",
        "purpose": purpose or f"Managed agent {name}",
        "responsibilities": list(responsibilities) if responsibilities is not None else [],
        "workMode": work_mode,
        "connectorBindingIds": (
            list(connector_binding_ids) if connector_binding_ids is not None else []
        ),
    }
    if model_id is not None:
        payload["modelId"] = model_id
    if sharing is not None:
        payload["sharing"] = dict(sharing)
    if unattended is not None:
        payload["unattended"] = unattended
    return payload


def _approval_list_params(
    *, mode: str, conversation_id: Optional[str], status: Optional[str]
) -> Tuple[str, Dict[str, str]]:
    params: Dict[str, str] = {}
    if mode == "studio":
        if conversation_id:
            params["threadId"] = conversation_id
        if status:
            params["status"] = status
        return "/studio/v1/approvals", params

    if conversation_id:
        params["conversationId"] = conversation_id
    if status:
        lowered = status.lower()
        if lowered in ("decided", "resolved", "approved", "denied"):
            params["state"] = "decided"
        elif lowered == "pending":
            params["state"] = "pending"
        else:
            params["state"] = status
    return "/workspace/approvals", params


# ---------------------------------------------------------------------------
# Sync Sub-Clients
# ---------------------------------------------------------------------------


class FleetTriggersClient:
    """Synchronous sub-client for ``/workspace/triggers``."""

    def __init__(self, parent: "FleetClient") -> None:
        self._parent = parent

    def list(self, agent_id: Optional[str] = None) -> List[FleetTrigger]:
        params = {"agentId": agent_id} if agent_id else None
        data = self._parent._request_json("GET", "/workspace/triggers", params=params)
        return [
            FleetTrigger.model_validate(item)
            for item in _extract_list(data, "triggers")
        ]

    def create(self, agent_id: str) -> FleetTrigger:
        data = self._parent._request_json(
            "POST", "/workspace/triggers", json_body={"agentId": agent_id}
        )
        return _parse_trigger(data)

    def get(self, trigger_id: str) -> FleetTrigger:
        data = self._parent._request_json(
            "GET", f"/workspace/triggers/{_quote_seg(trigger_id)}"
        )
        return _parse_trigger(data)

    def fire(
        self,
        trigger_id: str,
        payload: Any,
        *,
        secret: str,
        event_id: Optional[str] = None,
        timestamp: Optional[int | str] = None,
    ) -> FleetTriggerReceipt:
        raw_body = _serialize_trigger_body(payload)
        resolved_event_id = event_id or f"evt_{uuid.uuid4().hex}"
        ts_str = str(int(time.time())) if timestamp is None else str(int(timestamp))
        signature = sign_trigger_payload(
            secret=secret,
            trigger_id=trigger_id,
            event_id=resolved_event_id,
            timestamp=ts_str,
            raw_body=raw_body,
        )
        headers = {
            "Content-Type": "application/json",
            "X-Omega-Event-ID": resolved_event_id,
            "X-Omega-Timestamp": ts_str,
            "X-Omega-Trigger-Signature": signature,
        }
        data = self._parent._request_json(
            "POST",
            f"/workspace/triggers/{_quote_seg(trigger_id)}/events",
            content=raw_body,
            headers=headers,
            include_auth=False,
            extra_secrets=(secret, signature),
        )
        return _parse_trigger_receipt(data)

    def receipts(self, trigger_id: str) -> List[FleetTriggerReceipt]:
        data = self._parent._request_json(
            "GET", f"/workspace/triggers/{_quote_seg(trigger_id)}/receipts"
        )
        return [
            FleetTriggerReceipt.model_validate(item)
            for item in _extract_list(data, "receipts")
        ]

    def rotate(
        self,
        trigger_id: str,
        previous_secret_grace_seconds: Optional[int] = None,
    ) -> FleetTrigger:
        body: Optional[Dict[str, Any]] = None
        if previous_secret_grace_seconds is not None:
            body = {"previousSecretGraceSeconds": previous_secret_grace_seconds}
        data = self._parent._request_json(
            "POST",
            f"/workspace/triggers/{_quote_seg(trigger_id)}/rotate",
            json_body=body,
        )
        return _parse_trigger(data)

    def revoke_previous_secret(self, trigger_id: str) -> FleetTrigger:
        data = self._parent._request_json(
            "DELETE",
            f"/workspace/triggers/{_quote_seg(trigger_id)}/previous-secret",
        )
        return _parse_trigger(data)

    def delete(self, trigger_id: str) -> Dict[str, Any]:
        data = self._parent._request_json(
            "DELETE", f"/workspace/triggers/{_quote_seg(trigger_id)}"
        )
        return data if isinstance(data, dict) else {"deleted": True, "id": trigger_id}


class FleetSchedulesClient:
    """Synchronous sub-client for ``/workspace/schedules`` (and Studio ``/studio/v1/crons``)."""

    def __init__(self, parent: "FleetClient") -> None:
        self._parent = parent

    def list(self) -> List[FleetSchedule]:
        path = (
            "/studio/v1/crons"
            if self._parent._effective_mode() == "studio"
            else "/workspace/schedules"
        )
        data = self._parent._request_json("GET", path)
        return [
            FleetSchedule.model_validate(item)
            for item in _extract_list(data, "schedules", "crons")
        ]

    def create(
        self,
        prompt: str,
        cadence: Any,
        *,
        title: Optional[str] = None,
        enabled: bool = True,
        idempotency_key: Optional[str] = None,
        kind: Optional[str] = None,
        automation: Optional[Mapping[str, Any]] = None,
        agent_id: Optional[str] = None,
    ) -> FleetSchedule:
        key = idempotency_key or f"sched_{uuid.uuid4().hex}"
        headers = {"Idempotency-Key": key}
        if self._parent._effective_mode() == "studio":
            body: Dict[str, Any] = {
                "schedule": cadence,
                "input": prompt,
                "paused": not enabled,
            }
            if agent_id is not None:
                body["entry"] = agent_id
            data = self._parent._request_json(
                "POST", "/studio/v1/crons", json_body=body, headers=headers
            )
            return _parse_schedule(data)

        body = {
            "prompt": prompt,
            "cadence": cadence,
            "enabled": enabled,
        }
        if title is not None:
            body["title"] = title
        if kind is not None:
            body["kind"] = kind
        if automation is not None:
            body["automation"] = dict(automation)
        data = self._parent._request_json(
            "POST", "/workspace/schedules", json_body=body, headers=headers
        )
        return _parse_schedule(data)

    def get(self, schedule_id: str) -> FleetSchedule:
        prefix = (
            "/studio/v1/crons"
            if self._parent._effective_mode() == "studio"
            else "/workspace/schedules"
        )
        data = self._parent._request_json(
            "GET", f"{prefix}/{_quote_seg(schedule_id)}"
        )
        return _parse_schedule(data)

    def update(self, schedule_id: str, **patch: Any) -> FleetSchedule:
        prefix = (
            "/studio/v1/crons"
            if self._parent._effective_mode() == "studio"
            else "/workspace/schedules"
        )
        data = self._parent._request_json(
            "PATCH", f"{prefix}/{_quote_seg(schedule_id)}", json_body=patch
        )
        return _parse_schedule(data)

    def run_now(
        self, schedule_id: str, *, idempotency_key: Optional[str] = None
    ) -> FleetRun:
        prefix = (
            "/studio/v1/crons"
            if self._parent._effective_mode() == "studio"
            else "/workspace/schedules"
        )
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        data = self._parent._request_json(
            "POST",
            f"{prefix}/{_quote_seg(schedule_id)}/run",
            json_body={},
            headers=headers,
        )
        return _parse_run(data)

    def delete(self, schedule_id: str) -> Dict[str, Any]:
        prefix = (
            "/studio/v1/crons"
            if self._parent._effective_mode() == "studio"
            else "/workspace/schedules"
        )
        data = self._parent._request_json(
            "DELETE", f"{prefix}/{_quote_seg(schedule_id)}"
        )
        return data if isinstance(data, dict) else {"deleted": True, "id": schedule_id}


class FleetBudgetsClient:
    """Synchronous sub-client for ``/workspace/cost-caps``."""

    def __init__(self, parent: "FleetClient") -> None:
        self._parent = parent

    def get(
        self,
        agent_id: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> FleetBudgetSnapshot:
        params: Dict[str, str] = {}
        if agent_id is not None:
            params["agentId"] = agent_id
        if run_id is not None:
            params["runId"] = run_id
        data = self._parent._request_json(
            "GET", "/workspace/cost-caps", params=params or None
        )
        return FleetBudgetSnapshot.model_validate(data if isinstance(data, dict) else {})

    def set(self, patch: Mapping[str, Any]) -> FleetBudgetSnapshot:
        body = _normalize_budget_patch(patch)
        data = self._parent._request_json(
            "PATCH",
            "/workspace/cost-caps",
            json_body=body,
            headers={"Content-Type": "application/json"},
        )
        return FleetBudgetSnapshot.model_validate(data if isinstance(data, dict) else {})


# ---------------------------------------------------------------------------
# Async Sub-Clients
# ---------------------------------------------------------------------------


class AsyncFleetTriggersClient:
    """Asynchronous sub-client for ``/workspace/triggers``."""

    def __init__(self, parent: "AsyncFleetClient") -> None:
        self._parent = parent

    async def list(self, agent_id: Optional[str] = None) -> List[FleetTrigger]:
        params = {"agentId": agent_id} if agent_id else None
        data = await self._parent._request_json(
            "GET", "/workspace/triggers", params=params
        )
        return [
            FleetTrigger.model_validate(item)
            for item in _extract_list(data, "triggers")
        ]

    async def create(self, agent_id: str) -> FleetTrigger:
        data = await self._parent._request_json(
            "POST", "/workspace/triggers", json_body={"agentId": agent_id}
        )
        return _parse_trigger(data)

    async def get(self, trigger_id: str) -> FleetTrigger:
        data = await self._parent._request_json(
            "GET", f"/workspace/triggers/{_quote_seg(trigger_id)}"
        )
        return _parse_trigger(data)

    async def fire(
        self,
        trigger_id: str,
        payload: Any,
        *,
        secret: str,
        event_id: Optional[str] = None,
        timestamp: Optional[int | str] = None,
    ) -> FleetTriggerReceipt:
        raw_body = _serialize_trigger_body(payload)
        resolved_event_id = event_id or f"evt_{uuid.uuid4().hex}"
        ts_str = str(int(time.time())) if timestamp is None else str(int(timestamp))
        signature = sign_trigger_payload(
            secret=secret,
            trigger_id=trigger_id,
            event_id=resolved_event_id,
            timestamp=ts_str,
            raw_body=raw_body,
        )
        headers = {
            "Content-Type": "application/json",
            "X-Omega-Event-ID": resolved_event_id,
            "X-Omega-Timestamp": ts_str,
            "X-Omega-Trigger-Signature": signature,
        }
        data = await self._parent._request_json(
            "POST",
            f"/workspace/triggers/{_quote_seg(trigger_id)}/events",
            content=raw_body,
            headers=headers,
            include_auth=False,
            extra_secrets=(secret, signature),
        )
        return _parse_trigger_receipt(data)

    async def receipts(self, trigger_id: str) -> List[FleetTriggerReceipt]:
        data = await self._parent._request_json(
            "GET", f"/workspace/triggers/{_quote_seg(trigger_id)}/receipts"
        )
        return [
            FleetTriggerReceipt.model_validate(item)
            for item in _extract_list(data, "receipts")
        ]

    async def rotate(
        self,
        trigger_id: str,
        previous_secret_grace_seconds: Optional[int] = None,
    ) -> FleetTrigger:
        body: Optional[Dict[str, Any]] = None
        if previous_secret_grace_seconds is not None:
            body = {"previousSecretGraceSeconds": previous_secret_grace_seconds}
        data = await self._parent._request_json(
            "POST",
            f"/workspace/triggers/{_quote_seg(trigger_id)}/rotate",
            json_body=body,
        )
        return _parse_trigger(data)

    async def revoke_previous_secret(self, trigger_id: str) -> FleetTrigger:
        data = await self._parent._request_json(
            "DELETE",
            f"/workspace/triggers/{_quote_seg(trigger_id)}/previous-secret",
        )
        return _parse_trigger(data)

    async def delete(self, trigger_id: str) -> Dict[str, Any]:
        data = await self._parent._request_json(
            "DELETE", f"/workspace/triggers/{_quote_seg(trigger_id)}"
        )
        return data if isinstance(data, dict) else {"deleted": True, "id": trigger_id}


class AsyncFleetSchedulesClient:
    """Asynchronous sub-client for ``/workspace/schedules`` (and Studio ``/studio/v1/crons``)."""

    def __init__(self, parent: "AsyncFleetClient") -> None:
        self._parent = parent

    async def list(self) -> List[FleetSchedule]:
        path = (
            "/studio/v1/crons"
            if self._parent._effective_mode() == "studio"
            else "/workspace/schedules"
        )
        data = await self._parent._request_json("GET", path)
        return [
            FleetSchedule.model_validate(item)
            for item in _extract_list(data, "schedules", "crons")
        ]

    async def create(
        self,
        prompt: str,
        cadence: Any,
        *,
        title: Optional[str] = None,
        enabled: bool = True,
        idempotency_key: Optional[str] = None,
        kind: Optional[str] = None,
        automation: Optional[Mapping[str, Any]] = None,
        agent_id: Optional[str] = None,
    ) -> FleetSchedule:
        key = idempotency_key or f"sched_{uuid.uuid4().hex}"
        headers = {"Idempotency-Key": key}
        if self._parent._effective_mode() == "studio":
            body: Dict[str, Any] = {
                "schedule": cadence,
                "input": prompt,
                "paused": not enabled,
            }
            if agent_id is not None:
                body["entry"] = agent_id
            data = await self._parent._request_json(
                "POST", "/studio/v1/crons", json_body=body, headers=headers
            )
            return _parse_schedule(data)

        body = {
            "prompt": prompt,
            "cadence": cadence,
            "enabled": enabled,
        }
        if title is not None:
            body["title"] = title
        if kind is not None:
            body["kind"] = kind
        if automation is not None:
            body["automation"] = dict(automation)
        data = await self._parent._request_json(
            "POST", "/workspace/schedules", json_body=body, headers=headers
        )
        return _parse_schedule(data)

    async def get(self, schedule_id: str) -> FleetSchedule:
        prefix = (
            "/studio/v1/crons"
            if self._parent._effective_mode() == "studio"
            else "/workspace/schedules"
        )
        data = await self._parent._request_json(
            "GET", f"{prefix}/{_quote_seg(schedule_id)}"
        )
        return _parse_schedule(data)

    async def update(self, schedule_id: str, **patch: Any) -> FleetSchedule:
        prefix = (
            "/studio/v1/crons"
            if self._parent._effective_mode() == "studio"
            else "/workspace/schedules"
        )
        data = await self._parent._request_json(
            "PATCH", f"{prefix}/{_quote_seg(schedule_id)}", json_body=patch
        )
        return _parse_schedule(data)

    async def run_now(
        self, schedule_id: str, *, idempotency_key: Optional[str] = None
    ) -> FleetRun:
        prefix = (
            "/studio/v1/crons"
            if self._parent._effective_mode() == "studio"
            else "/workspace/schedules"
        )
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        data = await self._parent._request_json(
            "POST",
            f"{prefix}/{_quote_seg(schedule_id)}/run",
            json_body={},
            headers=headers,
        )
        return _parse_run(data)

    async def delete(self, schedule_id: str) -> Dict[str, Any]:
        prefix = (
            "/studio/v1/crons"
            if self._parent._effective_mode() == "studio"
            else "/workspace/schedules"
        )
        data = await self._parent._request_json(
            "DELETE", f"{prefix}/{_quote_seg(schedule_id)}"
        )
        return data if isinstance(data, dict) else {"deleted": True, "id": schedule_id}


class AsyncFleetBudgetsClient:
    """Asynchronous sub-client for ``/workspace/cost-caps``."""

    def __init__(self, parent: "AsyncFleetClient") -> None:
        self._parent = parent

    async def get(
        self,
        agent_id: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> FleetBudgetSnapshot:
        params: Dict[str, str] = {}
        if agent_id is not None:
            params["agentId"] = agent_id
        if run_id is not None:
            params["runId"] = run_id
        data = await self._parent._request_json(
            "GET", "/workspace/cost-caps", params=params or None
        )
        return FleetBudgetSnapshot.model_validate(data if isinstance(data, dict) else {})

    async def set(self, patch: Mapping[str, Any]) -> FleetBudgetSnapshot:
        body = _normalize_budget_patch(patch)
        data = await self._parent._request_json(
            "PATCH",
            "/workspace/cost-caps",
            json_body=body,
            headers={"Content-Type": "application/json"},
        )
        return FleetBudgetSnapshot.model_validate(data if isinstance(data, dict) else {})


# ---------------------------------------------------------------------------
# Sync FleetClient
# ---------------------------------------------------------------------------


class FleetClient:
    """Synchronous client for Omega Console, Workforce, and Core Agent Server fleets."""

    def __init__(
        self,
        url: Optional[str] = None,
        api_key: Optional[str] = None,
        *,
        mode: FleetMode = "auto",
        timeout: float = 45.0,
        max_retries: int = 2,
        headers: Optional[Mapping[str, str]] = None,
        transport: Optional[httpx.BaseTransport] = None,
        org_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        http_client: Optional[httpx.Client] = None,
        poll_interval: float = 0.25,
        retry_base_delay: float = 0.25,
    ) -> None:
        if mode not in _VALID_MODES:
            raise ValueError(
                f"Invalid mode {mode!r}; expected one of {sorted(_VALID_MODES)}"
            )
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")

        self.url: str = _resolve_url(url, transport=transport)
        self._api_key: Optional[str] = _resolve_api_key(api_key)
        self.mode: FleetMode = mode
        self._resolved_mode: Optional[FleetMode] = None if mode == "auto" else mode
        self.timeout: float = float(timeout)
        self.max_retries: int = int(max_retries)
        self._poll_interval: float = float(poll_interval)
        self._retry_base_delay: float = float(retry_base_delay)
        self._default_headers: Dict[str, str] = _build_default_headers(
            self._api_key, headers, org_id, workspace_id
        )

        self._owns_http: bool = http_client is None
        if http_client is not None:
            self._http = http_client
        else:
            client_kwargs: Dict[str, Any] = {
                "base_url": self.url,
                "timeout": self.timeout,
                "follow_redirects": False,
            }
            if transport is not None:
                client_kwargs["transport"] = transport
            self._http = httpx.Client(**client_kwargs)

        self.triggers = FleetTriggersClient(self)
        self.schedules = FleetSchedulesClient(self)
        self.budgets = FleetBudgetsClient(self)

    @property
    def fleet(self) -> "FleetClient":
        return self

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> "FleetClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _effective_mode(self) -> FleetMode:
        return self._resolved_mode or self.mode

    def _compose_headers(
        self,
        extra: Optional[Mapping[str, str]] = None,
        *,
        include_auth: bool = True,
    ) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for k, v in self._default_headers.items():
            if not include_auth and k.lower() == "authorization":
                continue
            out[k] = v
        if extra:
            for k, v in extra.items():
                existing = next((ek for ek in out if ek.lower() == k.lower()), None)
                if existing is not None:
                    del out[existing]
                out[k] = v
        return out

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        json_body: Any = None,
        content: Optional[bytes] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
        include_auth: bool = True,
        extra_secrets: Iterable[str] = (),
    ) -> Any:
        req_headers = self._compose_headers(headers, include_auth=include_auth)
        secrets = _collect_secrets(self._api_key, req_headers, extra_secrets)
        req_timeout = self.timeout if timeout is None else timeout
        url = path if path.startswith(("http://", "https://")) else f"{self.url}{path}"

        attempt = 0
        while True:
            response: Optional[httpx.Response] = None
            try:
                kwargs: Dict[str, Any] = {
                    "headers": req_headers,
                    "timeout": req_timeout,
                }
                if params:
                    kwargs["params"] = {
                        k: v for k, v in params.items() if v is not None
                    }
                if content is not None:
                    kwargs["content"] = content
                elif json_body is not None:
                    kwargs["json"] = json_body

                response = self._http.request(method, url, **kwargs)
            except httpx.TimeoutException as exc:
                if _can_retry(method, req_headers, None, attempt, self.max_retries):
                    delay = _retry_delay(attempt, None, self._retry_base_delay)
                    if delay > 0:
                        time.sleep(delay)
                    attempt += 1
                    continue
                raise FleetError(
                    status_code=408,
                    code="timeout",
                    message=mask_secrets(str(exc) or "Request timed out", secrets),
                    secrets=secrets,
                ) from exc
            except httpx.HTTPError as exc:
                if _can_retry(method, req_headers, None, attempt, self.max_retries):
                    delay = _retry_delay(attempt, None, self._retry_base_delay)
                    if delay > 0:
                        time.sleep(delay)
                    attempt += 1
                    continue
                raise FleetError(
                    status_code=None,
                    code="connection_error",
                    message=mask_secrets(str(exc) or "HTTP connection failed", secrets),
                    secrets=secrets,
                ) from exc

            if response.status_code >= 400:
                if _can_retry(
                    method, req_headers, response.status_code, attempt, self.max_retries
                ):
                    delay = _retry_delay(attempt, response, self._retry_base_delay)
                    if delay > 0:
                        time.sleep(delay)
                    attempt += 1
                    continue
                raise error_from_response(response, extra_secrets=secrets)

            if response.status_code == 204 or not response.content:
                return {}
            try:
                return response.json()
            except ValueError:
                return {"raw": response.text}

    # --- Agent Registry & Lifecycle ---

    def list(self, include_archived: bool = False) -> List[FleetAgent]:
        mode = self._effective_mode()
        if mode == "studio":
            data = self._request_json("GET", "/studio/v1/entries")
            return [
                _parse_agent(item)
                for item in _extract_list(data, "entries", "agents")
            ]
        if mode == "workspace":
            data = self._request_json("GET", "/workspace/workforce")
            return [_parse_agent(item) for item in _extract_list(data, "agents")]

        params = {"includeArchived": "true"} if include_archived else None
        try:
            data = self._request_json("GET", "/os/agents", params=params)
            if self.mode == "auto":
                self._resolved_mode = "console"
            return [_parse_agent(item) for item in _extract_list(data, "agents")]
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            try:
                data = self._request_json("GET", "/workspace/workforce")
                self._resolved_mode = "workspace"
                return [_parse_agent(item) for item in _extract_list(data, "agents")]
            except FleetError as exc2:
                if not _is_route_missing_error(exc2):
                    raise
                data = self._request_json("GET", "/studio/v1/entries")
                self._resolved_mode = "studio"
                return [
                    _parse_agent(item)
                    for item in _extract_list(data, "entries", "agents")
                ]

    def get(self, agent: str) -> FleetAgent:
        mode = self._effective_mode()
        seg = _quote_seg(agent)
        if mode == "studio":
            return _parse_agent(self._request_json("GET", f"/studio/v1/entries/{seg}"))
        if mode == "workspace":
            return _parse_agent(
                self._request_json("GET", f"/workspace/workforce/agents/{seg}")
            )
        try:
            return _parse_agent(self._request_json("GET", f"/os/agents/{seg}"))
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            try:
                return _parse_agent(
                    self._request_json("GET", f"/workspace/workforce/agents/{seg}")
                )
            except FleetError as exc2:
                if not _is_route_missing_error(exc2) or _is_workspace_envelope_error(exc2):
                    raise
                return _parse_agent(
                    self._request_json("GET", f"/studio/v1/entries/{seg}")
                )

    def create(
        self,
        name: Optional[str] = None,
        markdown: Optional[str] = None,
        role: Optional[str] = None,
        purpose: Optional[str] = None,
        responsibilities: Optional[Sequence[str]] = None,
        model_id: Optional[str] = None,
        *,
        work_mode: str = "on_demand",
        connector_binding_ids: Optional[Sequence[str]] = None,
        sharing: Optional[Mapping[str, Any]] = None,
        unattended: Optional[bool] = None,
        idempotency_key: Optional[str] = None,
    ) -> FleetAgent:
        if not markdown and not name:
            raise FleetValidationError(
                400,
                "validation",
                "Provide `markdown` or `name` when creating an agent.",
            )
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        mode = self._effective_mode()

        if mode == "studio":
            raise FleetValidationError(
                400,
                "unsupported_in_studio_mode",
                "Studio mode serves project entries and does not create managed agents over HTTP.",
            )

        if mode == "workspace":
            if not name:
                raise FleetValidationError(
                    400,
                    "validation",
                    "Workspace mode requires `name` when creating an agent.",
                )
            payload = _build_workforce_create_payload(
                name=name,
                role=role,
                purpose=purpose,
                responsibilities=responsibilities,
                model_id=model_id,
                work_mode=work_mode,
                connector_binding_ids=connector_binding_ids,
                sharing=sharing,
                unattended=unattended,
            )
            data = self._request_json(
                "POST", "/workspace/workforce/agents", json_body=payload, headers=headers
            )
            return _parse_agent(data)

        if mode == "console" and self.mode == "console":
            md = markdown or _render_agent_markdown(
                name=name or "agent",
                role=role,
                purpose=purpose,
                responsibilities=responsibilities,
                model_id=model_id,
            )
            data = self._request_json(
                "POST", "/os/agents", json_body={"markdown": md}, headers=headers
            )
            return _parse_agent(data)

        if markdown is not None:
            data = self._request_json(
                "POST", "/os/agents", json_body={"markdown": markdown}, headers=headers
            )
            return _parse_agent(data)

        # mode == "auto" without markdown: prefer Workforce when structured fields are given.
        has_workforce_fields = any(
            v is not None
            for v in (role, purpose, responsibilities, connector_binding_ids, sharing, unattended)
        )
        if has_workforce_fields and name:
            payload = _build_workforce_create_payload(
                name=name,
                role=role,
                purpose=purpose,
                responsibilities=responsibilities,
                model_id=model_id,
                work_mode=work_mode,
                connector_binding_ids=connector_binding_ids,
                sharing=sharing,
                unattended=unattended,
            )
            try:
                data = self._request_json(
                    "POST",
                    "/workspace/workforce/agents",
                    json_body=payload,
                    headers=headers,
                )
                return _parse_agent(data)
            except FleetError as exc:
                if not _is_route_missing_error(exc):
                    raise

        md = _render_agent_markdown(
            name=name or "agent",
            role=role,
            purpose=purpose,
            responsibilities=responsibilities,
            model_id=model_id,
        )
        data = self._request_json(
            "POST", "/os/agents", json_body={"markdown": md}, headers=headers
        )
        return _parse_agent(data)

    def deploy(
        self, agent: str, *, idempotency_key: Optional[str] = None
    ) -> FleetAgent:
        seg = _quote_seg(agent)
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        mode = self._effective_mode()
        if mode == "studio":
            return _parse_agent(self._request_json("GET", f"/studio/v1/entries/{seg}"))
        if mode == "workspace":
            data = self._request_json(
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "start"},
                headers=headers,
            )
            return _parse_agent(data)
        try:
            data = self._request_json(
                "POST", f"/os/agents/{seg}/deploy", json_body={}, headers=headers
            )
            return _parse_agent(data)
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            data = self._request_json(
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "start"},
                headers=headers,
            )
            return _parse_agent(data)

    # --- Runs & Streaming ---

    def _start_run(
        self,
        agent: str,
        input_value: Any,
        *,
        title: Optional[str],
        metadata: Optional[Mapping[str, Any]],
        idempotency_key: Optional[str],
        surface: InvokeSurface,
        prefer_async: bool,
        timeout: Optional[float] = None,
    ) -> Tuple[FleetRun, str]:
        req_headers: Dict[str, str] = {}
        if idempotency_key:
            req_headers["Idempotency-Key"] = idempotency_key

        effective = surface if surface != "auto" else self._effective_mode()
        if effective in ("studio", "workspace", "console"):
            if effective == "studio" and prefer_async:
                req_headers["Prefer"] = "respond-async"
            path, payload = _build_start_payload(
                effective, agent, input_value, title=title, metadata=metadata
            )
            data = self._request_json(
                "POST", path, json_body=payload, headers=req_headers, timeout=timeout
            )
            return _parse_run(data, default_agent=agent), effective

        # Auto surface resolution: Console -> Workspace -> Studio.
        path, payload = _build_start_payload(
            "console", agent, input_value, title=title, metadata=metadata
        )
        try:
            data = self._request_json(
                "POST", path, json_body=payload, headers=req_headers, timeout=timeout
            )
            return _parse_run(data, default_agent=agent), "console"
        except FleetError as exc:
            if not _is_route_missing_error(exc):
                raise
            ws_path, ws_payload = _build_start_payload(
                "workspace", agent, input_value, title=title, metadata=metadata
            )
            try:
                data = self._request_json(
                    "POST",
                    ws_path,
                    json_body=ws_payload,
                    headers=req_headers,
                    timeout=timeout,
                )
                return _parse_run(data, default_agent=agent), "workspace"
            except FleetError as exc2:
                if not _is_route_missing_error(exc2) or _is_workspace_envelope_error(
                    exc2
                ):
                    raise
                studio_headers = dict(req_headers)
                if prefer_async:
                    studio_headers["Prefer"] = "respond-async"
                st_path, st_payload = _build_start_payload(
                    "studio", agent, input_value, title=title, metadata=metadata
                )
                data = self._request_json(
                    "POST",
                    st_path,
                    json_body=st_payload,
                    headers=studio_headers,
                    timeout=timeout,
                )
                return _parse_run(data, default_agent=agent), "studio"

    def invoke(
        self,
        agent: str,
        input: Any,
        *,
        title: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        wait: bool = True,
        async_run: bool = False,
        idempotency_key: Optional[str] = None,
        timeout: Optional[float] = None,
        surface: InvokeSurface = "auto",
    ) -> FleetRun:
        should_wait = wait and not async_run
        run, used_surface = self._start_run(
            agent,
            input,
            title=title,
            metadata=metadata,
            idempotency_key=idempotency_key,
            surface=surface,
            prefer_async=not should_wait,
            timeout=timeout,
        )
        if not should_wait or not run.id or run.is_terminal or run.is_waiting:
            return run

        deadline_seconds = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + deadline_seconds
        sleep_s = max(0.01, self._poll_interval)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FleetError(
                    status_code=408,
                    code="run_timeout",
                    message=f"Run {run.id} did not finish within {deadline_seconds}s.",
                )
            time.sleep(min(sleep_s, remaining))
            sleep_s = min(sleep_s * 1.5, 1.0)
            poll_timeout = max(0.05, deadline - time.monotonic())
            if used_surface == "studio":
                data = self._request_json(
                    "GET",
                    f"/studio/v1/runs/{_quote_seg(run.id)}",
                    timeout=poll_timeout,
                )
                run = _parse_run(data, default_agent=agent)
            elif used_surface == "console":
                data = self._request_json(
                    "GET",
                    f"/os/agents/{_quote_seg(agent)}/runs/{_quote_seg(run.id)}",
                    timeout=poll_timeout,
                )
                run = _parse_run(data, default_agent=agent)
            else:
                data = self._request_json(
                    "GET",
                    f"/workspace/conversations/{_quote_seg(run.id)}",
                    timeout=poll_timeout,
                )
                run = _parse_run(data, default_agent=agent)
            if run.is_terminal or run.is_waiting:
                return run

    def stream_run(
        self,
        run_id: str,
        *,
        agent: Optional[str] = None,
        last_event_id: Optional[str | int] = None,
        surface: InvokeSurface = "auto",
    ) -> Iterator[FleetEvent]:
        effective = surface if surface != "auto" else self._effective_mode()
        if effective == "studio":
            path = f"/studio/v1/runs/{_quote_seg(run_id)}/stream"
        elif effective == "console" and agent:
            path = f"/os/agents/{_quote_seg(agent)}/runs/{_quote_seg(run_id)}/events"
        else:
            path = f"/workspace/conversations/{_quote_seg(run_id)}/events"

        sse_headers = self._compose_headers(
            {
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
                **(
                    {"Last-Event-ID": str(last_event_id)}
                    if last_event_id is not None
                    else {}
                ),
            }
        )
        secrets = _collect_secrets(self._api_key, sse_headers)
        url = f"{self.url}{path}"
        decoder = _SSEDecoder(run_id=run_id)

        try:
            with self._http.stream(
                "GET", url, headers=sse_headers, timeout=self.timeout
            ) as response:
                if response.status_code >= 400:
                    response.read()
                    raise error_from_response(response, extra_secrets=secrets)
                for line in response.iter_lines():
                    event = decoder.feed_line(line)
                    if event is not None:
                        yield event
                        if event.type == "done":
                            return
                tail = decoder.flush()
                if tail is not None:
                    yield tail
        except httpx.HTTPError as exc:
            raise FleetError(
                status_code=None,
                code="stream_error",
                message=mask_secrets(str(exc) or "SSE stream failed", secrets),
                secrets=secrets,
            ) from exc

    def stream(
        self,
        agent: str,
        input: Any,
        *,
        title: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        idempotency_key: Optional[str] = None,
        last_event_id: Optional[str | int] = None,
        surface: InvokeSurface = "auto",
    ) -> Iterator[FleetEvent]:
        run, used_surface = self._start_run(
            agent,
            input,
            title=title,
            metadata=metadata,
            idempotency_key=idempotency_key,
            surface=surface,
            prefer_async=True,
        )
        events_path = _events_path_for_surface(used_surface, agent, run.id)
        sse_headers = self._compose_headers(
            {
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
                **(
                    {"Last-Event-ID": str(last_event_id)}
                    if last_event_id is not None
                    else {}
                ),
            }
        )
        secrets = _collect_secrets(self._api_key, sse_headers)
        url = f"{self.url}{events_path}"
        decoder = _SSEDecoder(run_id=run.id)

        try:
            with self._http.stream(
                "GET", url, headers=sse_headers, timeout=self.timeout
            ) as response:
                if response.status_code >= 400:
                    response.read()
                    raise error_from_response(response, extra_secrets=secrets)
                for line in response.iter_lines():
                    event = decoder.feed_line(line)
                    if event is not None:
                        yield event
                        if event.type == "done":
                            return
                tail = decoder.flush()
                if tail is not None:
                    yield tail
        except httpx.HTTPError as exc:
            raise FleetError(
                status_code=None,
                code="stream_error",
                message=mask_secrets(str(exc) or "SSE stream failed", secrets),
                secrets=secrets,
            ) from exc

    def runs(
        self,
        agent: Optional[str] = None,
        *,
        status: Optional[str] = None,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
    ) -> List[FleetRun]:
        mode = self._effective_mode()
        params: Dict[str, Any] = {}
        if status is not None:
            params["status"] = status
        if limit is not None:
            params["limit"] = limit
        if cursor is not None:
            params["cursor"] = cursor

        if mode == "studio":
            if agent is not None:
                params["entry"] = agent
            data = self._request_json("GET", "/studio/v1/runs", params=params)
            return [
                _parse_run(item, default_agent=agent)
                for item in _extract_list(data, "runs")
            ]

        if agent is None:
            data = self._request_json(
                "GET", "/workspace/conversations", params=params
            )
            return [
                _parse_run(item)
                for item in _extract_list(data, "conversations", "runs")
            ]

        seg = _quote_seg(agent)
        if mode == "workspace":
            data = self._request_json(
                "GET", f"/workspace/workforce/agents/{seg}/runs", params=params
            )
            return [
                _parse_run(item, default_agent=agent)
                for item in _extract_list(data, "runs", "conversations")
            ]

        try:
            data = self._request_json(
                "GET", f"/os/agents/{seg}/runs", params=params
            )
            return [
                _parse_run(item, default_agent=agent)
                for item in _extract_list(data, "runs", "conversations")
            ]
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            ws_params = dict(params)
            ws_params["agentId"] = agent
            data = self._request_json(
                "GET", "/workspace/conversations", params=ws_params
            )
            return [
                _parse_run(item, default_agent=agent)
                for item in _extract_list(data, "conversations", "runs")
            ]

    def get_run(self, run_id: str, *, agent: Optional[str] = None) -> FleetRun:
        mode = self._effective_mode()
        rseg = _quote_seg(run_id)
        if mode == "studio":
            return _parse_run(
                self._request_json("GET", f"/studio/v1/runs/{rseg}"),
                default_agent=agent,
            )
        if agent is not None:
            aseg = _quote_seg(agent)
            if mode == "workspace":
                return _parse_run(
                    self._request_json(
                        "GET", f"/workspace/workforce/agents/{aseg}/runs/{rseg}"
                    ),
                    default_agent=agent,
                )
            try:
                return _parse_run(
                    self._request_json("GET", f"/os/agents/{aseg}/runs/{rseg}"),
                    default_agent=agent,
                )
            except FleetError as exc:
                if self.mode != "auto" or not _is_route_missing_error(exc):
                    raise
        return _parse_run(
            self._request_json("GET", f"/workspace/conversations/{rseg}"),
            default_agent=agent,
        )

    def logs(
        self,
        run_id: str,
        *,
        since: Optional[str | int] = None,
        limit: Optional[int] = None,
    ) -> List[FleetLogEntry]:
        mode = self._effective_mode()
        rseg = _quote_seg(run_id)
        params: Dict[str, Any] = {}
        if since is not None:
            params["since"] = since
        if limit is not None:
            params["limit"] = limit

        if mode == "studio":
            for path in (
                f"/studio/v1/runs/{rseg}/calls",
                f"/studio/v1/runs/{rseg}/trace",
                f"/studio/v1/runs/{rseg}",
            ):
                try:
                    data = self._request_json("GET", path, params=params or None)
                    return _parse_log_entries(data, since=since, limit=limit)
                except FleetError as exc:
                    if not _is_route_missing_error(exc) or path.endswith(f"/{rseg}"):
                        raise
            return []

        candidates = (
            f"/workspace/conversations/{rseg}/transcript",
            f"/workspace/conversations/{rseg}/logs",
            f"/workspace/conversations/{rseg}",
        )
        for idx, path in enumerate(candidates):
            try:
                data = self._request_json("GET", path, params=params or None)
                return _parse_log_entries(data, since=since, limit=limit)
            except FleetError as exc:
                if not _is_route_missing_error(exc) or idx == len(candidates) - 1:
                    raise
        return []

    def fork(
        self,
        run_id: str,
        *,
        step: Optional[int] = None,
        up_to_message_id: Optional[str] = None,
        checkpoint_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> FleetForkResult:
        """Copy a run up to a point, without changing the run itself.

        On the console the new conversation holds everything up to and including ``up_to_message_id`` (the ``id`` of
        an entry in ``get_run(run_id).messages``), or everything when it is left out. A question and its answer are
        copied together, whichever of the two you name. An agent server starts a new run from one of the run's
        checkpoints: ``step`` is a step of the run (1 is the first, its input) and ``checkpoint_id`` a checkpoint
        from ``get_run(run_id).checkpoints``. Arguments the server does not take are refused before anything is sent,
        and a message or step that the run does not have before anything is copied.
        """
        surface = _fork_surface(
            self._effective_mode(),
            step=step,
            up_to_message_id=up_to_message_id,
            checkpoint_id=checkpoint_id,
        )
        rseg = _quote_seg(run_id)
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        body: Dict[str, Any] = {}
        if surface == "studio":
            if step is not None:
                run = self._request_json("GET", f"/studio/v1/runs/{rseg}")
                checkpoint_id = _checkpoint_at(run, run_id, step)
            body["checkpointId"] = checkpoint_id
            headers["Prefer"] = "respond-async"
            path = f"/studio/v1/runs/{rseg}/fork"
        else:
            if up_to_message_id is not None:
                run = self._request_json("GET", f"/workspace/conversations/{rseg}")
                body["upToMessageId"] = _fork_message(run, run_id, up_to_message_id)
            path = f"/workspace/conversations/{rseg}/fork"
        data = self._request_json("POST", path, json_body=body, headers=headers)
        return _parse_fork_result(
            data,
            source_run_id=run_id,
            step=step,
            up_to_message_id=up_to_message_id,
        )

    def rewind(
        self,
        run_id: str,
        *,
        step: Optional[int] = None,
        up_to_message_id: Optional[str] = None,
        checkpoint_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> FleetForkResult:
        """:meth:`fork` with a point to go back to, which is required here."""
        _require_fork_point(step, up_to_message_id, checkpoint_id)
        return self.fork(
            run_id,
            step=step,
            up_to_message_id=up_to_message_id,
            checkpoint_id=checkpoint_id,
            idempotency_key=idempotency_key,
        )

    # --- Approvals ---

    def approvals(
        self,
        *,
        conversation_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[FleetApproval]:
        path, params = _approval_list_params(
            mode=self._effective_mode(),
            conversation_id=conversation_id,
            status=status,
        )
        data = self._request_json("GET", path, params=params or None)
        return [
            FleetApproval.model_validate(item)
            for item in _extract_list(data, "approvals", "pending", "decided")
        ]

    def approve(
        self,
        approval_id: str,
        *,
        reason: str = "",
        arguments: Optional[Mapping[str, Any]] = None,
        idempotency_key: Optional[str] = None,
    ) -> FleetApprovalDecision:
        body: Dict[str, Any] = {"decision": "approve"}
        if reason and reason.strip():
            body["reason"] = reason
        if arguments is not None:
            body["arguments"] = dict(arguments)
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        seg = _quote_seg(approval_id)
        path = (
            f"/studio/v1/approvals/{seg}/decide"
            if self._effective_mode() == "studio"
            else f"/workspace/approvals/{seg}"
        )
        data = self._request_json("POST", path, json_body=body, headers=headers)
        return _parse_approval_decision(
            data, approval_id=approval_id, default_decision="approve"
        )

    def reject(
        self,
        approval_id: str,
        *,
        reason: str,
        idempotency_key: Optional[str] = None,
    ) -> FleetApprovalDecision:
        body: Dict[str, Any] = {"decision": "deny", "reason": reason}
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        seg = _quote_seg(approval_id)
        path = (
            f"/studio/v1/approvals/{seg}/decide"
            if self._effective_mode() == "studio"
            else f"/workspace/approvals/{seg}"
        )
        data = self._request_json("POST", path, json_body=body, headers=headers)
        return _parse_approval_decision(
            data, approval_id=approval_id, default_decision="deny"
        )

    # --- Control (Pause / Resume) ---

    def pause(
        self,
        target: str,
        *,
        target_kind: str = "agent",
        reason: Optional[str] = None,
    ) -> FleetControlResult:
        if target_kind not in _VALID_TARGET_KINDS:
            raise FleetValidationError(
                400,
                "validation",
                f"target_kind must be one of {sorted(_VALID_TARGET_KINDS)}",
            )
        seg = _quote_seg(target)
        mode = self._effective_mode()
        body: Dict[str, Any] = {"reason": reason} if reason is not None else {}

        if mode == "studio":
            data = self._request_json(
                "POST", f"/studio/v1/runs/{seg}/pause", json_body=body
            )
            return _parse_control_result(
                data,
                action="pause",
                target=target,
                target_kind=target_kind,
                reason=reason,
            )

        if target_kind in ("run", "conversation"):
            data = self._request_json(
                "POST", f"/workspace/conversations/{seg}/pause", json_body=body
            )
            return _parse_control_result(
                data,
                action="pause",
                target=target,
                target_kind=target_kind,
                reason=reason,
            )

        if mode == "workspace":
            data = self._request_json(
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "pause"},
            )
            return _parse_control_result(
                data, action="pause", target=target, target_kind="agent", reason=reason
            )

        try:
            data = self._request_json(
                "POST", f"/os/agents/{seg}/pause", json_body=body
            )
            return _parse_control_result(
                data, action="pause", target=target, target_kind="agent", reason=reason
            )
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            data = self._request_json(
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "pause"},
            )
            return _parse_control_result(
                data, action="pause", target=target, target_kind="agent", reason=reason
            )

    def resume(
        self,
        target: str,
        *,
        target_kind: str = "agent",
        reason: Optional[str] = None,
    ) -> FleetControlResult:
        if target_kind not in _VALID_TARGET_KINDS:
            raise FleetValidationError(
                400,
                "validation",
                f"target_kind must be one of {sorted(_VALID_TARGET_KINDS)}",
            )
        seg = _quote_seg(target)
        mode = self._effective_mode()
        body: Dict[str, Any] = {"reason": reason} if reason is not None else {}

        if mode == "studio":
            data = self._request_json(
                "POST", f"/studio/v1/runs/{seg}/resume", json_body=body
            )
            return _parse_control_result(
                data,
                action="resume",
                target=target,
                target_kind=target_kind,
                reason=reason,
            )

        if target_kind in ("run", "conversation"):
            data = self._request_json(
                "POST", f"/workspace/conversations/{seg}/resume", json_body=body
            )
            return _parse_control_result(
                data,
                action="resume",
                target=target,
                target_kind=target_kind,
                reason=reason,
            )

        if mode == "workspace":
            data = self._request_json(
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "start"},
            )
            return _parse_control_result(
                data, action="resume", target=target, target_kind="agent", reason=reason
            )

        try:
            data = self._request_json(
                "POST", f"/os/agents/{seg}/resume", json_body=body
            )
            return _parse_control_result(
                data, action="resume", target=target, target_kind="agent", reason=reason
            )
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            data = self._request_json(
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "start"},
            )
            return _parse_control_result(
                data, action="resume", target=target, target_kind="agent", reason=reason
            )

    def delete(self, agent: str) -> Dict[str, Any]:
        seg = _quote_seg(agent)
        mode = self._effective_mode()
        if mode == "workspace":
            data = self._request_json("DELETE", f"/workspace/workforce/agents/{seg}")
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}
        if mode == "studio":
            data = self._request_json("DELETE", f"/studio/v1/runs/{seg}")
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}
        try:
            data = self._request_json("DELETE", f"/os/agents/{seg}")
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            data = self._request_json("DELETE", f"/workspace/workforce/agents/{seg}")
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}


# ---------------------------------------------------------------------------
# Async FleetClient
# ---------------------------------------------------------------------------


class AsyncFleetClient:
    """Asynchronous client for Omega Console, Workforce, and Core Agent Server fleets."""

    def __init__(
        self,
        url: Optional[str] = None,
        api_key: Optional[str] = None,
        *,
        mode: FleetMode = "auto",
        timeout: float = 45.0,
        max_retries: int = 2,
        headers: Optional[Mapping[str, str]] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        org_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        poll_interval: float = 0.25,
        retry_base_delay: float = 0.25,
    ) -> None:
        if mode not in _VALID_MODES:
            raise ValueError(
                f"Invalid mode {mode!r}; expected one of {sorted(_VALID_MODES)}"
            )
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")

        self.url: str = _resolve_url(url, transport=transport)
        self._api_key: Optional[str] = _resolve_api_key(api_key)
        self.mode: FleetMode = mode
        self._resolved_mode: Optional[FleetMode] = None if mode == "auto" else mode
        self.timeout: float = float(timeout)
        self.max_retries: int = int(max_retries)
        self._poll_interval: float = float(poll_interval)
        self._retry_base_delay: float = float(retry_base_delay)
        self._default_headers: Dict[str, str] = _build_default_headers(
            self._api_key, headers, org_id, workspace_id
        )

        self._owns_http: bool = http_client is None
        if http_client is not None:
            self._http = http_client
        else:
            client_kwargs: Dict[str, Any] = {
                "base_url": self.url,
                "timeout": self.timeout,
                "follow_redirects": False,
            }
            if transport is not None:
                client_kwargs["transport"] = transport
            self._http = httpx.AsyncClient(**client_kwargs)

        self.triggers = AsyncFleetTriggersClient(self)
        self.schedules = AsyncFleetSchedulesClient(self)
        self.budgets = AsyncFleetBudgetsClient(self)

    @property
    def fleet(self) -> "AsyncFleetClient":
        return self

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> "AsyncFleetClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    def _effective_mode(self) -> FleetMode:
        return self._resolved_mode or self.mode

    def _compose_headers(
        self,
        extra: Optional[Mapping[str, str]] = None,
        *,
        include_auth: bool = True,
    ) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for k, v in self._default_headers.items():
            if not include_auth and k.lower() == "authorization":
                continue
            out[k] = v
        if extra:
            for k, v in extra.items():
                existing = next((ek for ek in out if ek.lower() == k.lower()), None)
                if existing is not None:
                    del out[existing]
                out[k] = v
        return out

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        json_body: Any = None,
        content: Optional[bytes] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
        include_auth: bool = True,
        extra_secrets: Iterable[str] = (),
    ) -> Any:
        req_headers = self._compose_headers(headers, include_auth=include_auth)
        secrets = _collect_secrets(self._api_key, req_headers, extra_secrets)
        req_timeout = self.timeout if timeout is None else timeout
        url = path if path.startswith(("http://", "https://")) else f"{self.url}{path}"

        attempt = 0
        while True:
            response: Optional[httpx.Response] = None
            try:
                kwargs: Dict[str, Any] = {
                    "headers": req_headers,
                    "timeout": req_timeout,
                }
                if params:
                    kwargs["params"] = {
                        k: v for k, v in params.items() if v is not None
                    }
                if content is not None:
                    kwargs["content"] = content
                elif json_body is not None:
                    kwargs["json"] = json_body

                response = await self._http.request(method, url, **kwargs)
            except httpx.TimeoutException as exc:
                if _can_retry(method, req_headers, None, attempt, self.max_retries):
                    delay = _retry_delay(attempt, None, self._retry_base_delay)
                    if delay > 0:
                        await asyncio.sleep(delay)
                    attempt += 1
                    continue
                raise FleetError(
                    status_code=408,
                    code="timeout",
                    message=mask_secrets(str(exc) or "Request timed out", secrets),
                    secrets=secrets,
                ) from exc
            except httpx.HTTPError as exc:
                if _can_retry(method, req_headers, None, attempt, self.max_retries):
                    delay = _retry_delay(attempt, None, self._retry_base_delay)
                    if delay > 0:
                        await asyncio.sleep(delay)
                    attempt += 1
                    continue
                raise FleetError(
                    status_code=None,
                    code="connection_error",
                    message=mask_secrets(str(exc) or "HTTP connection failed", secrets),
                    secrets=secrets,
                ) from exc

            if response.status_code >= 400:
                if _can_retry(
                    method, req_headers, response.status_code, attempt, self.max_retries
                ):
                    delay = _retry_delay(attempt, response, self._retry_base_delay)
                    if delay > 0:
                        await asyncio.sleep(delay)
                    attempt += 1
                    continue
                raise error_from_response(response, extra_secrets=secrets)

            if response.status_code == 204 or not response.content:
                return {}
            try:
                return response.json()
            except ValueError:
                return {"raw": response.text}

    # --- Agent Registry & Lifecycle ---

    async def list(self, include_archived: bool = False) -> List[FleetAgent]:
        mode = self._effective_mode()
        if mode == "studio":
            data = await self._request_json("GET", "/studio/v1/entries")
            return [
                _parse_agent(item)
                for item in _extract_list(data, "entries", "agents")
            ]
        if mode == "workspace":
            data = await self._request_json("GET", "/workspace/workforce")
            return [_parse_agent(item) for item in _extract_list(data, "agents")]

        params = {"includeArchived": "true"} if include_archived else None
        try:
            data = await self._request_json("GET", "/os/agents", params=params)
            if self.mode == "auto":
                self._resolved_mode = "console"
            return [_parse_agent(item) for item in _extract_list(data, "agents")]
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            try:
                data = await self._request_json("GET", "/workspace/workforce")
                self._resolved_mode = "workspace"
                return [_parse_agent(item) for item in _extract_list(data, "agents")]
            except FleetError as exc2:
                if not _is_route_missing_error(exc2):
                    raise
                data = await self._request_json("GET", "/studio/v1/entries")
                self._resolved_mode = "studio"
                return [
                    _parse_agent(item)
                    for item in _extract_list(data, "entries", "agents")
                ]

    async def get(self, agent: str) -> FleetAgent:
        mode = self._effective_mode()
        seg = _quote_seg(agent)
        if mode == "studio":
            return _parse_agent(
                await self._request_json("GET", f"/studio/v1/entries/{seg}")
            )
        if mode == "workspace":
            return _parse_agent(
                await self._request_json("GET", f"/workspace/workforce/agents/{seg}")
            )
        try:
            return _parse_agent(await self._request_json("GET", f"/os/agents/{seg}"))
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            try:
                return _parse_agent(
                    await self._request_json(
                        "GET", f"/workspace/workforce/agents/{seg}"
                    )
                )
            except FleetError as exc2:
                if not _is_route_missing_error(exc2) or _is_workspace_envelope_error(
                    exc2
                ):
                    raise
                return _parse_agent(
                    await self._request_json("GET", f"/studio/v1/entries/{seg}")
                )

    async def create(
        self,
        name: Optional[str] = None,
        markdown: Optional[str] = None,
        role: Optional[str] = None,
        purpose: Optional[str] = None,
        responsibilities: Optional[Sequence[str]] = None,
        model_id: Optional[str] = None,
        *,
        work_mode: str = "on_demand",
        connector_binding_ids: Optional[Sequence[str]] = None,
        sharing: Optional[Mapping[str, Any]] = None,
        unattended: Optional[bool] = None,
        idempotency_key: Optional[str] = None,
    ) -> FleetAgent:
        if not markdown and not name:
            raise FleetValidationError(
                400,
                "validation",
                "Provide `markdown` or `name` when creating an agent.",
            )
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        mode = self._effective_mode()

        if mode == "studio":
            raise FleetValidationError(
                400,
                "unsupported_in_studio_mode",
                "Studio mode serves project entries and does not create managed agents over HTTP.",
            )

        if mode == "workspace":
            if not name:
                raise FleetValidationError(
                    400,
                    "validation",
                    "Workspace mode requires `name` when creating an agent.",
                )
            payload = _build_workforce_create_payload(
                name=name,
                role=role,
                purpose=purpose,
                responsibilities=responsibilities,
                model_id=model_id,
                work_mode=work_mode,
                connector_binding_ids=connector_binding_ids,
                sharing=sharing,
                unattended=unattended,
            )
            data = await self._request_json(
                "POST", "/workspace/workforce/agents", json_body=payload, headers=headers
            )
            return _parse_agent(data)

        if mode == "console" and self.mode == "console":
            md = markdown or _render_agent_markdown(
                name=name or "agent",
                role=role,
                purpose=purpose,
                responsibilities=responsibilities,
                model_id=model_id,
            )
            data = await self._request_json(
                "POST", "/os/agents", json_body={"markdown": md}, headers=headers
            )
            return _parse_agent(data)

        if markdown is not None:
            data = await self._request_json(
                "POST", "/os/agents", json_body={"markdown": markdown}, headers=headers
            )
            return _parse_agent(data)

        has_workforce_fields = any(
            v is not None
            for v in (role, purpose, responsibilities, connector_binding_ids, sharing, unattended)
        )
        if has_workforce_fields and name:
            payload = _build_workforce_create_payload(
                name=name,
                role=role,
                purpose=purpose,
                responsibilities=responsibilities,
                model_id=model_id,
                work_mode=work_mode,
                connector_binding_ids=connector_binding_ids,
                sharing=sharing,
                unattended=unattended,
            )
            try:
                data = await self._request_json(
                    "POST",
                    "/workspace/workforce/agents",
                    json_body=payload,
                    headers=headers,
                )
                return _parse_agent(data)
            except FleetError as exc:
                if not _is_route_missing_error(exc):
                    raise

        md = _render_agent_markdown(
            name=name or "agent",
            role=role,
            purpose=purpose,
            responsibilities=responsibilities,
            model_id=model_id,
        )
        data = await self._request_json(
            "POST", "/os/agents", json_body={"markdown": md}, headers=headers
        )
        return _parse_agent(data)

    async def deploy(
        self, agent: str, *, idempotency_key: Optional[str] = None
    ) -> FleetAgent:
        seg = _quote_seg(agent)
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        mode = self._effective_mode()
        if mode == "studio":
            return _parse_agent(
                await self._request_json("GET", f"/studio/v1/entries/{seg}")
            )
        if mode == "workspace":
            data = await self._request_json(
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "start"},
                headers=headers,
            )
            return _parse_agent(data)
        try:
            data = await self._request_json(
                "POST", f"/os/agents/{seg}/deploy", json_body={}, headers=headers
            )
            return _parse_agent(data)
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            data = await self._request_json(
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "start"},
                headers=headers,
            )
            return _parse_agent(data)

    # --- Runs & Streaming ---

    async def _start_run(
        self,
        agent: str,
        input_value: Any,
        *,
        title: Optional[str],
        metadata: Optional[Mapping[str, Any]],
        idempotency_key: Optional[str],
        surface: InvokeSurface,
        prefer_async: bool,
        timeout: Optional[float] = None,
    ) -> Tuple[FleetRun, str]:
        req_headers: Dict[str, str] = {}
        if idempotency_key:
            req_headers["Idempotency-Key"] = idempotency_key

        effective = surface if surface != "auto" else self._effective_mode()
        if effective in ("studio", "workspace", "console"):
            if effective == "studio" and prefer_async:
                req_headers["Prefer"] = "respond-async"
            path, payload = _build_start_payload(
                effective, agent, input_value, title=title, metadata=metadata
            )
            data = await self._request_json(
                "POST", path, json_body=payload, headers=req_headers, timeout=timeout
            )
            return _parse_run(data, default_agent=agent), effective

        path, payload = _build_start_payload(
            "console", agent, input_value, title=title, metadata=metadata
        )
        try:
            data = await self._request_json(
                "POST", path, json_body=payload, headers=req_headers, timeout=timeout
            )
            return _parse_run(data, default_agent=agent), "console"
        except FleetError as exc:
            if not _is_route_missing_error(exc):
                raise
            ws_path, ws_payload = _build_start_payload(
                "workspace", agent, input_value, title=title, metadata=metadata
            )
            try:
                data = await self._request_json(
                    "POST",
                    ws_path,
                    json_body=ws_payload,
                    headers=req_headers,
                    timeout=timeout,
                )
                return _parse_run(data, default_agent=agent), "workspace"
            except FleetError as exc2:
                if not _is_route_missing_error(exc2) or _is_workspace_envelope_error(
                    exc2
                ):
                    raise
                studio_headers = dict(req_headers)
                if prefer_async:
                    studio_headers["Prefer"] = "respond-async"
                st_path, st_payload = _build_start_payload(
                    "studio", agent, input_value, title=title, metadata=metadata
                )
                data = await self._request_json(
                    "POST",
                    st_path,
                    json_body=st_payload,
                    headers=studio_headers,
                    timeout=timeout,
                )
                return _parse_run(data, default_agent=agent), "studio"

    async def invoke(
        self,
        agent: str,
        input: Any,
        *,
        title: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        wait: bool = True,
        async_run: bool = False,
        idempotency_key: Optional[str] = None,
        timeout: Optional[float] = None,
        surface: InvokeSurface = "auto",
    ) -> FleetRun:
        should_wait = wait and not async_run
        run, used_surface = await self._start_run(
            agent,
            input,
            title=title,
            metadata=metadata,
            idempotency_key=idempotency_key,
            surface=surface,
            prefer_async=not should_wait,
            timeout=timeout,
        )
        if not should_wait or not run.id or run.is_terminal or run.is_waiting:
            return run

        deadline_seconds = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + deadline_seconds
        sleep_s = max(0.01, self._poll_interval)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FleetError(
                    status_code=408,
                    code="run_timeout",
                    message=f"Run {run.id} did not finish within {deadline_seconds}s.",
                )
            await asyncio.sleep(min(sleep_s, remaining))
            sleep_s = min(sleep_s * 1.5, 1.0)
            poll_timeout = max(0.05, deadline - time.monotonic())
            if used_surface == "studio":
                data = await self._request_json(
                    "GET",
                    f"/studio/v1/runs/{_quote_seg(run.id)}",
                    timeout=poll_timeout,
                )
                run = _parse_run(data, default_agent=agent)
            elif used_surface == "console":
                data = await self._request_json(
                    "GET",
                    f"/os/agents/{_quote_seg(agent)}/runs/{_quote_seg(run.id)}",
                    timeout=poll_timeout,
                )
                run = _parse_run(data, default_agent=agent)
            else:
                data = await self._request_json(
                    "GET",
                    f"/workspace/conversations/{_quote_seg(run.id)}",
                    timeout=poll_timeout,
                )
                run = _parse_run(data, default_agent=agent)
            if run.is_terminal or run.is_waiting:
                return run

    async def stream_run(
        self,
        run_id: str,
        *,
        agent: Optional[str] = None,
        last_event_id: Optional[str | int] = None,
        surface: InvokeSurface = "auto",
    ) -> AsyncIterator[FleetEvent]:
        effective = surface if surface != "auto" else self._effective_mode()
        if effective == "studio":
            path = f"/studio/v1/runs/{_quote_seg(run_id)}/stream"
        elif effective == "console" and agent:
            path = f"/os/agents/{_quote_seg(agent)}/runs/{_quote_seg(run_id)}/events"
        else:
            path = f"/workspace/conversations/{_quote_seg(run_id)}/events"

        sse_headers = self._compose_headers(
            {
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
                **(
                    {"Last-Event-ID": str(last_event_id)}
                    if last_event_id is not None
                    else {}
                ),
            }
        )
        secrets = _collect_secrets(self._api_key, sse_headers)
        url = f"{self.url}{path}"
        decoder = _SSEDecoder(run_id=run_id)

        try:
            async with self._http.stream(
                "GET", url, headers=sse_headers, timeout=self.timeout
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    raise error_from_response(response, extra_secrets=secrets)
                async for line in response.aiter_lines():
                    event = decoder.feed_line(line)
                    if event is not None:
                        yield event
                        if event.type == "done":
                            return
                tail = decoder.flush()
                if tail is not None:
                    yield tail
        except httpx.HTTPError as exc:
            raise FleetError(
                status_code=None,
                code="stream_error",
                message=mask_secrets(str(exc) or "SSE stream failed", secrets),
                secrets=secrets,
            ) from exc

    async def stream(
        self,
        agent: str,
        input: Any,
        *,
        title: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        idempotency_key: Optional[str] = None,
        last_event_id: Optional[str | int] = None,
        surface: InvokeSurface = "auto",
    ) -> AsyncIterator[FleetEvent]:
        run, used_surface = await self._start_run(
            agent,
            input,
            title=title,
            metadata=metadata,
            idempotency_key=idempotency_key,
            surface=surface,
            prefer_async=True,
        )
        events_path = _events_path_for_surface(used_surface, agent, run.id)
        sse_headers = self._compose_headers(
            {
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
                **(
                    {"Last-Event-ID": str(last_event_id)}
                    if last_event_id is not None
                    else {}
                ),
            }
        )
        secrets = _collect_secrets(self._api_key, sse_headers)
        url = f"{self.url}{events_path}"
        decoder = _SSEDecoder(run_id=run.id)

        try:
            async with self._http.stream(
                "GET", url, headers=sse_headers, timeout=self.timeout
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    raise error_from_response(response, extra_secrets=secrets)
                async for line in response.aiter_lines():
                    event = decoder.feed_line(line)
                    if event is not None:
                        yield event
                        if event.type == "done":
                            return
                tail = decoder.flush()
                if tail is not None:
                    yield tail
        except httpx.HTTPError as exc:
            raise FleetError(
                status_code=None,
                code="stream_error",
                message=mask_secrets(str(exc) or "SSE stream failed", secrets),
                secrets=secrets,
            ) from exc

    async def runs(
        self,
        agent: Optional[str] = None,
        *,
        status: Optional[str] = None,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
    ) -> List[FleetRun]:
        mode = self._effective_mode()
        params: Dict[str, Any] = {}
        if status is not None:
            params["status"] = status
        if limit is not None:
            params["limit"] = limit
        if cursor is not None:
            params["cursor"] = cursor

        if mode == "studio":
            if agent is not None:
                params["entry"] = agent
            data = await self._request_json("GET", "/studio/v1/runs", params=params)
            return [
                _parse_run(item, default_agent=agent)
                for item in _extract_list(data, "runs")
            ]

        if agent is None:
            data = await self._request_json(
                "GET", "/workspace/conversations", params=params
            )
            return [
                _parse_run(item)
                for item in _extract_list(data, "conversations", "runs")
            ]

        seg = _quote_seg(agent)
        if mode == "workspace":
            data = await self._request_json(
                "GET", f"/workspace/workforce/agents/{seg}/runs", params=params
            )
            return [
                _parse_run(item, default_agent=agent)
                for item in _extract_list(data, "runs", "conversations")
            ]

        try:
            data = await self._request_json(
                "GET", f"/os/agents/{seg}/runs", params=params
            )
            return [
                _parse_run(item, default_agent=agent)
                for item in _extract_list(data, "runs", "conversations")
            ]
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            ws_params = dict(params)
            ws_params["agentId"] = agent
            data = await self._request_json(
                "GET", "/workspace/conversations", params=ws_params
            )
            return [
                _parse_run(item, default_agent=agent)
                for item in _extract_list(data, "conversations", "runs")
            ]

    async def get_run(self, run_id: str, *, agent: Optional[str] = None) -> FleetRun:
        mode = self._effective_mode()
        rseg = _quote_seg(run_id)
        if mode == "studio":
            return _parse_run(
                await self._request_json("GET", f"/studio/v1/runs/{rseg}"),
                default_agent=agent,
            )
        if agent is not None:
            aseg = _quote_seg(agent)
            if mode == "workspace":
                return _parse_run(
                    await self._request_json(
                        "GET", f"/workspace/workforce/agents/{aseg}/runs/{rseg}"
                    ),
                    default_agent=agent,
                )
            try:
                return _parse_run(
                    await self._request_json("GET", f"/os/agents/{aseg}/runs/{rseg}"),
                    default_agent=agent,
                )
            except FleetError as exc:
                if self.mode != "auto" or not _is_route_missing_error(exc):
                    raise
        return _parse_run(
            await self._request_json("GET", f"/workspace/conversations/{rseg}"),
            default_agent=agent,
        )

    async def logs(
        self,
        run_id: str,
        *,
        since: Optional[str | int] = None,
        limit: Optional[int] = None,
    ) -> List[FleetLogEntry]:
        mode = self._effective_mode()
        rseg = _quote_seg(run_id)
        params: Dict[str, Any] = {}
        if since is not None:
            params["since"] = since
        if limit is not None:
            params["limit"] = limit

        if mode == "studio":
            for path in (
                f"/studio/v1/runs/{rseg}/calls",
                f"/studio/v1/runs/{rseg}/trace",
                f"/studio/v1/runs/{rseg}",
            ):
                try:
                    data = await self._request_json("GET", path, params=params or None)
                    return _parse_log_entries(data, since=since, limit=limit)
                except FleetError as exc:
                    if not _is_route_missing_error(exc) or path.endswith(f"/{rseg}"):
                        raise
            return []

        candidates = (
            f"/workspace/conversations/{rseg}/transcript",
            f"/workspace/conversations/{rseg}/logs",
            f"/workspace/conversations/{rseg}",
        )
        for idx, path in enumerate(candidates):
            try:
                data = await self._request_json("GET", path, params=params or None)
                return _parse_log_entries(data, since=since, limit=limit)
            except FleetError as exc:
                if not _is_route_missing_error(exc) or idx == len(candidates) - 1:
                    raise
        return []

    async def fork(
        self,
        run_id: str,
        *,
        step: Optional[int] = None,
        up_to_message_id: Optional[str] = None,
        checkpoint_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> FleetForkResult:
        """Copy a run up to a point, without changing the run itself. See :meth:`FleetClient.fork`."""
        surface = _fork_surface(
            self._effective_mode(),
            step=step,
            up_to_message_id=up_to_message_id,
            checkpoint_id=checkpoint_id,
        )
        rseg = _quote_seg(run_id)
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        body: Dict[str, Any] = {}
        if surface == "studio":
            if step is not None:
                run = await self._request_json("GET", f"/studio/v1/runs/{rseg}")
                checkpoint_id = _checkpoint_at(run, run_id, step)
            body["checkpointId"] = checkpoint_id
            headers["Prefer"] = "respond-async"
            path = f"/studio/v1/runs/{rseg}/fork"
        else:
            if up_to_message_id is not None:
                run = await self._request_json("GET", f"/workspace/conversations/{rseg}")
                body["upToMessageId"] = _fork_message(run, run_id, up_to_message_id)
            path = f"/workspace/conversations/{rseg}/fork"
        data = await self._request_json("POST", path, json_body=body, headers=headers)
        return _parse_fork_result(
            data,
            source_run_id=run_id,
            step=step,
            up_to_message_id=up_to_message_id,
        )

    async def rewind(
        self,
        run_id: str,
        *,
        step: Optional[int] = None,
        up_to_message_id: Optional[str] = None,
        checkpoint_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> FleetForkResult:
        """:meth:`fork` with a point to go back to, which is required here."""
        _require_fork_point(step, up_to_message_id, checkpoint_id)
        return await self.fork(
            run_id,
            step=step,
            up_to_message_id=up_to_message_id,
            checkpoint_id=checkpoint_id,
            idempotency_key=idempotency_key,
        )

    # --- Approvals ---

    async def approvals(
        self,
        *,
        conversation_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[FleetApproval]:
        path, params = _approval_list_params(
            mode=self._effective_mode(),
            conversation_id=conversation_id,
            status=status,
        )
        data = await self._request_json("GET", path, params=params or None)
        return [
            FleetApproval.model_validate(item)
            for item in _extract_list(data, "approvals", "pending", "decided")
        ]

    async def approve(
        self,
        approval_id: str,
        *,
        reason: str = "",
        arguments: Optional[Mapping[str, Any]] = None,
        idempotency_key: Optional[str] = None,
    ) -> FleetApprovalDecision:
        body: Dict[str, Any] = {"decision": "approve"}
        if reason and reason.strip():
            body["reason"] = reason
        if arguments is not None:
            body["arguments"] = dict(arguments)
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        seg = _quote_seg(approval_id)
        path = (
            f"/studio/v1/approvals/{seg}/decide"
            if self._effective_mode() == "studio"
            else f"/workspace/approvals/{seg}"
        )
        data = await self._request_json("POST", path, json_body=body, headers=headers)
        return _parse_approval_decision(
            data, approval_id=approval_id, default_decision="approve"
        )

    async def reject(
        self,
        approval_id: str,
        *,
        reason: str,
        idempotency_key: Optional[str] = None,
    ) -> FleetApprovalDecision:
        body: Dict[str, Any] = {"decision": "deny", "reason": reason}
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        seg = _quote_seg(approval_id)
        path = (
            f"/studio/v1/approvals/{seg}/decide"
            if self._effective_mode() == "studio"
            else f"/workspace/approvals/{seg}"
        )
        data = await self._request_json("POST", path, json_body=body, headers=headers)
        return _parse_approval_decision(
            data, approval_id=approval_id, default_decision="deny"
        )

    # --- Control (Pause / Resume) ---

    async def pause(
        self,
        target: str,
        *,
        target_kind: str = "agent",
        reason: Optional[str] = None,
    ) -> FleetControlResult:
        if target_kind not in _VALID_TARGET_KINDS:
            raise FleetValidationError(
                400,
                "validation",
                f"target_kind must be one of {sorted(_VALID_TARGET_KINDS)}",
            )
        seg = _quote_seg(target)
        mode = self._effective_mode()
        body: Dict[str, Any] = {"reason": reason} if reason is not None else {}

        if mode == "studio":
            data = await self._request_json(
                "POST", f"/studio/v1/runs/{seg}/pause", json_body=body
            )
            return _parse_control_result(
                data,
                action="pause",
                target=target,
                target_kind=target_kind,
                reason=reason,
            )

        if target_kind in ("run", "conversation"):
            data = await self._request_json(
                "POST", f"/workspace/conversations/{seg}/pause", json_body=body
            )
            return _parse_control_result(
                data,
                action="pause",
                target=target,
                target_kind=target_kind,
                reason=reason,
            )

        if mode == "workspace":
            data = await self._request_json(
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "pause"},
            )
            return _parse_control_result(
                data, action="pause", target=target, target_kind="agent", reason=reason
            )

        try:
            data = await self._request_json(
                "POST", f"/os/agents/{seg}/pause", json_body=body
            )
            return _parse_control_result(
                data, action="pause", target=target, target_kind="agent", reason=reason
            )
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            data = await self._request_json(
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "pause"},
            )
            return _parse_control_result(
                data, action="pause", target=target, target_kind="agent", reason=reason
            )

    async def resume(
        self,
        target: str,
        *,
        target_kind: str = "agent",
        reason: Optional[str] = None,
    ) -> FleetControlResult:
        if target_kind not in _VALID_TARGET_KINDS:
            raise FleetValidationError(
                400,
                "validation",
                f"target_kind must be one of {sorted(_VALID_TARGET_KINDS)}",
            )
        seg = _quote_seg(target)
        mode = self._effective_mode()
        body: Dict[str, Any] = {"reason": reason} if reason is not None else {}

        if mode == "studio":
            data = await self._request_json(
                "POST", f"/studio/v1/runs/{seg}/resume", json_body=body
            )
            return _parse_control_result(
                data,
                action="resume",
                target=target,
                target_kind=target_kind,
                reason=reason,
            )

        if target_kind in ("run", "conversation"):
            data = await self._request_json(
                "POST", f"/workspace/conversations/{seg}/resume", json_body=body
            )
            return _parse_control_result(
                data,
                action="resume",
                target=target,
                target_kind=target_kind,
                reason=reason,
            )

        if mode == "workspace":
            data = await self._request_json(
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "start"},
            )
            return _parse_control_result(
                data, action="resume", target=target, target_kind="agent", reason=reason
            )

        try:
            data = await self._request_json(
                "POST", f"/os/agents/{seg}/resume", json_body=body
            )
            return _parse_control_result(
                data, action="resume", target=target, target_kind="agent", reason=reason
            )
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            data = await self._request_json(
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "start"},
            )
            return _parse_control_result(
                data, action="resume", target=target, target_kind="agent", reason=reason
            )

    async def delete(self, agent: str) -> Dict[str, Any]:
        seg = _quote_seg(agent)
        mode = self._effective_mode()
        if mode == "workspace":
            data = await self._request_json(
                "DELETE", f"/workspace/workforce/agents/{seg}"
            )
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}
        if mode == "studio":
            data = await self._request_json("DELETE", f"/studio/v1/runs/{seg}")
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}
        try:
            data = await self._request_json("DELETE", f"/os/agents/{seg}")
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            data = await self._request_json(
                "DELETE", f"/workspace/workforce/agents/{seg}"
            )
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}


__all__ = [
    "AsyncFleetBudgetsClient",
    "AsyncFleetClient",
    "AsyncFleetSchedulesClient",
    "AsyncFleetTriggersClient",
    "FleetBudgetsClient",
    "FleetClient",
    "FleetMode",
    "FleetSchedulesClient",
    "FleetTriggersClient",
    "InvokeSurface",
    "sign_trigger_payload",
]
