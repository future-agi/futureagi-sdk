"""Sync ``FleetClient`` and async ``AsyncFleetClient`` for Omega Console and Agent Server."""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import functools
import hmac
import json
import os
import random
import re
import struct
import time
import uuid
from datetime import datetime
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Literal,
    Mapping,
    Optional,
    TypeVar,
    Sequence,
    Tuple,
    Union,
)
from urllib.parse import quote

import httpx

from fi.utils import _http_guard as _guard
from fi.utils._timeouts import limit_connect, seconds_and_connect_limit

from .errors import (
    SET_BOTH,
    FleetError,
    FleetNotFoundError,
    FleetValidationError,
    error_from_response,
    is_error_answer,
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
    FleetRunPage,
    FleetSchedule,
    FleetTrigger,
    FleetTriggerReceipt,
)
from ._times import time_of

FleetMode = Literal["auto", "console", "workspace", "studio"]
InvokeSurface = Literal["auto", "console", "workspace", "studio"]

_VALID_MODES = frozenset({"auto", "console", "workspace", "studio"})
_VALID_TARGET_KINDS = frozenset({"agent", "run", "conversation"})
_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
_IDEMPOTENT_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_DEFAULT_FLEET_URL = "http://127.0.0.1:4100"
_TRANSPORT_URL = "http://fleet.local"  # stands in when only a transport is given; the transport knows where to connect
_COST_CAPS_PATCH_SCHEMA = "omega-ee/cost-caps-patch/v1"
_TRIGGER_PROTOCOL = "signed-webhook-v1"


def _judge_send(client: "FleetClient | AsyncFleetClient", url: str, headers: Mapping[str, str]) -> None:
    """Refuse to send a key over plain http to a public host. `stream` sends its events request to the URL its first
    request was judged for."""
    if client._refused is not None:
        raise client._refused.with_traceback(None)
    if client._uses_placeholder_url:
        return

    def error(message: str) -> FleetError:
        return FleetError(code=_guard.ERROR_CODE, message=message)

    # A client passed in may hold a key of its own.
    sent = [*getattr(client._http, "headers", {}).items(), *headers.items()]
    _guard.judge_self_hosted_send(client._http, url, sent, client._allow_insecure_http, error)


def _quote_seg(value: str) -> str:
    """``value`` as one segment of a path. An empty one, ``.`` and ``..`` would reach another route."""
    text = "" if value is None else str(value).strip()
    if text in ("", ".", ".."):
        raise FleetValidationError(
            400, "validation", f"{text!r} is not an id or name. Nothing was sent."
        )
    return quote(str(value), safe="")


def _header_value(name: str, value: Any) -> str:
    """``value`` as it is sent in a header, without the white space around it. An error never shows the value."""
    if not isinstance(value, (str, bytes)):
        raise FleetValidationError(
            400,
            "invalid_header",
            f"The value of {name} is {'None' if value is None else 'no text'}: pass a string, or leave the header out.",
        )
    text = (value.decode("latin-1") if isinstance(value, bytes) else value).strip()
    if not text.isascii() or any(ord(char) < 32 and char != "\t" or ord(char) == 127 for char in text):
        raise FleetValidationError(
            400,
            "invalid_header",
            f"The value of {name} cannot be sent in a header: it contains a line break, another control character "
            "or a character outside ASCII.",
        )
    return text


def _resolve_url(url: Optional[str], transport: Any = None) -> str:
    resolved = (url or "").strip() or _address_set()
    if not resolved:
        resolved = _TRANSPORT_URL if transport is not None else _DEFAULT_FLEET_URL
    return resolved.rstrip("/")


def _resolve_api_key(api_key: Optional[str]) -> Optional[str]:
    if api_key is not None:
        return api_key.strip() or None
    return (os.environ.get("OMEGA_API_KEY") or "").strip() or None


def _address_set() -> str:
    """The address in the environment, or an empty text."""
    found = (os.environ.get(name, "").strip() for name in ("OMEGA_CONSOLE_URL", "OMEGA_SERVER_URL"))
    return next(filter(None, found), "")


def fleet_of(client: Any, fleet_class: Any) -> Any:
    """``Client().fleet``. Tools read every attribute of a client, also for people who do not use Fleet, so what is
    wrong with the settings is raised by the first call and not here. The platform has another address and another key,
    so there is no default."""
    fleet = client._fleet_client
    if fleet is None or fleet._refused is not None:
        cfg = client._transport.config
        options: Dict[str, Any] = dict(max_retries=cfg.max_retries, allow_insecure_http=cfg.allow_insecure_http)
        try:
            if not _address_set():
                raise FleetValidationError(
                    400,
                    "missing_address",
                    "The address of the Future AGI platform does not work with `fi.fleet` yet. "
                    f"{SET_BOTH} Then read `client.fleet` again.",
                )
            seconds = httpx.Timeout(cfg.timeout).read  # the platform client also takes None and an httpx.Timeout
            if seconds is not None:
                options["timeout"] = seconds
            fleet = fleet_class(**options)
        except Exception as error:  # also what httpx says about the proxy and certificate settings of the environment
            # One that sends nothing and reads no settings. It is replaced when they are right.
            nowhere = httpx.MockTransport(lambda request: httpx.Response(503))
            fleet = fleet or fleet_class("http://missing.invalid", "", org_id="-", workspace_id="-", transport=nowhere)
            fleet._refused = error
        client._fleet_client = fleet
    return fleet


def _no_protocol(url: str, exc: Exception) -> str:
    """The sentence for an address that httpx cannot use and does not name, or an empty text."""
    if not isinstance(exc, httpx.UnsupportedProtocol):
        return ""
    return f"The address {url.rpartition('@')[2]!r} does not begin with http:// or https://."


def _connection_error(url: str, exc: Exception, secrets: Iterable[str]) -> FleetError:
    parts = httpx.URL(url)
    where = f"{parts.scheme}://{parts.netloc.decode('ascii')}"  # without a user name and password
    hint = f" {SET_BOTH}" if url == _DEFAULT_FLEET_URL else ""
    text = _no_protocol(url, exc) or f"{where}: {str(exc) or 'HTTP connection failed'}.{hint}"
    return FleetError(
        status_code=None,
        code="connection_error",
        message=mask_secrets(text, secrets),
        secrets=secrets,
    )


def _build_default_headers(
    api_key: Optional[str],
    headers: Optional[Mapping[str, str]],
    org_id: Optional[str],
    workspace_id: Optional[str],
) -> Dict[str, str]:
    merged: Dict[str, str] = {"Accept": "application/json"}
    if api_key:
        merged["Authorization"] = f"Bearer {_header_value('api_key', api_key)}"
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
    return {name: _header_value(name, value) for name, value in merged.items()}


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
    if not secret:
        raise FleetValidationError(
            400, "validation", "The `secret` of the trigger is empty, so nothing can be signed with it."
        )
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


def _yaml_text(value: str) -> str:
    """``value`` as one quoted YAML scalar, whatever is in it."""
    return json.dumps(str(value), ensure_ascii=False)


def _render_agent_markdown(
    *,
    name: str,
    role: Optional[str] = None,
    purpose: Optional[str] = None,
    responsibilities: Optional[Sequence[str]] = None,
    model_id: Optional[str] = None,
    unattended: Optional[bool] = None,
    instructions: Optional[str] = None,
) -> str:
    """An agent definition as the console reads it. ``name``, ``description`` and instructions are required there."""
    default = f"Managed Fleet agent `{name}`."
    lines = [
        "---",
        f"name: {_yaml_text(name)}",
        f"description: {_yaml_text(' '.join((purpose or role or default).split()))}",
    ]
    if model_id:
        lines.append(f"model: {_yaml_text(model_id)}")
    if unattended is not None:
        lines.extend(["approvals:", f"  unattended: {'true' if unattended else 'false'}"])
    lines.extend(["---", ""])
    if role:
        lines.extend([f"Role: {role}", ""])
    if purpose:
        lines.extend([purpose, ""])
    if instructions:
        lines.extend([instructions, ""])
    if responsibilities:
        lines.append("## Responsibilities")
        lines.extend(f"- {item}" for item in responsibilities)
        lines.append("")
    if not (role or purpose or instructions or responsibilities):
        lines.extend([default, ""])
    return "\n".join(lines)


def _is_route_missing_error(exc: FleetError) -> bool:
    """Whether another kind of route may answer: this one is not there, a gateway in front of the console does not pass
    it on, or it is not for the caller (``/os`` belongs to the operator of a console, ``/workspace`` to its users)."""
    return exc.status_code in (404, 405, 501) or (
        exc.status_code == 403 and exc.code in ("forbidden", "scope_denied", "route_not_allowed")
    )


def _says_no_agent_server(exc: FleetError) -> bool:
    """Whether a route of an agent server is not there. An agent server that has it names what is missing, or refuses."""
    return exc.code in ("scope_denied", "route_not_allowed") or (
        exc.status_code in (404, 405, 501) and exc.code != "entry_not_found"
    )


_Method = TypeVar("_Method", bound=Callable[..., Any])


