"""Typed Pydantic v2 models for the Future AGI Fleet SDK (``fi.fleet``).

All models use ``extra="allow"`` and ``populate_by_name=True`` so additive fields
returned by Omega Console, Workforce, and Studio Agent Server parse cleanly
without breaking client code.
"""

from __future__ import annotations

# typing aliases (not ``X | None``): Pydantic evaluates model field annotations
# at runtime, and this package supports Python 3.9+.
from typing import Any, Dict, List, Optional

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

TERMINAL_RUN_STATUSES = frozenset(
    {
        "done",
        "completed",
        "succeeded",
        "error",
        "failed",
        "canceled",
        "cancelled",
        "denied",
        "refused",
    }
)

WAITING_RUN_STATUSES = frozenset(
    {
        "waiting_approval",
        "awaiting_approval",
        "waiting",
        "paused",
        "interrupted",
    }
)


class _FleetModel(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    @field_validator("*", mode="wrap")
    @classmethod
    def _keep_as_sent(cls, value: Any, handler: Any, info: ValidationInfo) -> Any:
        """A field that a server sends as ``null`` reads as its default, one in another shape is kept as it was sent."""
        try:
            return handler(value)
        except ValidationError:
            if value is None and info.field_name:
                return cls.model_fields[info.field_name].get_default(call_default_factory=True)
            return value


class FleetAgent(_FleetModel):
    """A managed Fleet agent across Omega Console, Workforce, or Studio."""

    id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("id", "agentId", "agent_id", "entryId", "name"),
    )
    name: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("name", "id", "agentId", "agent_id"),
    )
    role: Optional[str] = None
    purpose: Optional[str] = None
    responsibilities: List[str] = Field(default_factory=list)
    status: Optional[str] = None
    work_mode: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("workMode", "work_mode"),
    )
    model_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("modelId", "model_id"),
    )
    deployed_model_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("deployedModelId", "deployed_model_id"),
    )
    version: Optional[int] = None
    deployed_version: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices("deployedVersion", "deployed_version"),
    )
    markdown: Optional[str] = None
    owner_account_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("ownerAccountId", "owner_account_id"),
    )
    archived: Optional[bool] = None
    unattended: Optional[bool] = None
    has_active_work: Optional[bool] = Field(
        default=None,
        validation_alias=AliasChoices("hasActiveWork", "has_active_work"),
    )
    current_work: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("currentWork", "current_work"),
    )
    capabilities: Optional[Dict[str, Any]] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("createdAt", "created_at"),
    )
    updated_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("updatedAt", "updated_at"),
    )

    @model_validator(mode="after")
    def _sync_identity(self) -> "FleetAgent":
        if self.id is None and self.name is not None:
            self.id = self.name
        elif self.name is None and self.id is not None:
            self.name = self.id
        return self


class FleetRun(_FleetModel):
    """A durable agent run (Console run, Workspace conversation, or Studio run)."""

    id: str = Field(
        default="",
        validation_alias=AliasChoices(
            "id", "runId", "run_id", "conversationId", "conversation_id"
        ),
    )
    agent_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "agentId", "agent_id", "agentName", "agent_name", "entry", "entryId"
        ),
    )
    conversation_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "conversationId", "conversation_id", "threadId", "thread_id"
        ),
    )
    status: Optional[str] = None
    title: Optional[str] = None
    input: Optional[Any] = None
    output: Optional[Any] = None
    messages: List[Dict[str, Any]] = Field(default_factory=list)
    steps: List[Dict[str, Any]] = Field(default_factory=list)
    events: List[Dict[str, Any]] = Field(default_factory=list)
    spend: Optional[Dict[str, Any]] = None
    cost_usd: Optional[float] = Field(
        default=None,
        validation_alias=AliasChoices("costUsd", "cost_usd"),
    )
    tokens: Optional[int] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    pending_approval: Optional["FleetApproval"] = Field(
        default=None,
        description="What a run of the console waits for, with the id that `approve` and `reject` take.",
        validation_alias=AliasChoices("pendingApproval", "pending_approval"),
    )
    error: Optional[Any] = None
    created_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("createdAt", "created_at"),
    )
    updated_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("updatedAt", "updated_at"),
    )
    completed_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("completedAt", "completed_at"),
    )

    @model_validator(mode="after")
    def _read_answer(self) -> "FleetRun":
        """The console sends the answer of a finished run as its last message."""
        if self.output is None and self.is_terminal and isinstance(self.messages, list) and self.messages:
            last = self.messages[-1]
            if isinstance(last, dict) and last.get("role") == "agent" and not last.get("brokenOff"):
                self.output = last.get("text")
        return self

    @property
    def is_terminal(self) -> bool:
        return str(self.status or "").lower() in TERMINAL_RUN_STATUSES

    @property
    def is_waiting(self) -> bool:
        return str(self.status or "").lower() in WAITING_RUN_STATUSES