def _knows_server(method: _Method) -> _Method:
    """With ``mode="auto"``, find out before the first such call whether an agent server answers: it has its own routes
    for ``method``. The parent of a sub-client is asked."""

    @functools.wraps(method)
    def call(self: Any, *args: Any, **kwargs: Any) -> Any:
        getattr(self, "_parent", self)._is_agent_server()
        return method(self, *args, **kwargs)

    return call  # type: ignore[return-value]


def _knows_server_async(method: _Method) -> _Method:
    """:func:`_knows_server` for a coroutine method."""

    @functools.wraps(method)
    async def call(self: Any, *args: Any, **kwargs: Any) -> Any:
        await getattr(self, "_parent", self)._is_agent_server()
        return await method(self, *args, **kwargs)

    return call  # type: ignore[return-value]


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
                "pendingApproval",
            ):
                if passthrough in data and passthrough not in merged:
                    merged[passthrough] = data[passthrough]
            if default_agent and not any(
                merged.get(k) for k in ("agentId", "agent_id", "agentName", "entry", "entryId")
            ):
                merged["agentId"] = default_agent
            return FleetRun.model_validate(merged)
        merged = dict(data)
        if default_agent and not any(
            merged.get(k) for k in ("agentId", "agent_id", "agentName", "entry", "entryId")
        ):
            merged["agentId"] = default_agent
        return FleetRun.model_validate(merged)
    return FleetRun(agent_id=default_agent)


def _parse_conversation(data: Any, agent: Optional[str]) -> FleetRun:
    """A run as the console lists it: a conversation, whose id is the id of the run."""
    run = _parse_run(data, default_agent=agent)
    run.conversation_id = run.conversation_id or run.id or None
    return run


def _run_of(agent: Optional[str], run: FleetRun) -> FleetRun:
    """``run``, refused when it is a run of another agent than the one asked for."""
    if agent is not None and run.agent_id != agent:
        raise FleetNotFoundError(
            404, "not_found", f"Run {run.id} is a run of {run.agent_id}, not of {agent}."
        )
    return run


def _run_list_requests(
    mode: str,
    agent: Optional[str],
    *,
    status: Optional[str],
    limit: Optional[int],
    cursor: Optional[str],
) -> List[Tuple[str, Dict[str, Any]]]:
    """Where to read a page of runs, in the order to try."""
    params: Dict[str, Any] = {"status": status, "limit": limit}
    if mode == "studio":  # pages by the number of runs to leave out
        return [("/studio/v1/runs", {**params, "entry": agent, "offset": cursor})]
    params["cursor"] = cursor
    requests = [("/workspace/conversations", {**params, "agentId": agent})]
    if agent is not None and mode != "workspace":
        requests.insert(0, (f"/os/agents/{_quote_seg(agent)}/runs", params))
    return requests


def _parse_run_page(data: Any, agent: Optional[str]) -> FleetRunPage:
    if isinstance(data, dict) and isinstance(data.get("conversations"), list):
        page = FleetRunPage(_parse_conversation(item, agent) for item in data["conversations"])
    else:
        page = FleetRunPage(_parse_run(item, default_agent=agent) for item in _extract_list(data, "runs"))
    if isinstance(data, dict):
        following = data.get("nextCursor", data.get("nextOffset"))
        page.next_cursor = None if following is None else str(following)
    return page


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


# How each server names the fields of `schedules.create` and `schedules.update`. Both answer a field that they do not
# have with an error that names it, so any other name is sent as it is.
_CONSOLE_SCHEDULE_FIELDS = {"agent_id": "agentId", "run_time_ms": "runTimeMs"}
_CRON_FIELDS = {"prompt": "input", "cadence": "schedule", "end_time": "endTime"}


def _schedule_fields(mode: str, given: Mapping[str, Any]) -> Dict[str, Any]:
    names = _CRON_FIELDS if mode == "studio" else _CONSOLE_SCHEDULE_FIELDS
    fields = {names.get(name, name): value for name, value in given.items()}
    if mode == "studio" and "enabled" in fields:
        enabled = fields.pop("enabled")
        # The server refuses a value that is not true or false, so it is not made one here.
        fields["paused"] = not enabled if isinstance(enabled, bool) else enabled
    return fields


def _new_schedule(
    mode: str, agent_id: Optional[str], given: Mapping[str, Any]
) -> Tuple[str, Dict[str, Any]]:
    """Where a schedule is created, and the body."""
    required = ("prompt", "cadence", "enabled")
    body = _schedule_fields(
        mode, {name: value for name, value in given.items() if value is not None or name in required}
    )
    if agent_id is not None:
        body["entry" if mode == "studio" else "agentId"] = agent_id
    return ("/studio/v1/crons" if mode == "studio" else "/workspace/schedules"), body


def _parse_fired_run(data: Any) -> FleetRun:
    """The run that ``run_now`` started. The console answers with the firing, which names its conversation."""
    firing = data.get("run") if isinstance(data, dict) else None
    if not isinstance(firing, dict) or "scheduleId" not in firing:
        return _parse_run(data)
    fields = {**firing, "id": firing.get("conversationId") or "", "firing_id": firing.get("id")}
    fields.setdefault("createdAt", firing.get("firedAt"))
    return FleetRun.model_validate(fields)


def _parse_approval_decision(
    data: Any, *, approval_id: str, default_decision: str
) -> FleetApprovalDecision:
    if isinstance(data, dict):
        inner = data.get("approval")
        merged = dict(inner) if isinstance(inner, dict) else dict(data)
        resolution, times = merged.get("resolution"), merged.get("times")
        if isinstance(resolution, dict):  # an agent server answers with the whole record
            merged.setdefault("decision", resolution.get("decision"))
            merged.setdefault("reason", resolution.get("reason"))
            merged.setdefault("decidedBy", resolution.get("actor"))
        if isinstance(times, dict):
            merged.setdefault("at", times.get("decidedAt"))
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


def _log_text(event: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """The level and the text of one event of a console run."""
    step, message = event.get("step"), event.get("message")
    if isinstance(step, dict):  # activity
        level = "error" if step.get("status") == "error" else "info"
        return level, f"{step.get('title')} ({step.get('status')})"
    if isinstance(message, dict):  # message_complete
        return "info", message.get("text")
    if isinstance(message, str):
        return ("error" if event.get("type") == "error" else "info"), message
    if "chunk" in event:  # activity_output
        return event.get("stream"), event["chunk"]
    for key in ("approval", "artifact"):
        if isinstance(event.get(key), dict):
            return "info", event[key].get("title") or event[key].get("name")
    return "info", event.get("decision") or event.get("status")


def _log_after(since: Any) -> int | datetime | None:
    """``since`` as the number of an entry or as a time."""
    if since is None:
        return None
    if isinstance(since, int) or (isinstance(since, str) and re.fullmatch(r"\s*-?\d+\s*", since)):
        after: int | datetime | None = int(since) if int(since) >= 0 else None
    else:
        after = time_of(since)
    if after is None:
        raise FleetValidationError(
            400,
            "validation",
            f"`since` is the `seq` of an entry or a time such as '2026-12-31T08:00:00Z', not {since!r}.",
        )
    return after


# The events so far in one answer that ends, instead of a stream that stays open. A run without new events makes the
# server wait for one; a second is the shortest it takes.
_LOG_QUERY = {"transport": "poll", "wait": "1000"}


def _log_headers(after: int | datetime | None) -> Dict[str, str]:
    headers = {"Accept": "text/event-stream"}
    if isinstance(after, int):
        headers["Last-Event-ID"] = str(after)
    return headers


def _console_log(
    data: Any, *, after: int | datetime | None, limit: Optional[int]
) -> List[FleetLogEntry]:
    """The entries in an answer of the events route of a run, which starts after the event number ``after``."""
    entries: List[FleetLogEntry] = []
    seq = after if isinstance(after, int) else 0
    text_of_events = data.get("raw") if isinstance(data, dict) else None
    for line in str(text_of_events or "").split("\n"):
        # Output of a running command comes without an id: it belongs to the event before it.
        if line.startswith("id:") and line[len("id:"):].strip().isdigit():
            seq = int(line[len("id:"):])
        if not line.startswith("data:"):
            continue
        try:
            event = json.loads(line[len("data:"):])
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        step = event.get("step")
        level, text = _log_text(event)
        entries.append(
            FleetLogEntry(
                id=event.get("id"),
                seq=seq,
                timestamp=event.get("at"),
                level=level,
                type=event.get("type"),
                message=text if isinstance(text, str) else None,
                step_id=step.get("id") if isinstance(step, dict) else event.get("stepId"),
                data=event,
            )
        )
    return _later_entries(entries, after, limit)


def _studio_log(
    run: Any, *, after: int | datetime | None, limit: Optional[int]
) -> List[FleetLogEntry]:
    """One entry for each step in the run of an agent server."""
    entries: List[FleetLogEntry] = []
    for number, step in enumerate(_extract_list(run, "steps"), start=1):
        if not isinstance(step, dict):
            continue
        status, error, waiting = step.get("status"), step.get("error"), step.get("waiting")
        why = error.get("message") if isinstance(error, dict) else error
        if why is None and isinstance(waiting, dict):
            why = waiting.get("reason")
        entries.append(
            FleetLogEntry(
                seq=number,
                timestamp=step.get("endedAt") or step.get("startedAt"),
                level="error" if status == "failed" else "info",
                type=step.get("kind"),
                message=f"{step.get('nodeId')} ({status})" + (f": {why}" if why else ""),
                step_id=step.get("nodeId"),
                data=step,
            )
        )
    return _later_entries(entries[after if isinstance(after, int) else 0 :], after, limit)


def _later_entries(
    entries: List[FleetLogEntry], after: int | datetime | None, limit: Optional[int]
) -> List[FleetLogEntry]:
    if isinstance(after, datetime):
        later: List[FleetLogEntry] = []
        moment: Optional[datetime] = None
        for entry in entries:
            moment = time_of(entry.timestamp) or moment  # an entry without a time belongs to the one before it
            if moment is None or moment > after:
                later.append(entry)
        entries = later
    return entries if limit is None else entries[: max(0, limit)]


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


# The last event of a run: `done` from the console, `studio.*` from an agent server.
_FINAL_EVENTS = frozenset({"done", "studio.end", "studio.error"})


class _SSEDecoder:
    """Incremental WHATWG Server-Sent Events decoder."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self._event_name: Optional[str] = None
        self._event_id: Optional[str] = None
        self._data_lines: List[str] = []
        self._text = codecs.getincrementaldecoder("utf-8")("replace")
        self._rest = ""
        self._after_cr = False
        self.last_id: Optional[str] = None

    def feed(self, chunk: bytes) -> Iterator[FleetEvent]:
        """The events that ``chunk`` completes. Only CR, LF and CRLF end a line: other line breaks, such as U+2028,
        may stand inside the JSON of an event."""
        text = self._text.decode(chunk)
        if self._after_cr and text.startswith("\n"):  # the second half of a CRLF
            text = text[1:]
            self._after_cr = False
        if text:
            self._after_cr = text.endswith("\r")
        lines = (self._rest + text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self._rest = lines.pop()
        for line in lines:
            event = self._feed_line(line)
            if event is not None:
                yield event

    def _feed_line(self, line: str) -> Optional[FleetEvent]:
        if line == "":
            return self._flush()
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

    def _flush(self) -> Optional[FleetEvent]:
        event = _parse_sse_frame(
            event_name=self._event_name,
            event_id=self._event_id,
            data_lines=self._data_lines,
            run_id=self.run_id,
        )
        self.last_id = self._event_id or self.last_id
        self._event_name = None
        self._event_id = None
        self._data_lines = []
        return event


def _cut_stream(run_id: str, last_event_id: Optional[str | int]) -> FleetError:
    return FleetError(
        code="stream_interrupted",
        message=(
            f"The event stream of run {run_id} ended before the run did. Read the rest with "
            f"stream_run({run_id!r}, last_event_id={last_event_id!r}), or its state with get_run."
        ),
        details={"runId": run_id, "lastEventId": last_event_id},
    )


def _stream_failure(
    url: str, exc: httpx.HTTPError, decoder: _SSEDecoder, resumed_from: Optional[str | int], secrets: Iterable[str]
) -> FleetError:
    """A connection that broke while events were read, or, as ``stream_error``, one that was never made."""
    last_event_id = decoder.last_id or resumed_from
    if isinstance(exc, httpx.TransportError) and not isinstance(
        exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)
    ):
        return _cut_stream(decoder.run_id, last_event_id)
    return FleetError(
        code="stream_error",
        message=mask_secrets(_no_protocol(url, exc) or str(exc) or "SSE stream failed", secrets),
        details={"runId": decoder.run_id, "lastEventId": last_event_id},
        secrets=secrets,
    )


def _require_started(run: FleetRun) -> None:
    """Refuse an answer that names no run, as when a server reports a failed start in the body of a 200."""
    if run.id:
        return
    error = run.error if isinstance(run.error, dict) else {}
    status = run.status if isinstance(run.status, int) else None
    raise FleetError(
        status_code=status,
        code=str(error.get("code") or "run_not_started"),
        message=str(error.get("message") or "The server answered without a run."),
        details=run.error,
    )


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
        if title is not None:
            raise FleetValidationError(
                400, "unsupported_argument", "A run of an agent server has no title: leave `title` out."
            )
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


def _refuse_arguments(where: str, given: Mapping[str, Any], instead: str = "") -> None:
    names = [f"`{name}`" for name, value in given.items() if value is not None]
    if names:
        raise FleetValidationError(
            400, "unsupported_argument", f"{where} does not take {', '.join(names)}.{instead}"
        )


def _no_agents_here(what: str) -> FleetValidationError:
    return FleetValidationError(400, "unsupported_in_studio_mode", f"An agent server {what}.")


def _check_undeploy(mode: str) -> None:
    if mode == "studio":
        raise _no_agents_here("undeploys no agents: its entries come from the project")
    if mode == "workspace":
        raise FleetValidationError(
            400,
            "unsupported_in_workspace_mode",
            "The workforce of a workspace has no undeploy: `pause` stops an agent and `delete` retires it.",
        )


def _check_control(mode: str, target_kind: str, reason: Optional[str]) -> None:
    """What a server would leave out, said before anything is sent."""
    if target_kind == "agent" and mode == "workspace":
        _refuse_arguments("Pausing or resuming an agent of the workforce", {"reason": reason})


def _texts(value: Optional[Sequence[str]]) -> Optional[List[str]]:
    """The texts of a list argument. One text on its own is a list of one, not its letters."""
    if value is None:
        return None
    return [value] if isinstance(value, str) else list(value)


def _runs_only(exc: FleetNotFoundError) -> FleetNotFoundError:
    """``exc`` of an agent server for a run that is not there, for a caller who passed the name of an agent."""
    return FleetNotFoundError(
        exc.status_code,
        exc.code,
        f"{exc.message.rstrip('.')}. An agent server pauses, resumes and deletes runs, not agents: pass the id of a run.",
        exc.details,
        request_id=exc.request_id,
    )


_NAME_LINE = re.compile(
    r"""([ \t]*)name[ \t]*:[ \t]+(?:"([^"\\]*)"|'([^']*)'|([^\s"'|>&*!\[{#](?:.*?\S)?))[ \t]*(?:[ \t]#.*)?"""
)


def _definition_name(markdown: str) -> Optional[str]:
    """The name in the front matter of an agent definition, whatever its line ends. None when it is not on one plain
    line: then only the server can read it."""
    indent = None
    for line in re.split(r"\r\n|\r|\n", markdown.strip())[1:]:
        text = line.strip()
        if text == "---":
            break
        if not text or text.startswith("#"):
            continue
        if indent is None:
            indent = line[: len(line) - len(line.lstrip())]
        found = _NAME_LINE.fullmatch(line)
        if found and found[1] == indent:  # not the name of something inside another key
            return next(value for value in found.groups()[1:] if value is not None)
    return None


_DEFINITION_KEY = re.compile(r"""["']?(?:name|description|tools|approvals)["']?\s*:""")


def _has_front_matter_inside(markdown: str) -> bool:
    """Whether a text that does not start with front matter has one further down, or one behind other letters, as when a
    byte order mark was read as cp1252. A line of dashes, a table and a heading are none."""
    lines = [line.strip() for line in re.split(r"\r\n|\r|\n", markdown.strip())]
    if lines[0].endswith("---"):
        return True
    opened = found = False
    for line in lines:
        if line == "---" and found:
            return True
        if line.endswith("---"):
            opened = True
        elif opened and _DEFINITION_KEY.match(line):
            found = True
    return False


def _is_not_for_workspace(exc: FleetError) -> bool:
    """Whether the workforce is closed to this key, as to the key of the operator of a console."""
    return exc.status_code == 403 and exc.code == "unauthenticated"