class FleetRunPage(List[FleetRun]):
    """A page of runs: a list, with the cursor of the next page or ``None`` when there is none."""

    next_cursor: Optional[str] = None


class FleetEvent(_FleetModel):
    """One streamed SSE event emitted by an active Fleet run."""

    id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("id", "eventId", "event_id"),
    )
    seq: Optional[int] = None
    type: str = Field(
        default="message",
        validation_alias=AliasChoices("type", "event"),
    )
    run_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "runId", "run_id", "conversationId", "conversation_id"
        ),
    )
    message_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("messageId", "message_id"),
    )
    step_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("stepId", "step_id"),
    )
    role: Optional[str] = None
    delta: Optional[str] = None
    chunk: Optional[str] = None
    status: Optional[str] = None
    message: Optional[Any] = None
    step: Optional[Dict[str, Any]] = None
    approval: Optional[Dict[str, Any]] = None
    approval_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("approvalId", "approval_id"),
    )
    decision: Optional[str] = None
    cost_usd: Optional[float] = Field(
        default=None,
        validation_alias=AliasChoices("costUsd", "cost_usd"),
    )
    tokens: Optional[int] = None
    data: Optional[Any] = None
    timestamp: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("timestamp", "at", "createdAt", "created_at"),
    )
    raw: Optional[str] = None

    @model_validator(mode="after")
    def _name_approval(self) -> "FleetEvent":
        """An event that asks for an approval names it inside the request."""
        if self.approval_id is None and isinstance(self.approval, dict):
            found = self.approval.get("id")
            self.approval_id = found if isinstance(found, str) else None
        return self


def _dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


class FleetApproval(_FleetModel):
    """A pending or decided human-in-the-loop approval record.

    ``id`` is what ``approve`` and ``reject`` take. ``tool``, ``arguments`` and ``summary`` describe the call that
    waits, and ``decision`` how it was decided. The server's own fields, such as ``approval``, stay readable too.
    """

    @model_validator(mode="before")
    @classmethod
    def _read_nested(cls, data: Any) -> Any:
        """The console nests the request under ``approval``; an agent server describes the call under ``subject``."""
        if not isinstance(data, dict):
            return data
        request = _dict(data.get("approval"))
        call = _dict(request.get("review") or data.get("review") or data.get("subject"))
        times = _dict(data.get("times"))
        resolution = _dict(data.get("resolution"))
        nested = {
            "id": request.get("id"),
            "conversation_id": request.get("conversationId"),
            "tool": call.get("tool"),
            "arguments": call.get("arguments"),
            "summary": request.get("title") or data.get("title"),
            "decision": resolution.get("decision"),
            "reason": resolution.get("reason"),
            "created_at": request.get("requestedAt") or data.get("requestedAt") or times.get("requestedAt"),
            "decided_at": times.get("decidedAt"),
            "expires_at": times.get("expiresAt"),
        }
        filled = dict(data)
        for name, value in nested.items():
            alias = cls.model_fields[name].validation_alias
            names = alias.choices if isinstance(alias, AliasChoices) else [name]
            if value is not None and all(data.get(str(key)) is None for key in names):
                filled[str(names[0])] = value
        if request:  # the console gives its task here, and names a run by its conversation everywhere else
            filled["runId"] = filled.get("conversationId")
        return filled

    id: str = Field(
        default="",
        validation_alias=AliasChoices(
            "id", "approvalId", "approval_id", "interruptId", "interrupt_id"
        ),
    )
    conversation_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "conversationId", "conversation_id", "threadId", "thread_id"
        ),
    )
    run_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("runId", "run_id"),
    )
    agent_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("agentId", "agent_id"),
    )
    status: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("status", "state"),
    )
    tool: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("tool", "toolName", "tool_name", "action"),
    )
    arguments: Optional[Any] = None
    summary: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("summary", "description", "prompt"),
    )
    decision: Optional[str] = None
    reason: Optional[str] = None
    allowed: List[str] = Field(default_factory=list)
    created_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("createdAt", "created_at"),
    )
    decided_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("decidedAt", "decided_at"),
    )
    expires_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("expiresAt", "expires_at"),
    )