def _agent_requests(
    mode: str,
    *,
    name: Optional[str],
    markdown: Optional[str],
    role: Optional[str],
    purpose: Optional[str],
    responsibilities: Optional[Sequence[str]],
    model_id: Optional[str],
    work_mode: Optional[str],
    connector_binding_ids: Optional[Sequence[str]],
    sharing: Optional[Mapping[str, Any]],
    unattended: Optional[bool],
) -> List[Tuple[str, Dict[str, Any]]]:
    """Where to create the agent and with what body, in the order to try. Refuses what a server would leave out."""
    if markdown is not None and not isinstance(markdown, str):
        raise FleetValidationError(
            400,
            "validation",
            f"`markdown` takes text, not {type(markdown).__name__}. "
            "Read the file with encoding='utf-8-sig' and pass what is in it.",
        )
    # Some editors write a byte order mark before the text. An empty text is none.
    markdown = (markdown or "").lstrip("\ufeff") or None
    if not markdown and not name:
        raise FleetValidationError(
            400, "validation", "Provide `markdown` or `name` when creating an agent."
        )
    if mode == "studio":
        raise _no_agents_here("creates no agents: its entries come from the project")
    # Two requests may read them.
    responsibilities = _texts(responsibilities)
    connector_binding_ids = _texts(connector_binding_ids)
    workforce_only = {
        "work_mode": work_mode,
        "connector_binding_ids": connector_binding_ids,
        "sharing": sharing,
    }
    described = {
        "role": role,
        "purpose": purpose,
        "responsibilities": responsibilities,
        "unattended": unattended,
    }

    def console() -> Tuple[str, Dict[str, Any]]:
        _refuse_arguments("An agent definition of the console", workforce_only)
        if markdown and "\0" in markdown:
            raise FleetValidationError(
                400,
                "validation",
                "`markdown` has NUL characters, as a UTF-16 file has when it is read in another encoding. Read the file "
                "with encoding='utf-16'.",
            )
        if markdown and markdown.lstrip().startswith("---"):
            other_name = None if _definition_name(markdown) in (name, None) else name
            _refuse_arguments(
                "`markdown` with front matter is the whole definition, so `create`",
                {"name": other_name, "model_id": model_id, **described},
                " Write it into the front matter or the text.",
            )
            return "/os/agents", {"markdown": markdown}
        # As instructions, the tools and approvals of a front matter would do nothing.
        if markdown and _has_front_matter_inside(markdown):
            raise FleetValidationError(
                400,
                "validation",
                "Something stands before the front matter of `markdown`, which has to come first. If it is not in the "
                "file, read the file with encoding='utf-8-sig'. If it is only an example in your instructions, start the "
                "text with a front matter of its own (`---`, `name:`, `description:`, `---`).",
            )
        if not name:
            raise FleetValidationError(
                400,
                "validation",
                "`markdown` without front matter needs a `name`: pass one, or start the text with "
                "`---`, `name:`, `description:` and `---`.",
            )
        return "/os/agents", {
            "markdown": _render_agent_markdown(
                name=name,
                role=role,
                purpose=purpose,
                responsibilities=responsibilities,
                model_id=model_id,
                unattended=unattended,
                instructions=markdown,
            )
        }

    def workforce() -> Tuple[str, Dict[str, Any]]:
        _refuse_arguments(
            "The workforce of a workspace",
            {"markdown": markdown},
            " Describe the agent with `purpose` and `responsibilities`.",
        )
        if not name:
            raise FleetValidationError(
                400, "validation", "Workspace mode requires `name` when creating an agent."
            )
        return "/workspace/workforce/agents", _build_workforce_create_payload(
            name=name,
            role=role,
            purpose=purpose,
            responsibilities=responsibilities,
            model_id=model_id,
            work_mode=work_mode or "on_demand",
            connector_binding_ids=connector_binding_ids,
            sharing=sharing,
            unattended=unattended,
        )

    if mode == "workspace":
        return [workforce()]
    given = {**described, **workforce_only}
    if mode == "console" or markdown:
        return [console()]
    if all(value is None for value in given.values()):
        return [console(), workforce()]
    if any(value is not None for value in workforce_only.values()):
        return [workforce()]
    return [workforce(), console()]


def _approval_list_params(
    *, mode: str, conversation_id: Optional[str], status: Optional[str]
) -> Tuple[str, Dict[str, str]]:
    params: Dict[str, str] = {}
    wanted = (status or "").lower()
    decided = wanted in ("decided", "resolved", "approved", "denied")
    if mode == "studio":
        if conversation_id:
            params["threadId"] = conversation_id
        if wanted:
            params["status"] = "resolved" if decided else wanted
        params["limit"] = str(_APPROVALS_PER_PAGE)
        return "/studio/v1/approvals", params

    if conversation_id:
        params["conversationId"] = conversation_id
    if wanted:
        params["state"] = "decided" if decided else wanted
    if decided:  # the console pages its decided list only
        params["limit"] = str(_APPROVALS_PER_PAGE)
    return "/workspace/approvals", params


_APPROVALS_PER_PAGE = 200  # the most that either server takes


def _read_approval_page(
    data: Any, params: Mapping[str, str], status: Optional[str]
) -> Tuple[List[FleetApproval], Optional[Dict[str, str]]]:
    """The approvals of one answer that ``status`` asks for, and the query of the next page, if there is one."""
    found = [
        FleetApproval.model_validate(item)
        for item in _extract_list(data, "approvals", "pending", "decided")
    ]
    wanted = (status or "").lower()
    if wanted in ("approved", "denied"):
        # Neither server filters by the decision. Everything but a deny lets the call go on.
        found = [a for a in found if a.decision and (a.decision == "deny") == (wanted == "denied")]
    cursor = (data.get("nextCursor") or data.get("next")) if isinstance(data, dict) else None
    if not isinstance(cursor, str) or not cursor or cursor == params.get("cursor"):
        return found, None
    return found, {**params, "cursor": cursor}


def _decision_headers(mode: str, idempotency_key: Optional[str]) -> Dict[str, str]:
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    if mode == "studio":  # answer when the decision is taken, not when the run has ended
        headers["Prefer"] = "respond-async"
    return headers


def _approval_request(
    mode: str,
    approval_id: str,
    decision: str,
    reason: str,
    arguments: Optional[Mapping[str, Any]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Where a decision is sent, and its body."""
    body: Dict[str, Any] = {"decision": decision}
    if reason and reason.strip():
        body["reason"] = reason
    seg = _quote_seg(approval_id)
    if mode == "studio":
        if arguments is not None:
            body.update(decision="edit", edits=dict(arguments))
        return f"/studio/v1/approvals/{seg}/decide", body
    if arguments is not None:
        body["arguments"] = dict(arguments)
    return f"/workspace/approvals/{seg}", body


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

    @_knows_server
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

    @_knows_server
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
        """Run ``prompt`` at each time of ``cadence``, by ``agent_id`` or, without it, by the default agent.

        On a console ``agent_id`` is the id of an agent of the workspace (``mode="workspace"``). A console without
        accounts has no such agents and refuses every ``agent_id``, also the names that ``list()`` returns. On an
        agent server it is an entry of the project; ``title``, ``kind`` and ``automation`` are refused there.

        ``cadence`` is a cron line with five fields in UTC, such as ``"30 8 * * 1-5"``. A console also takes
        ``"hourly"``, ``"daily"``, ``"weekdays"``, ``"weekly"``, ``"monthly"``, a time between two runs such as
        ``"15m"``, ``"6h"`` or ``"1d"``, and ``{"kind": "cron", "expr": "30 8 * * 1-5", "tz": "Europe/Berlin"}``.
        """
        key = idempotency_key or f"sched_{uuid.uuid4().hex}"
        headers = {"Idempotency-Key": key}
        path, body = _new_schedule(
            self._parent._effective_mode(),
            agent_id,
            {
                "prompt": prompt,
                "cadence": cadence,
                "enabled": enabled,
                "title": title,
                "kind": kind,
                "automation": automation,
            },
        )
        data = self._parent._request_json("POST", path, json_body=body, headers=headers)
        return _parse_schedule(data)

    @_knows_server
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

    @_knows_server
    def update(self, schedule_id: str, **patch: Any) -> FleetSchedule:
        """Change a schedule: ``enabled``, ``prompt`` and ``cadence`` on every server.

        The console also takes ``title``, ``kind``, ``automation``, ``agent_id`` and ``run_time_ms``, an agent
        server ``timezone``, ``metadata`` and ``end_time``. A field the server does not have raises
        ``FleetValidationError``.
        """
        prefix = (
            "/studio/v1/crons"
            if self._parent._effective_mode() == "studio"
            else "/workspace/schedules"
        )
        body = _schedule_fields(self._parent._effective_mode(), patch)
        data = self._parent._request_json(
            "PATCH", f"{prefix}/{_quote_seg(schedule_id)}", json_body=body
        )
        return _parse_schedule(data)

    @_knows_server
    def run_now(
        self, schedule_id: str, *, idempotency_key: Optional[str] = None
    ) -> FleetRun:
        """Start the schedule now and return its run, whose ``id`` ``get_run`` and ``logs`` take.

        On the console ``status`` says how the start went (``"fired"``, ``"skipped"`` or ``"error"``, with the
        reason in ``note``), ``firing_id`` names this entry of ``schedules.get(schedule_id).runs``, and ``id`` is
        empty when the schedule started no agent.
        """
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
        return _parse_fired_run(data)

    @_knows_server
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
    """Synchronous sub-client for ``/workspace/cost-caps``, the spending limits of a console.

    The console opens these routes to a person who is signed in, not to an API key: pass the token of a console
    session as the client's ``api_key``. With an API key both methods raise ``FleetAuthError`` with the code
    ``cost_caps_session_required``; a console that keeps no limits answers with ``cost_caps_not_configured``.

    A snapshot holds the limits of the whole organization and of the workspace next to those of the agent, so choose
    a limit by its ``scope`` and its ``window``. Limits are in millionths of a US dollar; ``None`` removes a limit::

        snapshot = client.budgets.get(agent_id="agent_1")
        daily = next(
            cap for cap in snapshot.caps
            if cap.scope["kind"] == "agent" and cap.window["kind"] == "daily" and cap.editable
        )
        client.budgets.set({
            "agent_id": "agent_1",
            "expected_revision": snapshot.revision,
            "changes": [{"cap_id": daily.cap_id, "limit": 5_000_000}],
        })
    """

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

    @_knows_server_async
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

    @_knows_server_async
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
        path, body = _new_schedule(
            self._parent._effective_mode(),
            agent_id,
            {
                "prompt": prompt,
                "cadence": cadence,
                "enabled": enabled,
                "title": title,
                "kind": kind,
                "automation": automation,
            },
        )
        data = await self._parent._request_json(
            "POST", path, json_body=body, headers=headers
        )
        return _parse_schedule(data)

    @_knows_server_async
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

    @_knows_server_async
    async def update(self, schedule_id: str, **patch: Any) -> FleetSchedule:
        prefix = (
            "/studio/v1/crons"
            if self._parent._effective_mode() == "studio"
            else "/workspace/schedules"
        )
        body = _schedule_fields(self._parent._effective_mode(), patch)
        data = await self._parent._request_json(
            "PATCH", f"{prefix}/{_quote_seg(schedule_id)}", json_body=body
        )
        return _parse_schedule(data)

    @_knows_server_async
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
        return _parse_fired_run(data)

    @_knows_server_async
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
    """Asynchronous sub-client for ``/workspace/cost-caps``. See :class:`FleetBudgetsClient`."""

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
    """Synchronous client for Omega Console, Workforce, and Core Agent Server fleets.

    ``url`` is the address of an Omega console or agent server, not of the Future AGI platform. Without ``url`` and
    ``api_key`` they are read from ``OMEGA_CONSOLE_URL`` and ``OMEGA_API_KEY``.
    """

    def __init__(
        self,
        url: Optional[str] = None,
        api_key: Optional[str] = None,
        *,
        mode: FleetMode = "auto",
        timeout: Union[float, httpx.Timeout] = 45.0,
        max_retries: int = 2,
        headers: Optional[Mapping[str, str]] = None,
        transport: Optional[httpx.BaseTransport] = None,
        org_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        http_client: Optional[httpx.Client] = None,
        poll_interval: float = 0.25,
        retry_base_delay: float = 0.25,
        allow_insecure_http: Optional[bool] = None,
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
        self.timeout, self._connect_limit = seconds_and_connect_limit(timeout)
        self.max_retries: int = int(max_retries)
        self._poll_interval: float = float(poll_interval)
        self._retry_base_delay: float = float(retry_base_delay)
        self._default_headers: Dict[str, str] = _build_default_headers(
            self._api_key, headers, org_id, workspace_id
        )

        self._allow_insecure_http = allow_insecure_http
        self._uses_placeholder_url: bool = transport is not None and self.url == _TRANSPORT_URL
        self._owns_http: bool = http_client is None
        if http_client is not None:
            self._http = http_client
        else:
            client_kwargs: Dict[str, Any] = {
                "base_url": self.url,
                "timeout": limit_connect(self.timeout, self._connect_limit),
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

    _no_agent_server = False  # what a look at the server said
    _refused: Optional[Exception] = None  # why the client of the platform has no Fleet server to call

    def _is_agent_server(self) -> bool:
        """Whether an agent server answers. With ``mode="auto"`` this asks it once, when nothing told it before."""
        if self._effective_mode() == "auto" and not self._no_agent_server:
            try:
                answer = self._request_json("GET", "/studio/v1/entries")
            except FleetError as exc:
                if exc.status_code in (None, 408):  # no server answers at all
                    raise
                self._no_agent_server = exc.status_code in (403, 404, 405, 501)
            else:
                # A project without agents has an empty list. A web page has none.
                if isinstance(answer, dict) and isinstance(answer.get("entries"), list):
                    self._resolved_mode = "studio"
                else:
                    self._no_agent_server = True
        return self._effective_mode() == "studio"

    def _ask_agent_server(self, refused: FleetError, method: str, path: str, **request: Any) -> Any:
        """The answer of an agent server, asked after the routes of a console answered ``refused``. That is raised when
        no agent server answers either."""
        if self._effective_mode() in ("console", "workspace") or refused.status_code == 403:
            raise refused
        try:
            answer = self._request_json(method, path, **request)
        except FleetError as exc:
            raise (refused if _says_no_agent_server(exc) else exc) from None
        if not isinstance(answer, dict) or "raw" in answer:  # a web page, such as that of a proxy
            raise refused
        self._resolved_mode = "studio"
        return answer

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
                out[k] = _header_value(k, v)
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
        _judge_send(self, url, req_headers)

        attempt = 0
        while True:
            response: Optional[httpx.Response] = None
            try:
                kwargs: Dict[str, Any] = {
                    "headers": req_headers,
                    "timeout": limit_connect(req_timeout, self._connect_limit),
                    "follow_redirects": False,  # a client passed in may follow them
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
                raise _connection_error(self.url, exc, secrets) from exc

            if is_error_answer(response):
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

    def _ask_workforce(self, refused: Optional[FleetError], method: str, path: str, **request: Any) -> Any:
        """The answer of the workforce, asked after the console answered ``refused``. That is raised when the workforce
        is closed to the key: the console said what is wrong, and the key is not."""
        try:
            return self._request_json(method, path, **request)
        except FleetError as exc:
            raise (refused if refused and _is_not_for_workspace(exc) else exc) from None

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
                data = self._ask_agent_server(exc2, "GET", "/studio/v1/entries")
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
                    self._ask_workforce(exc, "GET", f"/workspace/workforce/agents/{seg}")
                )
            except FleetError as exc2:
                if not _is_route_missing_error(exc2):
                    raise
                return _parse_agent(
                    self._ask_agent_server(exc2, "GET", f"/studio/v1/entries/{seg}")
                )

    @_knows_server
    def create(
        self,
        name: Optional[str] = None,
        markdown: Optional[str] = None,
        role: Optional[str] = None,
        purpose: Optional[str] = None,
        responsibilities: Optional[Sequence[str]] = None,
        model_id: Optional[str] = None,
        *,
        work_mode: Optional[str] = None,
        connector_binding_ids: Optional[Sequence[str]] = None,
        sharing: Optional[Mapping[str, Any]] = None,
        unattended: Optional[bool] = None,
        idempotency_key: Optional[str] = None,
    ) -> FleetAgent:
        """Create a managed agent; an agent server has none, its entries come from the project.

        On a console give either ``markdown``, a definition with front matter, or a ``name`` with ``role``,
        ``purpose``, ``responsibilities``, ``model_id``, ``unattended`` and ``markdown`` as the instructions::

            client.create("triage", markdown="Label each new issue.", purpose="Triage of new issues")

        In the workforce of a workspace (``mode="workspace"``) use ``purpose`` and ``responsibilities`` instead of
        ``markdown``; ``work_mode`` (``"on_demand"`` or ``"always_on"``), ``connector_binding_ids`` and ``sharing``
        exist only there. With ``mode="auto"``, ``markdown`` or a name alone goes to the console and other fields
        to the workforce, or to the console when the workforce is closed to the key, as to that of an operator. An
        argument that the server does not take is refused before anything is sent.
        """
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        mode = self._effective_mode()
        requests = _agent_requests(
            self.mode if mode == "console" else mode,
            name=name,
            markdown=markdown,
            role=role,
            purpose=purpose,
            responsibilities=responsibilities,
            model_id=model_id,
            work_mode=work_mode,
            connector_binding_ids=connector_binding_ids,
            sharing=sharing,
            unattended=unattended,
        )
        for path, body in requests[:-1]:
            try:
                return _parse_agent(
                    self._request_json("POST", path, json_body=body, headers=headers)
                )
            except FleetError as exc:
                if not _is_route_missing_error(exc) and not _is_not_for_workspace(exc):
                    raise
        path, body = requests[-1]
        return _parse_agent(self._request_json("POST", path, json_body=body, headers=headers))

    @_knows_server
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
            data = self._ask_workforce(
                exc,
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "start"},
                headers=headers,
            )
            return _parse_agent(data)

    def undeploy(self, agent: str) -> FleetAgent:
        """Stop a deployed agent of the console; ``delete`` takes only an agent that is not deployed."""
        _check_undeploy(self._effective_mode())
        return _parse_agent(
            self._request_json("POST", f"/os/agents/{_quote_seg(agent)}/undeploy", json_body={})
        )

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
        timeout: Optional[float] = None,
    ) -> Tuple[FleetRun, str]:
        req_headers: Dict[str, str] = {}
        if idempotency_key:
            req_headers["Idempotency-Key"] = idempotency_key

        effective = surface if surface != "auto" else self._effective_mode()
        if effective in ("studio", "workspace", "console"):
            if effective == "studio":
                # Without it the answer waits for the end of the run, also while the run waits for a person.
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
                # A run of an agent server has no title, so with one it has to be sure that this is an agent server.
                if not _is_route_missing_error(exc2) or (title is not None and not self._is_agent_server()):
                    raise
                studio_headers = {**req_headers, "Prefer": "respond-async"}
                st_path, st_payload = _build_start_payload(
                    "studio", agent, input_value, title=title, metadata=metadata
                )
                data = self._ask_agent_server(
                    exc2,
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
            timeout=timeout,
        )
        _require_started(run)
        if not should_wait:
            return run
        # The console starts a run with an answer that has no messages, so a run that is over already is read once.
        if used_surface == "studio" and (run.is_terminal or run.is_waiting):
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

    def _require_ended(
        self, events_url: str, decoder: _SSEDecoder, resumed_from: Optional[str | int]
    ) -> None:
        """A stream closed without its last event: fine only when it was resumed at the end of a run that is over."""
        if resumed_from is not None and decoder.last_id is None:
            run = _parse_run(self._request_json("GET", events_url.rpartition("/")[0]))
            if run.is_terminal:
                return
        raise _cut_stream(decoder.run_id, decoder.last_id or resumed_from)

    def stream_run(
        self,
        run_id: str,
        *,
        agent: Optional[str] = None,
        last_event_id: Optional[str | int] = None,
        surface: InvokeSurface = "auto",
    ) -> Iterator[FleetEvent]:
        if surface == "auto":
            self._is_agent_server()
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
        _judge_send(self, url, sse_headers)
        decoder = _SSEDecoder(run_id=run_id)

        try:
            with self._http.stream(
                "GET",
                url,
                headers=sse_headers,
                timeout=limit_connect(self.timeout, self._connect_limit),
                follow_redirects=False,
            ) as response:
                if is_error_answer(response):
                    response.read()
                    raise error_from_response(response, extra_secrets=secrets)
                for chunk in response.iter_bytes():
                    for event in decoder.feed(chunk):
                        yield event
                        if event.type in _FINAL_EVENTS:
                            return
            self._require_ended(url, decoder, last_event_id)
        except httpx.HTTPError as exc:
            raise _stream_failure(self.url, exc, decoder, last_event_id, secrets) from exc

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
        )
        _require_started(run)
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
                "GET",
                url,
                headers=sse_headers,
                timeout=limit_connect(self.timeout, self._connect_limit),
                follow_redirects=False,
            ) as response:
                if is_error_answer(response):
                    response.read()
                    raise error_from_response(response, extra_secrets=secrets)
                for chunk in response.iter_bytes():
                    for event in decoder.feed(chunk):
                        yield event
                        if event.type in _FINAL_EVENTS:
                            return
            self._require_ended(url, decoder, last_event_id)
        except httpx.HTTPError as exc:
            raise _stream_failure(self.url, exc, decoder, last_event_id, secrets) from exc

    @_knows_server
    def runs(
        self,
        agent: Optional[str] = None,
        *,
        status: Optional[str] = None,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
    ) -> FleetRunPage:
        """One page of runs, newest first: all of them, or those of one agent.

        The page is a list. ``next_cursor`` is the ``cursor`` of the next page, or ``None`` after the last one::

            page = client.runs("triage", limit=50)
            while True:
                for run in page:
                    print(run.id, run.status)
                if page.next_cursor is None:
                    break
                page = client.runs("triage", limit=50, cursor=page.next_cursor)

        ``status`` is a status as the server names it, such as ``"done"`` on the console and ``"succeeded"`` on an
        agent server. An agent server counts its pages from the newest run: when runs start while you read, the next
        page begins with runs that you have seen.
        """
        requests = _run_list_requests(
            self._effective_mode(), agent, status=status, limit=limit, cursor=cursor
        )
        refused = None
        for path, params in requests[:-1]:
            try:
                return _parse_run_page(self._request_json("GET", path, params=params), agent)
            except FleetError as exc:
                if self.mode != "auto" or not _is_route_missing_error(exc):
                    raise
                refused = exc
        path, params = requests[-1]
        page = _parse_run_page(self._request_json("GET", path, params=params), agent)
        if agent is not None and not page and cursor is None:
            # The list of an agent that is not there is empty too.
            agents = "/studio/v1/entries" if path == "/studio/v1/runs" else "/workspace/workforce/agents"
            try:
                self._ask_workforce(refused, "GET", f"{agents}/{_quote_seg(agent)}")
            except FleetError as exc:
                if exc.status_code == 404:
                    raise
        return page

    @_knows_server
    def get_run(self, run_id: str, *, agent: Optional[str] = None) -> FleetRun:
        mode = self._effective_mode()
        rseg = _quote_seg(run_id)
        if mode == "studio":
            data = self._request_json("GET", f"/studio/v1/runs/{rseg}")
            return _run_of(agent, _parse_run(data, default_agent=agent))
        if agent is not None and mode != "workspace":
            aseg = _quote_seg(agent)
            try:
                return _parse_run(
                    self._request_json("GET", f"/os/agents/{aseg}/runs/{rseg}"),
                    default_agent=agent,
                )
            except FleetError as exc:
                if self.mode != "auto" or not _is_route_missing_error(exc):
                    raise
        data = self._request_json("GET", f"/workspace/conversations/{rseg}")
        return _run_of(agent, _parse_conversation(data, agent))

    @_knows_server
    def logs(
        self,
        run_id: str,
        *,
        since: Optional[str | int] = None,
        limit: Optional[int] = None,
    ) -> List[FleetLogEntry]:
        """What a run did so far, oldest first: its events on the console, its steps on an agent server.

        ``since`` is the ``seq`` of the last entry you have, or a time such as ``"2026-12-31T08:00:00Z"``, and
        ``limit`` the most entries to return, so a run can be followed until it ends::

            seen = 0
            while True:
                run = client.get_run(run.id)
                for entry in client.logs(run.id, since=seen):
                    print(entry.timestamp, entry.message)
                    seen = entry.seq
                if run.is_terminal:
                    break
                time.sleep(1)

        A time may have an offset, such as ``+05:30``; without one it is UTC. ``data`` holds the whole event or step.
        The console sends what a running command has printed so far again with each call, under the ``seq`` of the
        event before it. An agent server lists an agent step when it is over: a tool call that waits for approval is
        in ``approvals()``.
        """
        after = _log_after(since)
        rseg = _quote_seg(run_id)
        if self._effective_mode() == "studio":
            run = self._request_json("GET", f"/studio/v1/runs/{rseg}")
            return _studio_log(run, after=after, limit=limit)
        data = self._request_json(
            "GET",
            f"/workspace/conversations/{rseg}/events",
            params=_LOG_QUERY,
            headers=_log_headers(after),
        )
        return _console_log(data, after=after, limit=limit)

    @_knows_server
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

    @_knows_server
    def approvals(
        self,
        *,
        conversation_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[FleetApproval]:
        """The approvals you may decide: what waits now, or with ``status`` what was decided.

        ``status`` is ``"pending"`` (the default), ``"decided"``, ``"approved"`` or ``"denied"``; an agent server
        also knows ``"withdrawn"``, ``"expired"`` and ``"all"``. ``limit`` stops after that many; without it every
        page is read. The ``id`` of each entry is what ``approve`` and ``reject`` take::

            for approval in client.approvals():
                print(approval.tool, approval.arguments, approval.summary)
                client.approve(approval.id, reason="checked")
        """
        path, params = _approval_list_params(
            mode=self._effective_mode(),
            conversation_id=conversation_id,
            status=status,
        )
        found: List[FleetApproval] = []
        query: Optional[Dict[str, str]] = params
        while query is not None and (limit is None or len(found) < limit):
            data = self._request_json("GET", path, params=query)
            page, query = _read_approval_page(data, query, status)
            found.extend(page)
        return found if limit is None else found[: max(0, limit)]

    @_knows_server
    def approve(
        self,
        approval_id: str,
        *,
        reason: str = "",
        arguments: Optional[Mapping[str, Any]] = None,
        idempotency_key: Optional[str] = None,
    ) -> FleetApprovalDecision:
        """Let the call that waits run.

        ``arguments`` runs it with other arguments. On the console they replace the arguments of the call, so pass
        all of them; on an agent server the ones you pass are changed and the others stay. A console behind the
        Future AGI gateway takes a decision only from a signed-in person: an API key gets ``FleetAuthError``.
        """
        headers = _decision_headers(self._effective_mode(), idempotency_key)
        path, body = _approval_request(
            self._effective_mode(), approval_id, "approve", reason, arguments
        )
        data = self._request_json("POST", path, json_body=body, headers=headers)
        return _parse_approval_decision(
            data, approval_id=approval_id, default_decision="approve"
        )

    @_knows_server
    def reject(
        self,
        approval_id: str,
        *,
        reason: str,
        idempotency_key: Optional[str] = None,
    ) -> FleetApprovalDecision:
        """Refuse the call that waits. An agent server requires a ``reason``. On the console this ends the run."""
        headers = _decision_headers(self._effective_mode(), idempotency_key)
        path, body = _approval_request(self._effective_mode(), approval_id, "deny", reason)
        data = self._request_json("POST", path, json_body=body, headers=headers)
        return _parse_approval_decision(
            data, approval_id=approval_id, default_decision="deny"
        )

    def _change_run(self, method: str, path: str, **request: Any) -> Any:
        """A request that pauses, resumes or deletes a run of an agent server."""
        try:
            return self._request_json(method, path, **request)
        except FleetNotFoundError as exc:
            raise _runs_only(exc) from None

    # --- Control (Pause / Resume) ---

    @_knows_server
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
        _check_control(mode, target_kind, reason)

        if mode == "studio":
            data = self._change_run(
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
            if reason is not None:  # a wrong name is said to be wrong before the reason
                self._ask_workforce(exc, "GET", f"/workspace/workforce/agents/{seg}")
            _check_control("workspace", target_kind, reason)
            data = self._ask_workforce(
                exc,
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "pause"},
            )
            return _parse_control_result(
                data, action="pause", target=target, target_kind="agent", reason=reason
            )

    @_knows_server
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
        _check_control(mode, target_kind, reason)

        if mode == "studio":
            data = self._change_run(
                "POST",
                f"/studio/v1/runs/{seg}/resume",
                json_body=body,
                headers={"Prefer": "respond-async"},  # answer when the run goes on, not when it has ended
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
            if reason is not None:  # a wrong name is said to be wrong before the reason
                self._ask_workforce(exc, "GET", f"/workspace/workforce/agents/{seg}")
            _check_control("workspace", target_kind, reason)
            data = self._ask_workforce(
                exc,
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "start"},
            )
            return _parse_control_result(
                data, action="resume", target=target, target_kind="agent", reason=reason
            )

    @_knows_server
    def delete(self, agent: str) -> Dict[str, Any]:
        """Delete an agent. An agent server has only runs to delete, so there ``agent`` is the id of a run."""
        seg = _quote_seg(agent)
        mode = self._effective_mode()
        if mode == "workspace":
            data = self._request_json("DELETE", f"/workspace/workforce/agents/{seg}")
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}
        if mode == "studio":
            data = self._change_run("DELETE", f"/studio/v1/runs/{seg}")
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}
        try:
            data = self._request_json("DELETE", f"/os/agents/{seg}")
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            data = self._ask_workforce(exc, "DELETE", f"/workspace/workforce/agents/{seg}")
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}


# ---------------------------------------------------------------------------
# Async FleetClient
# ---------------------------------------------------------------------------


class AsyncFleetClient:
    """Asynchronous client for Omega Console, Workforce, and Core Agent Server fleets. See :class:`FleetClient`."""

    def __init__(
        self,
        url: Optional[str] = None,
        api_key: Optional[str] = None,
        *,
        mode: FleetMode = "auto",
        timeout: Union[float, httpx.Timeout] = 45.0,
        max_retries: int = 2,
        headers: Optional[Mapping[str, str]] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        org_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        poll_interval: float = 0.25,
        retry_base_delay: float = 0.25,
        allow_insecure_http: Optional[bool] = None,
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
        self.timeout, self._connect_limit = seconds_and_connect_limit(timeout)
        self.max_retries: int = int(max_retries)
        self._poll_interval: float = float(poll_interval)
        self._retry_base_delay: float = float(retry_base_delay)
        self._default_headers: Dict[str, str] = _build_default_headers(
            self._api_key, headers, org_id, workspace_id
        )

        self._allow_insecure_http = allow_insecure_http
        self._uses_placeholder_url: bool = transport is not None and self.url == _TRANSPORT_URL
        self._owns_http: bool = http_client is None
        if http_client is not None:
            self._http = http_client
        else:
            client_kwargs: Dict[str, Any] = {
                "base_url": self.url,
                "timeout": limit_connect(self.timeout, self._connect_limit),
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

    _no_agent_server = False  # what a look at the server said
    _refused: Optional[Exception] = None  # why the client of the platform has no Fleet server to call

    async def _is_agent_server(self) -> bool:
        """See :meth:`FleetClient._is_agent_server`."""
        if self._effective_mode() == "auto" and not self._no_agent_server:
            try:
                answer = await self._request_json("GET", "/studio/v1/entries")
            except FleetError as exc:
                if exc.status_code in (None, 408):  # no server answers at all
                    raise
                self._no_agent_server = exc.status_code in (403, 404, 405, 501)
            else:
                # A project without agents has an empty list. A web page has none.
                if isinstance(answer, dict) and isinstance(answer.get("entries"), list):
                    self._resolved_mode = "studio"
                else:
                    self._no_agent_server = True
        return self._effective_mode() == "studio"

    async def _ask_agent_server(self, refused: FleetError, method: str, path: str, **request: Any) -> Any:
        """See :meth:`FleetClient._ask_agent_server`."""
        if self._effective_mode() in ("console", "workspace") or refused.status_code == 403:
            raise refused
        try:
            answer = await self._request_json(method, path, **request)
        except FleetError as exc:
            raise (refused if _says_no_agent_server(exc) else exc) from None
        if not isinstance(answer, dict) or "raw" in answer:  # a web page, such as that of a proxy
            raise refused
        self._resolved_mode = "studio"
        return answer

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
                out[k] = _header_value(k, v)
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
        _judge_send(self, url, req_headers)

        attempt = 0
        while True:
            response: Optional[httpx.Response] = None
            try:
                kwargs: Dict[str, Any] = {
                    "headers": req_headers,
                    "timeout": limit_connect(req_timeout, self._connect_limit),
                    "follow_redirects": False,  # a client passed in may follow them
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
                raise _connection_error(self.url, exc, secrets) from exc

            if is_error_answer(response):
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

    async def _ask_workforce(self, refused: Optional[FleetError], method: str, path: str, **request: Any) -> Any:
        """See :meth:`FleetClient._ask_workforce`."""
        try:
            return await self._request_json(method, path, **request)
        except FleetError as exc:
            raise (refused if refused and _is_not_for_workspace(exc) else exc) from None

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
                data = await self._ask_agent_server(exc2, "GET", "/studio/v1/entries")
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
                    await self._ask_workforce(
                        exc, "GET", f"/workspace/workforce/agents/{seg}"
                    )
                )
            except FleetError as exc2:
                if not _is_route_missing_error(exc2):
                    raise
                return _parse_agent(
                    await self._ask_agent_server(exc2, "GET", f"/studio/v1/entries/{seg}")
                )

    @_knows_server_async
    async def create(
        self,
        name: Optional[str] = None,
        markdown: Optional[str] = None,
        role: Optional[str] = None,
        purpose: Optional[str] = None,
        responsibilities: Optional[Sequence[str]] = None,
        model_id: Optional[str] = None,
        *,
        work_mode: Optional[str] = None,
        connector_binding_ids: Optional[Sequence[str]] = None,
        sharing: Optional[Mapping[str, Any]] = None,
        unattended: Optional[bool] = None,
        idempotency_key: Optional[str] = None,
    ) -> FleetAgent:
        """Create a managed agent; an agent server has none, its entries come from the project.

        On a console give either ``markdown``, a definition with front matter, or a ``name`` with ``role``,
        ``purpose``, ``responsibilities``, ``model_id``, ``unattended`` and ``markdown`` as the instructions::

            client.create("triage", markdown="Label each new issue.", purpose="Triage of new issues")

        In the workforce of a workspace (``mode="workspace"``) use ``purpose`` and ``responsibilities`` instead of
        ``markdown``; ``work_mode`` (``"on_demand"`` or ``"always_on"``), ``connector_binding_ids`` and ``sharing``
        exist only there. With ``mode="auto"``, ``markdown`` or a name alone goes to the console and other fields
        to the workforce, or to the console when the workforce is closed to the key, as to that of an operator. An
        argument that the server does not take is refused before anything is sent.
        """
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        mode = self._effective_mode()
        requests = _agent_requests(
            self.mode if mode == "console" else mode,
            name=name,
            markdown=markdown,
            role=role,
            purpose=purpose,
            responsibilities=responsibilities,
            model_id=model_id,
            work_mode=work_mode,
            connector_binding_ids=connector_binding_ids,
            sharing=sharing,
            unattended=unattended,
        )
        for path, body in requests[:-1]:
            try:
                return _parse_agent(
                    await self._request_json("POST", path, json_body=body, headers=headers)
                )
            except FleetError as exc:
                if not _is_route_missing_error(exc) and not _is_not_for_workspace(exc):
                    raise
        path, body = requests[-1]
        return _parse_agent(
            await self._request_json("POST", path, json_body=body, headers=headers)
        )

    @_knows_server_async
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
            data = await self._ask_workforce(
                exc,
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "start"},
                headers=headers,
            )
            return _parse_agent(data)

    async def undeploy(self, agent: str) -> FleetAgent:
        """Stop a deployed agent of the console; ``delete`` takes only an agent that is not deployed."""
        _check_undeploy(self._effective_mode())
        return _parse_agent(
            await self._request_json(
                "POST", f"/os/agents/{_quote_seg(agent)}/undeploy", json_body={}
            )
        )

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
        timeout: Optional[float] = None,
    ) -> Tuple[FleetRun, str]:
        req_headers: Dict[str, str] = {}
        if idempotency_key:
            req_headers["Idempotency-Key"] = idempotency_key

        effective = surface if surface != "auto" else self._effective_mode()
        if effective in ("studio", "workspace", "console"):
            if effective == "studio":
                # Without it the answer waits for the end of the run, also while the run waits for a person.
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
                if not _is_route_missing_error(exc2) or (title is not None and not await self._is_agent_server()):
                    raise
                studio_headers = {**req_headers, "Prefer": "respond-async"}
                st_path, st_payload = _build_start_payload(
                    "studio", agent, input_value, title=title, metadata=metadata
                )
                data = await self._ask_agent_server(
                    exc2,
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
            timeout=timeout,
        )
        _require_started(run)
        if not should_wait:
            return run
        # The console starts a run with an answer that has no messages, so a run that is over already is read once.
        if used_surface == "studio" and (run.is_terminal or run.is_waiting):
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

    async def _require_ended(
        self, events_url: str, decoder: _SSEDecoder, resumed_from: Optional[str | int]
    ) -> None:
        """A stream closed without its last event: fine only when it was resumed at the end of a run that is over."""
        if resumed_from is not None and decoder.last_id is None:
            run = _parse_run(await self._request_json("GET", events_url.rpartition("/")[0]))
            if run.is_terminal:
                return
        raise _cut_stream(decoder.run_id, decoder.last_id or resumed_from)

    async def stream_run(
        self,
        run_id: str,
        *,
        agent: Optional[str] = None,
        last_event_id: Optional[str | int] = None,
        surface: InvokeSurface = "auto",
    ) -> AsyncIterator[FleetEvent]:
        if surface == "auto":
            await self._is_agent_server()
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
        _judge_send(self, url, sse_headers)
        decoder = _SSEDecoder(run_id=run_id)

        try:
            async with self._http.stream(
                "GET",
                url,
                headers=sse_headers,
                timeout=limit_connect(self.timeout, self._connect_limit),
                follow_redirects=False,
            ) as response:
                if is_error_answer(response):
                    await response.aread()
                    raise error_from_response(response, extra_secrets=secrets)
                async for chunk in response.aiter_bytes():
                    for event in decoder.feed(chunk):
                        yield event
                        if event.type in _FINAL_EVENTS:
                            return
            await self._require_ended(url, decoder, last_event_id)
        except httpx.HTTPError as exc:
            raise _stream_failure(self.url, exc, decoder, last_event_id, secrets) from exc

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
        )
        _require_started(run)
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
                "GET",
                url,
                headers=sse_headers,
                timeout=limit_connect(self.timeout, self._connect_limit),
                follow_redirects=False,
            ) as response:
                if is_error_answer(response):
                    await response.aread()
                    raise error_from_response(response, extra_secrets=secrets)
                async for chunk in response.aiter_bytes():
                    for event in decoder.feed(chunk):
                        yield event
                        if event.type in _FINAL_EVENTS:
                            return
            await self._require_ended(url, decoder, last_event_id)
        except httpx.HTTPError as exc:
            raise _stream_failure(self.url, exc, decoder, last_event_id, secrets) from exc

    @_knows_server_async
    async def runs(
        self,
        agent: Optional[str] = None,
        *,
        status: Optional[str] = None,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
    ) -> FleetRunPage:
        """One page of runs, newest first. See :meth:`FleetClient.runs`."""
        requests = _run_list_requests(
            self._effective_mode(), agent, status=status, limit=limit, cursor=cursor
        )
        refused = None
        for path, params in requests[:-1]:
            try:
                return _parse_run_page(
                    await self._request_json("GET", path, params=params), agent
                )
            except FleetError as exc:
                if self.mode != "auto" or not _is_route_missing_error(exc):
                    raise
                refused = exc
        path, params = requests[-1]
        page = _parse_run_page(await self._request_json("GET", path, params=params), agent)
        if agent is not None and not page and cursor is None:
            # The list of an agent that is not there is empty too.
            agents = "/studio/v1/entries" if path == "/studio/v1/runs" else "/workspace/workforce/agents"
            try:
                await self._ask_workforce(refused, "GET", f"{agents}/{_quote_seg(agent)}")
            except FleetError as exc:
                if exc.status_code == 404:
                    raise
        return page

    @_knows_server_async
    async def get_run(self, run_id: str, *, agent: Optional[str] = None) -> FleetRun:
        mode = self._effective_mode()
        rseg = _quote_seg(run_id)
        if mode == "studio":
            data = await self._request_json("GET", f"/studio/v1/runs/{rseg}")
            return _run_of(agent, _parse_run(data, default_agent=agent))
        if agent is not None and mode != "workspace":
            aseg = _quote_seg(agent)
            try:
                return _parse_run(
                    await self._request_json("GET", f"/os/agents/{aseg}/runs/{rseg}"),
                    default_agent=agent,
                )
            except FleetError as exc:
                if self.mode != "auto" or not _is_route_missing_error(exc):
                    raise
        data = await self._request_json("GET", f"/workspace/conversations/{rseg}")
        return _run_of(agent, _parse_conversation(data, agent))

    @_knows_server_async
    async def logs(
        self,
        run_id: str,
        *,
        since: Optional[str | int] = None,
        limit: Optional[int] = None,
    ) -> List[FleetLogEntry]:
        """What a run did so far, oldest first. See :meth:`FleetClient.logs`."""
        after = _log_after(since)
        rseg = _quote_seg(run_id)
        if self._effective_mode() == "studio":
            run = await self._request_json("GET", f"/studio/v1/runs/{rseg}")
            return _studio_log(run, after=after, limit=limit)
        data = await self._request_json(
            "GET",
            f"/workspace/conversations/{rseg}/events",
            params=_LOG_QUERY,
            headers=_log_headers(after),
        )
        return _console_log(data, after=after, limit=limit)

    @_knows_server_async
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

    @_knows_server_async
    async def approvals(
        self,
        *,
        conversation_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[FleetApproval]:
        """The approvals you may decide. See :meth:`FleetClient.approvals`."""
        path, params = _approval_list_params(
            mode=self._effective_mode(),
            conversation_id=conversation_id,
            status=status,
        )
        found: List[FleetApproval] = []
        query: Optional[Dict[str, str]] = params
        while query is not None and (limit is None or len(found) < limit):
            data = await self._request_json("GET", path, params=query)
            page, query = _read_approval_page(data, query, status)
            found.extend(page)
        return found if limit is None else found[: max(0, limit)]

    @_knows_server_async
    async def approve(
        self,
        approval_id: str,
        *,
        reason: str = "",
        arguments: Optional[Mapping[str, Any]] = None,
        idempotency_key: Optional[str] = None,
    ) -> FleetApprovalDecision:
        """Let the call that waits run. See :meth:`FleetClient.approve`."""
        headers = _decision_headers(self._effective_mode(), idempotency_key)
        path, body = _approval_request(
            self._effective_mode(), approval_id, "approve", reason, arguments
        )
        data = await self._request_json("POST", path, json_body=body, headers=headers)
        return _parse_approval_decision(
            data, approval_id=approval_id, default_decision="approve"
        )

    @_knows_server_async
    async def reject(
        self,
        approval_id: str,
        *,
        reason: str,
        idempotency_key: Optional[str] = None,
    ) -> FleetApprovalDecision:
        """Refuse the call that waits. See :meth:`FleetClient.reject`."""
        headers = _decision_headers(self._effective_mode(), idempotency_key)
        path, body = _approval_request(self._effective_mode(), approval_id, "deny", reason)
        data = await self._request_json("POST", path, json_body=body, headers=headers)
        return _parse_approval_decision(
            data, approval_id=approval_id, default_decision="deny"
        )

    async def _change_run(self, method: str, path: str, **request: Any) -> Any:
        """See :meth:`FleetClient._change_run`."""
        try:
            return await self._request_json(method, path, **request)
        except FleetNotFoundError as exc:
            raise _runs_only(exc) from None

    # --- Control (Pause / Resume) ---

    @_knows_server_async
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
        _check_control(mode, target_kind, reason)

        if mode == "studio":
            data = await self._change_run(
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
            if reason is not None:  # a wrong name is said to be wrong before the reason
                await self._ask_workforce(exc, "GET", f"/workspace/workforce/agents/{seg}")
            _check_control("workspace", target_kind, reason)
            data = await self._ask_workforce(
                exc,
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "pause"},
            )
            return _parse_control_result(
                data, action="pause", target=target, target_kind="agent", reason=reason
            )

    @_knows_server_async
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
        _check_control(mode, target_kind, reason)

        if mode == "studio":
            data = await self._change_run(
                "POST",
                f"/studio/v1/runs/{seg}/resume",
                json_body=body,
                headers={"Prefer": "respond-async"},  # answer when the run goes on, not when it has ended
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
            if reason is not None:  # a wrong name is said to be wrong before the reason
                await self._ask_workforce(exc, "GET", f"/workspace/workforce/agents/{seg}")
            _check_control("workspace", target_kind, reason)
            data = await self._ask_workforce(
                exc,
                "POST",
                f"/workspace/workforce/agents/{seg}/control",
                json_body={"action": "start"},
            )
            return _parse_control_result(
                data, action="resume", target=target, target_kind="agent", reason=reason
            )

    @_knows_server_async
    async def delete(self, agent: str) -> Dict[str, Any]:
        seg = _quote_seg(agent)
        mode = self._effective_mode()
        if mode == "workspace":
            data = await self._request_json(
                "DELETE", f"/workspace/workforce/agents/{seg}"
            )
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}
        if mode == "studio":
            data = await self._change_run("DELETE", f"/studio/v1/runs/{seg}")
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}
        try:
            data = await self._request_json("DELETE", f"/os/agents/{seg}")
            return data if isinstance(data, dict) else {"deleted": True, "id": agent}
        except FleetError as exc:
            if self.mode != "auto" or not _is_route_missing_error(exc):
                raise
            data = await self._ask_workforce(
                exc, "DELETE", f"/workspace/workforce/agents/{seg}"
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