class FleetApprovalDecision(_FleetModel):
    """Result of approving or rejecting a Fleet approval."""

    approval_id: str = Field(
        default="",
        validation_alias=AliasChoices(
            "approvalId", "approval_id", "id", "interruptId", "interrupt_id"
        ),
    )
    decision: str = ""
    status: Optional[str] = None
    reason: Optional[str] = None
    at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("at", "decidedAt", "decided_at"),
    )
    duplicate: bool = False
    decided_by: Optional[Any] = Field(
        default=None,
        validation_alias=AliasChoices("decidedBy", "decided_by"),
    )
    grant: Optional[Dict[str, Any]] = None


class FleetSchedule(_FleetModel):
    """A recurring Fleet schedule or Studio cron."""

    id: str = Field(
        default="",
        validation_alias=AliasChoices("id", "scheduleId", "schedule_id", "cronId"),
    )
    title: Optional[str] = None
    prompt: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("prompt", "input"),
    )
    cadence: Optional[Any] = Field(
        default=None,
        validation_alias=AliasChoices("cadence", "schedule"),
    )
    enabled: Optional[bool] = None
    paused: Optional[bool] = None
    agent_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("agentId", "agent_id", "entry"),
    )
    kind: Optional[str] = None
    next_run_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("nextRunAt", "next_run_at"),
    )
    last_run_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("lastRunAt", "last_run_at"),
    )
    runs: List[Dict[str, Any]] = Field(default_factory=list)
    duplicate: Optional[bool] = None
    created_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("createdAt", "created_at"),
    )
    updated_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("updatedAt", "updated_at"),
    )

    @model_validator(mode="after")
    def _fill_in(self) -> "FleetSchedule":
        """The console says ``enabled`` and an agent server ``paused``: both can be read for either. The console names
        the agent in the plan of the schedule."""
        plan = (self.model_extra or {}).get("automation")
        if self.agent_id is None and isinstance(plan, dict):
            named = [step.get("agentId") for step in plan.get("actions") or [] if isinstance(step, dict)]
            self.agent_id = next((name for name in named if isinstance(name, str)), None)
        if self.enabled is None and self.paused is not None:
            self.enabled = not self.paused
        elif self.paused is None and self.enabled is not None:
            self.paused = not self.enabled
        return self


class FleetTrigger(_FleetModel):
    """A signed webhook trigger bound to a Fleet agent."""

    id: str = Field(
        default="",
        validation_alias=AliasChoices("id", "triggerId", "trigger_id"),
    )
    agent_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("agentId", "agent_id"),
    )
    protocol: Optional[str] = None
    version: Optional[int] = None
    has_secret: Optional[bool] = Field(
        default=None,
        validation_alias=AliasChoices("hasSecret", "has_secret"),
    )
    # Returned once on create/rotate; excluded from repr so logs do not leak it.
    secret: Optional[str] = Field(default=None, repr=False)
    previous_secret_valid_until: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "previousSecretValidUntil", "previous_secret_valid_until"
        ),
    )
    created_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("createdAt", "created_at"),
    )
    updated_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("updatedAt", "updated_at"),
    )


class FleetTriggerReceipt(_FleetModel):
    """Audit receipt returned by signed trigger delivery or receipt listing."""

    id: str = Field(
        default="",
        validation_alias=AliasChoices("id", "receiptId", "receipt_id"),
    )
    at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("at", "timestamp", "createdAt", "created_at"),
    )
    status: Optional[str] = None
    stages: List[str] = Field(default_factory=list)
    secret: Optional[str] = None
    reason: Optional[str] = None
    run_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("runId", "run_id"),
    )
    conversation_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("conversationId", "conversation_id"),
    )


class FleetBudgetCap(_FleetModel):
    """One authoritative cost-cap row inside a budget snapshot."""

    cap_id: str = Field(
        default="",
        validation_alias=AliasChoices("capId", "cap_id", "id"),
    )
    scope: Optional[Dict[str, Any]] = None
    window: Optional[Dict[str, Any]] = None
    availability: Optional[str] = None
    unit: Optional[str] = None
    limit: Optional[int] = None
    policy_revision: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("policyRevision", "policy_revision"),
    )
    editable: Optional[bool] = None
    constraints: Optional[Dict[str, Any]] = None
    existing_runs: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("existingRuns", "existing_runs"),
    )
    reason: Optional[str] = None


class FleetBudgetSnapshot(_FleetModel):
    """Authoritative cost-cap snapshot returned by ``/workspace/cost-caps``.

    ``revision`` is what the next ``budgets.set`` passes as ``expected_revision``.
    """

    @model_validator(mode="before")
    @classmethod
    def _read_answer(cls, data: Any) -> Any:
        """The server puts the snapshot under ``costCaps``."""
        if isinstance(data, dict) and isinstance(data.get("costCaps"), dict):
            return data["costCaps"]
        return data

    subject: Optional[Dict[str, Any]] = None
    selection: Optional[Dict[str, Any]] = None
    source: Optional[Dict[str, Any]] = None
    availability: Optional[str] = None
    revision: Optional[str] = None
    caps: List[FleetBudgetCap] = Field(default_factory=list)
    propagation: Optional[Dict[str, Any]] = None


class FleetForkResult(_FleetModel):
    """Result of forking or rewinding a Fleet run."""

    id: str = Field(
        default="",
        validation_alias=AliasChoices(
            "id",
            "runId",
            "run_id",
            "conversationId",
            "conversation_id",
            "threadId",
            "thread_id",
        ),
    )
    source_run_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "sourceRunId",
            "source_run_id",
            "sourceConversationId",
            "parentConversationId",
            "parentRunId",
        ),
    )
    conversation_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("conversationId", "conversation_id"),
    )
    thread_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("threadId", "thread_id"),
    )
    checkpoint_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("checkpointId", "checkpoint_id"),
    )
    up_to_message_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("upToMessageId", "up_to_message_id"),
    )
    step: Optional[int] = None
    status: Optional[str] = None
    conversation: Optional[Dict[str, Any]] = None
    run: Optional[FleetRun] = None
    duplicate: Optional[bool] = None
    created_at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("createdAt", "created_at"),
    )

    @model_validator(mode="after")
    def _backfill_id(self) -> "FleetForkResult":
        if not self.id:
            if self.run and self.run.id:
                self.id = self.run.id
            elif isinstance(self.conversation, dict) and isinstance(
                self.conversation.get("id"), str
            ):
                self.id = self.conversation["id"]
            elif self.conversation_id:
                self.id = self.conversation_id
            elif self.thread_id:
                self.id = self.thread_id
        return self


class FleetControlResult(_FleetModel):
    """Result of pausing or resuming an agent or run."""

    ok: bool = True
    action: Optional[str] = None
    target: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "target", "id", "agentId", "agent_id", "conversationId", "runId", "name"
        ),
    )
    target_kind: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("targetKind", "target_kind"),
    )
    status: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("status", "processStatus", "runStatus"),
    )
    reason: Optional[str] = None
    process_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("processId", "process_id"),
    )
    agent: Optional[FleetAgent] = None
    at: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("at", "updatedAt", "updated_at"),
    )


class FleetLogEntry(_FleetModel):
    """One log, step, or transcript entry for a Fleet run."""

    id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("id", "stepId", "step_id", "messageId", "eventId"),
    )
    seq: Optional[int] = None
    timestamp: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "timestamp", "at", "occurredAt", "createdAt", "created_at"
        ),
    )
    level: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("level", "severity", "stream"),
    )
    type: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("type", "kind", "role"),
    )
    message: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("message", "content", "text", "summary", "chunk"),
    )
    step_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("stepId", "step_id"),
    )
    data: Optional[Dict[str, Any]] = None


__all__ = [
    "FleetAgent",
    "FleetApproval",
    "FleetApprovalDecision",
    "FleetBudgetCap",
    "FleetBudgetSnapshot",
    "FleetControlResult",
    "FleetEvent",
    "FleetForkResult",
    "FleetLogEntry",
    "FleetRun",
    "FleetRunPage",
    "FleetSchedule",
    "FleetTrigger",
    "FleetTriggerReceipt",
    "TERMINAL_RUN_STATUSES",
    "WAITING_RUN_STATUSES",
]
