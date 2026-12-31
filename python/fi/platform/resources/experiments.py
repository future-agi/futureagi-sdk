"""Hand-written additions to `client.experiments`.

Provides typed run sources, the `ExperimentRun` / `AsyncExperimentRun` handle
(wait, rows, stats, eval_stats, download, cancel/stop, rerun, rerun_cells,
compare, add_eval, run_evaluations), and `client.experiments.run(...)` supporting
both structured experiment-create responses and legacy string fallbacks.

Target service & credentials:
    Targets the Future AGI platform (`FI_BASE_URL`) using workspace credentials
    (`FI_API_KEY` and `FI_SECRET_KEY`). Distinct from Omega local score
    comparison and Omega server runtime workflows.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Union,
)
from urllib.parse import quote, urlparse

from fi.experiments._verdict import exception_text, returned_status
from fi.utils._json_values import refuse, to_json_value

from ...utils._lists import as_list, one_list
from .._errors import NotFoundError
from .._transport import RequestOptions
from .base import AsyncExperimentsResource, ExperimentsResource

ExperimentType = Literal["llm", "tts", "stt", "image"]

EXPERIMENT_TERMINAL = frozenset(
    {
        "completed",
        "complete",
        "failed",
        "error",
        "stopped",
        "cancelled",
        "canceled",
        "partial",
    }
)


@dataclass(frozen=True)
class PromptSource:
    """Saved prompt template version + model source for an experiment run."""

    prompt_id: str
    prompt_version: str
    model: Union[str, Dict[str, Any]]
    name: Optional[str] = None
    model_params: Dict[str, Any] = field(default_factory=dict)
    configuration: Dict[str, Any] = field(default_factory=dict)
    output_format: str = "string"

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "prompt_id": self.prompt_id,
            "prompt_version": self.prompt_version,
            "model": self.model,
            "model_params": dict(self.model_params),
            "configuration": dict(self.configuration),
            "output_format": self.output_format,
        }
        if self.name:
            payload["name"] = self.name
        return payload


@dataclass(frozen=True)
class AgentSource:
    """Published agent graph version source for an LLM experiment run."""

    agent_id: str
    agent_version: str
    name: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "agent_id": self.agent_id,
            "agent_version": self.agent_version,
        }
        if self.name:
            payload["name"] = self.name
        return payload


@dataclass(frozen=True)
class InlineMessagesSource:
    """Inline messages source for ``tts``, ``stt``, and ``image`` experiments.

    LLM experiments must use :class:`PromptSource` with ``prompt_id`` and
    ``prompt_version`` because the backend does not accept inline messages for
    that experiment type.
    """

    messages: List[Dict[str, Any]]
    model: Union[str, Dict[str, Any]]
    name: Optional[str] = None
    model_params: Dict[str, Any] = field(default_factory=dict)
    configuration: Dict[str, Any] = field(default_factory=dict)
    output_format: str = "string"
    voice_input_column_id: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "messages": [dict(m) for m in as_list(self.messages)],
            "model": self.model,
            "model_params": dict(self.model_params),
            "configuration": dict(self.configuration),
            "output_format": self.output_format,
        }
        if self.name:
            payload["name"] = self.name
        if self.voice_input_column_id:
            payload["voice_input_column_id"] = self.voice_input_column_id
        return payload


@dataclass(frozen=True)
class EvalMetric:
    """Inline evaluation metric configuration for an experiment run."""

    template_id: str
    name: str
    config: Dict[str, Any] = field(default_factory=dict)
    model: str = ""
    error_localizer: bool = False
    kb_id: Optional[str] = None
    composite_weight_overrides: Optional[Dict[str, Any]] = None
    pinned_version_id: Optional[str] = None
    eval_type: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "template_id": self.template_id,
            "name": self.name,
            "config": dict(self.config),
            "model": self.model,
            "error_localizer": self.error_localizer,
        }
        if self.kb_id is not None:
            payload["kb_id"] = self.kb_id
        if self.composite_weight_overrides is not None:
            payload["composite_weight_overrides"] = dict(self.composite_weight_overrides)
        if self.pinned_version_id is not None:
            payload["pinned_version_id"] = self.pinned_version_id
        if self.eval_type is not None:
            payload["eval_type"] = self.eval_type
        return payload


def _normalize_http_headers(
    headers: Optional[Union[Mapping[str, Any], Sequence[Mapping[str, Any]]]],
) -> List[Dict[str, Any]]:
    """Normalize dict or list headers to HttpExperimentHeaderSerializer items."""
    if not headers:
        return []
    if isinstance(headers, Mapping):
        return [{"name": str(k), "value": "" if v is None else str(v)} for k, v in headers.items()]
    return [dict(item) for item in headers]


def _normalize_http_body_template(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value)


def _normalize_http_audio(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return "text"


@dataclass(frozen=True)
class HttpSource:
    """Typed HTTP endpoint source (`target_type="http"`) for an experiment run (W3)."""

    url: str
    method: str = "POST"
    headers: Union[Dict[str, str], Sequence[Mapping[str, Any]]] = field(default_factory=dict)
    body_template: Optional[Any] = None
    output_path: Optional[str] = None
    streaming: bool = False
    audio: Optional[Union[str, Dict[str, Any]]] = None
    variable_mapping: Dict[str, Any] = field(default_factory=dict)
    timeout_seconds: Optional[int] = None
    name: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        http_cfg: Dict[str, Any] = {
            "url": self.url,
            "method": self.method.upper(),
            "headers": _normalize_http_headers(self.headers),
            "streaming": self.streaming,
        }
        if self.body_template is not None:
            http_cfg["body_template"] = _normalize_http_body_template(self.body_template)
        if self.output_path is not None:
            http_cfg["output_path"] = self.output_path
        normalized_audio = _normalize_http_audio(self.audio)
        if normalized_audio is not None:
            http_cfg["audio"] = normalized_audio
        if self.timeout_seconds is not None:
            http_cfg["timeout_seconds"] = int(self.timeout_seconds)
        payload: Dict[str, Any] = {
            "target_type": "http",
            "http": http_cfg,
            "variable_mapping": dict(self.variable_mapping),
        }
        if self.name:
            payload["name"] = self.name
        return payload


@dataclass(frozen=True)
class A2ASource:
    """Typed A2A agent source (`target_type="a2a"`) for an experiment run (W4)."""

    card_url: Optional[str] = None
    card: Optional[Dict[str, Any]] = None
    skill_id: Optional[str] = None
    text_column: Optional[str] = None
    data_columns: Optional[Sequence[str]] = None
    context_column: Optional[str] = None
    auth: Optional[Dict[str, Any]] = None
    name: Optional[str] = None

    def __post_init__(self) -> None:
        has_url = isinstance(self.card_url, str) and bool(self.card_url.strip())
        has_card = isinstance(self.card, Mapping) and len(self.card) > 0
        if not has_url and not has_card:
            raise ValueError("A2ASource requires card_url or card.")

    def to_payload(self) -> Dict[str, Any]:
        a2a_cfg: Dict[str, Any] = {}
        if self.card_url is not None:
            a2a_cfg["card_url"] = self.card_url
        if self.card is not None:
            a2a_cfg["card"] = dict(self.card)
        if self.skill_id is not None:
            a2a_cfg["skill_id"] = self.skill_id
        if self.text_column is not None:
            a2a_cfg["text_column"] = self.text_column
        if self.data_columns is not None:
            a2a_cfg["data_columns"] = as_list(self.data_columns)
        if self.context_column is not None:
            a2a_cfg["context_column"] = self.context_column
        if self.auth is not None:
            a2a_cfg["auth"] = dict(self.auth)
        payload: Dict[str, Any] = {"target_type": "a2a", "a2a": a2a_cfg}
        if self.name:
            payload["name"] = self.name
        return payload


@dataclass(frozen=True)
class McpToolSource:
    """Typed MCP tool source (`target_type="mcp_tool"`) for an experiment run (W5)."""

    server: Union[str, Mapping[str, Any]]
    tool: str
    arguments: Dict[str, Any] = field(default_factory=dict)
    side_effects: str = "stubs"
    auth: Optional[Dict[str, Any]] = None
    headers: Optional[Union[Dict[str, str], Sequence[Mapping[str, Any]]]] = None
    name: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        server_cfg = (
            {"transport": "http", "url": self.server}
            if isinstance(self.server, str)
            else dict(self.server)
        )
        mcp_cfg: Dict[str, Any] = {
            "server": server_cfg,
            "tool": self.tool,
            "arguments": dict(self.arguments),
            "side_effects": self.side_effects,
        }
        if self.auth is not None:
            mcp_cfg["auth"] = dict(self.auth)
        if self.headers is not None:
            mcp_cfg["headers"] = _normalize_http_headers(self.headers)
        payload: Dict[str, Any] = {"target_type": "mcp_tool", "mcp_tool": mcp_cfg}
        if self.name:
            payload["name"] = self.name
        return payload


@dataclass(frozen=True)
class VoiceSource:
    """Typed voice agent source (`target_type="http"`, `protocol="voice"`) for an experiment run (W8)."""

    agent_definition_id: str
    scenario_id: Optional[str] = None
    variable_mapping: Dict[str, Any] = field(default_factory=dict)
    name: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        http_cfg: Dict[str, Any] = {
            "protocol": "voice",
            "agent_definition_id": self.agent_definition_id,
        }
        if self.scenario_id is not None:
            http_cfg["scenario_id"] = self.scenario_id
        payload: Dict[str, Any] = {
            "target_type": "http",
            "http": http_cfg,
            "variable_mapping": dict(self.variable_mapping),
        }
        if self.name:
            payload["name"] = self.name
        return payload


@dataclass(frozen=True)
class HarnessSource:
    """Typed agent harness source (`target_type="harness"`) for an experiment run (W9)."""

    harness_config: Dict[str, Any] = field(default_factory=dict)
    name: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "target_type": "harness",
            "harness_config": dict(self.harness_config),
        }
        if self.name:
            payload["name"] = self.name
        return payload


ExperimentSource = Union[
    PromptSource,
    AgentSource,
    InlineMessagesSource,
    HttpSource,
    A2ASource,
    McpToolSource,
    VoiceSource,
    HarnessSource,
    Mapping[str, Any],
]
ExperimentEvalInput = Union[EvalMetric, Mapping[str, Any]]


def _serialize_source(source: ExperimentSource) -> Dict[str, Any]:
    if hasattr(source, "to_payload"):
        return source.to_payload()  # type: ignore[union-attr]
    if isinstance(source, Mapping):
        if "target_type" not in source and (
            "card_url" in source or "cardUrl" in source or source.get("kind") == "a2a"
        ):
            a2a_cfg: Dict[str, Any] = {}
            card_url = source.get("card_url") if "card_url" in source else source.get("cardUrl")
            if card_url is not None:
                a2a_cfg["card_url"] = card_url
            if source.get("card") is not None:
                a2a_cfg["card"] = dict(source["card"])
            skill_id = source.get("skill_id") if "skill_id" in source else source.get("skillId")
            if skill_id is not None:
                a2a_cfg["skill_id"] = skill_id
            text_col = source.get("text_column") if "text_column" in source else source.get("textColumn")
            if text_col is not None:
                a2a_cfg["text_column"] = text_col
            data_cols = one_list(data_columns=source.get("data_columns"), dataColumns=source.get("dataColumns"))
            if data_cols is not None:
                a2a_cfg["data_columns"] = data_cols
            ctx_col = source.get("context_column") if "context_column" in source else source.get("contextColumn")
            if ctx_col is not None:
                a2a_cfg["context_column"] = ctx_col
            if source.get("auth") is not None:
                a2a_cfg["auth"] = dict(source["auth"])
            out: Dict[str, Any] = {"target_type": "a2a", "a2a": a2a_cfg}
            if source.get("name"):
                out["name"] = source["name"]
            return out
        payload = dict(source)
        if isinstance(payload.get("messages"), Mapping):
            payload["messages"] = [payload["messages"]]
        return payload
    raise TypeError(f"Unsupported experiment source type: {type(source).__name__}")


def _normalize_uuid_identifier(value: Any) -> Any:
    return str(value) if isinstance(value, uuid.UUID) else value


def _normalize_uuid_identifiers(values: Optional[Any]) -> Optional[List[Any]]:
    if values is None:
        return None
    return [_normalize_uuid_identifier(value) for value in as_list(values)]


def _reject_inline_scores(items: Sequence[Mapping[str, Any]]) -> None:
    score_keys = ("score", "scores", "passed")
    for index, item in enumerate(items, start=1):
        present = [key for key in score_keys if key in item]
        if present:
            fields = ", ".join(present)
            raise ValueError(
                f"upload_results does not accept inline {fields} fields (row {index}). To have scores on the "
                "platform, create the run with evaluator_metric_ids and call evaluate_external_run() with the "
                "evaluator_version_id of the run and a mapping such as {'output': 'output'}, or send score_refs "
                "for these evaluators."
            )


def _uuid_text_or_refuse(value: Any) -> Any:
    """`refuse` for `to_json_value` that takes UUID objects. It also gets the keys, which stay as they are."""
    if isinstance(value, uuid.UUID):
        return str(value)
    return value if value is None or isinstance(value, (str, int, float)) else refuse(value)


def _refuse_empty_replacement(body: Mapping[str, Any]) -> None:
    """A full update removes every source that is not listed, so an empty list would remove all with their results."""
    if not body["append_only"] and not body["prompt_config"]:
        raise ValueError(
            "sources is empty: append_only=False replaces all sources of the experiment, so nothing was sent. "
            "List the sources to keep."
        )


def _validate_external_evaluation_scope(
    evaluator_version_id: Optional[str],
    item_ids: Optional[Sequence[str]],
    mapping: Optional[Mapping[str, str]],
) -> tuple[str, Optional[List[str]], Optional[Dict[str, str]]]:
    version_id = str(evaluator_version_id or "").strip()
    normalized_item_ids = _normalize_uuid_identifiers(item_ids)
    normalized_mapping = dict(mapping) if mapping is not None else None
    if not version_id and (not normalized_item_ids or not normalized_mapping):
        raise ValueError(
            "evaluator_version_id is required unless both non-empty item_ids and mapping are provided."
        )
    return version_id, normalized_item_ids, normalized_mapping


def _serialize_eval(metric: ExperimentEvalInput) -> Dict[str, Any]:
    if hasattr(metric, "to_payload"):
        return metric.to_payload()  # type: ignore[union-attr]
    if isinstance(metric, Mapping):
        return dict(metric)
    raise TypeError(f"Unsupported eval metric type: {type(metric).__name__}")


def _extract_result(payload: Any) -> Any:
    if isinstance(payload, Mapping) and "result" in payload:
        return payload["result"]
    return payload


def _parse_experiment_fields(payload: Any, fallback_name: Optional[str] = None, fallback_dataset_id: Optional[str] = None) -> Dict[str, Any]:
    data = _extract_result(payload)
    if isinstance(data, Mapping):
        raw_exp_id = data.get("experiment_id") or data.get("id")
        exp_id = str(raw_exp_id) if raw_exp_id not in (None, "") else ""
        # Never fabricate run_id from experiment_id during parsing so refresh()/wait()
        # never clobbers a distinct run_id with experiment_id (and handle null run_id).
        raw_run_id = data.get("run_id")
        run_id = str(raw_run_id) if raw_run_id not in (None, "") else ""
        return {
            "id": exp_id,
            "experiment_id": exp_id,
            "run_id": run_id,
            "name": str(data.get("name") or fallback_name or ""),
            "status": str(data.get("status") or ""),
            "dataset_id": str(data.get("dataset_id") or fallback_dataset_id or ""),
            "snapshot_dataset_id": data.get("snapshot_dataset_id"),
            "experiment_type": str(data.get("experiment_type") or "llm"),
            "workflow_id": data.get("workflow_id"),
            "message": str(data.get("message") or ""),
            "raw": dict(data),
        }
    plain_id = ""
    if isinstance(data, str):
        candidate = data.strip()
        if candidate and " " not in candidate and "/" not in candidate:
            plain_id = candidate
    return {
        "id": plain_id,
        "experiment_id": plain_id,
        "run_id": "",
        "name": str(fallback_name or ""),
        "status": "started",
        "dataset_id": str(fallback_dataset_id or ""),
        "snapshot_dataset_id": None,
        "experiment_type": "llm",
        "workflow_id": None,
        "message": str(data) if data is not None else "",
        "raw": {"result": data},
    }


def _extract_status(detail: Any) -> str:
    data = _extract_result(detail)
    if isinstance(data, Mapping):
        raw_status = data.get("status") or data.get("state") or ""
        return str(raw_status).strip().lower()
    raw_status = getattr(data, "status", None) or getattr(data, "state", None) or ""
    return str(raw_status).strip().lower()


def _is_terminal_status(status: str) -> bool:
    return bool(status) and status.strip().lower() in EXPERIMENT_TERMINAL


# Arguments kept for compatibility: the server has no field for them and answers 400.
_RECORD_RUN_REFUSED = {
    "items": "Send outputs to a run with upload_results().",
    "outputs": "Send outputs to a run with upload_results().",
    "scores": "Score a run with run_evaluations(), or evaluate_external_run() for uploaded results.",
    "judgements": "Save a judgement with pairwise_preference().",
    "status": "Only a finished run can be recorded, and it keeps its own status.",
    "metadata": "Give metadata to upload_results() when the run is created.",
}
_TRACE_RUN_REFUSED = {
    "trace_ids": (
        "Choose the traces with project_id and, if needed, window and filters. A trace belongs to a row when its root "
        "span has the row's example id in the attribute named by match_key."
    ),
}


def _refuse_arguments(method: str, refused: Mapping[str, str], given: Mapping[str, Any]) -> None:
    for name, value in given.items():
        if value is not None:
            hint = refused.get(name, "")
            raise ValueError(f"{method}() cannot send {name!r}: the server does not take it. {hint}".rstrip())


def _validate_wait_args(timeout: float, poll_interval: float) -> None:
    if timeout <= 0 or poll_interval <= 0:
        raise ValueError("timeout and poll_interval must be positive")


def _extract_list_items(payload: Any) -> List[Dict[str, Any]]:
    data = _extract_result(payload)
    if isinstance(data, list):
        return [dict(item) for item in data if isinstance(item, Mapping)]
    if isinstance(data, Mapping):
        for key in ("results", "experiments", "items", "data"):
            val = data.get(key)
            if isinstance(val, list):
                return [dict(item) for item in val if isinstance(item, Mapping)]
    return []



def _validate_http_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Refusing to open non-http(s) URL: {url!r}")
    return url


def _resolve_experiment_ui_base_url(
    resource: Any,
    base_url: str | None = None,
) -> str:
    candidate = (base_url or "").strip()
    if not candidate:
        candidate = (os.environ.get("FI_APP_URL") or "").strip()
    if not candidate:
        transport = getattr(resource, "_t", None)
        cfg = getattr(transport, "_config", None) or getattr(transport, "config", None)
        cfg_base = getattr(cfg, "base_url", None) if cfg is not None else None
        if isinstance(cfg_base, str) and cfg_base.strip():
            candidate = cfg_base.strip()
    if not candidate:
        candidate = (os.environ.get("FI_BASE_URL") or "https://app.futureagi.com").strip()
    return candidate.rstrip("/")


def _recorded_run_ids(raw: Mapping[str, Any]) -> List[str]:
    """The runs an experiment detail lists; the reply to a new experiment names its workflow instead."""
    runs = raw.get("runs")
    if not isinstance(runs, list):
        return []
    return [str(r["run_id"]) for r in runs if isinstance(r, Mapping) and r.get("run_id")]


def _known_run_id(run_id: str, workflow_id: Optional[str], raw: Mapping[str, Any]) -> str:
    """``run_id``, or the only recorded run when it is empty or the workflow. Empty when no single run is known."""
    if run_id and run_id != workflow_id:
        return run_id
    recorded = _recorded_run_ids(raw)
    return recorded[0] if len(recorded) == 1 else ""


def _only_recorded_run_id(raw: Mapping[str, Any], not_found: NotFoundError) -> str:
    """The run to read after ``not_found``, which is raised again when the detail does not name exactly one."""
    recorded = _recorded_run_ids(raw)
    if not recorded:
        raise not_found
    if len(recorded) > 1:
        labels = {str(r.get("run_id")): r.get("name") or r.get("label") for r in raw["runs"] if isinstance(r, Mapping)}
        listed = ", ".join(f"{run_id} ({labels[run_id]})" if labels[run_id] else run_id for run_id in recorded)
        message = f"This experiment has several runs; pass run_id, one of: {listed}"
        raise NotFoundError(message, response=not_found.response, body=not_found.body) from None
    return recorded[0]


def _build_experiment_trace_url(
    *,
    experiment_id: str,
    run_id: str,
    dataset_id: str,
    raw: Mapping[str, Any],
    base_url: str,
    trace_id: str | None = None,
    project_id: str | None = None,
    explicit_base_url: bool = False,
    workflow_id: str | None = None,
) -> str | None:
    origin = base_url.strip().rstrip("/")
    if trace_id is not None:
        tid = trace_id.strip()
        if not tid:
            return None
        _validate_http_url(origin)
        pid = (project_id or str(raw.get("project_id") or "")).strip()
        if pid:
            return (
                f"{origin}/dashboard/observe/{quote(pid, safe='')}"
                f"/trace/{quote(tid, safe='')}"
            )
        return f"{origin}/dashboard/observe/traces/{quote(tid, safe='')}"

    if not explicit_base_url:
        raw_trace_url = raw.get("trace_url") or raw.get("traces_url")
        if isinstance(raw_trace_url, str) and raw_trace_url.strip():
            return _validate_http_url(raw_trace_url.strip())

    _validate_http_url(origin)
    run_id = _known_run_id(run_id, workflow_id, raw)
    if experiment_id and dataset_id:
        url = (
            f"{origin}/dashboard/develop/experiment/{quote(experiment_id, safe='')}/traces"
            f"?datasetId={quote(dataset_id, safe='')}"
        )
        if run_id:
            url += f"&run={quote(run_id, safe='')}"
        return url
    if dataset_id and run_id:
        return (
            f"{origin}/dashboard/develop/{quote(dataset_id, safe='')}"
            f"?tab=experiments&run={quote(run_id, safe='')}"
        )
    if not explicit_base_url:
        raw_app_url = raw.get("app_url")
        if isinstance(raw_app_url, str) and raw_app_url.strip():
            return _validate_http_url(raw_app_url.strip())
    if experiment_id:
        return f"{origin}/dashboard/develop/experiment/{quote(experiment_id, safe='')}/traces"
    if run_id:
        return f"{origin}/dashboard/develop/experiment/{quote(run_id, safe='')}/traces"
    return None


class ExperimentRun:
    """Sync handle for a dataset experiment run (wait, rows, stats, download, cancel)."""

    def __init__(self, resource: "Experiments", fields: Dict[str, Any]) -> None:
        self._resource = resource
        self._apply(fields)

    def _apply(self, fields: Dict[str, Any]) -> None:
        prev_run_id = getattr(self, "run_id", "")
        self.id: str = str(fields.get("id") or fields.get("experiment_id") or "")
        self.experiment_id: str = self.id
        self.run_id: str = str(fields.get("run_id") or prev_run_id or "")
        self.name: str = str(fields.get("name") or "")
        self.status: str = str(fields.get("status") or "")
        self.dataset_id: str = str(fields.get("dataset_id") or "")
        self.snapshot_dataset_id: Optional[str] = fields.get("snapshot_dataset_id")
        self.experiment_type: str = str(fields.get("experiment_type") or "llm")
        # The detail that refresh() reads does not name the workflow.
        self.workflow_id: Optional[str] = fields.get("workflow_id") or getattr(self, "workflow_id", None)
        self.message: str = str(fields.get("message") or "")
        self.raw: Dict[str, Any] = dict(fields.get("raw") or {})

    @property
    def is_terminal(self) -> bool:
        return _is_terminal_status(self.status)

    def refresh(self, *, options: Optional[RequestOptions] = None) -> "ExperimentRun":
        detail = self._resource._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(self.experiment_id, safe='')}/",
            unwrap=None,
            options=options,
        )
        parsed = _parse_experiment_fields(
            detail, fallback_name=self.name, fallback_dataset_id=self.dataset_id
        )
        if not parsed["id"]:
            parsed["id"] = self.id
            parsed["experiment_id"] = self.experiment_id
        if not parsed["run_id"]:
            parsed["run_id"] = self.run_id
        self._apply(parsed)
        return self

    def wait(
        self,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        on_poll: Optional[Callable[["ExperimentRun"], None]] = None,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> "ExperimentRun":
        """Poll until the experiment reaches a terminal status or raise TimeoutError."""
        _validate_wait_args(timeout, poll_interval)
        deadline = time.monotonic() + timeout
        while True:
            self.refresh(options=options)
            if on_poll is not None:
                on_poll(self)
            if self.is_terminal:
                return self
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"experiment {self.experiment_id} did not finish within {timeout:g}s (last status: {self.status or 'unknown'})"
                )
            sleep_fn(min(poll_interval, remaining))

    def rows(
        self,
        *,
        page: int = 1,
        page_size: int = 50,
        row_id: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return self._resource.rows(
            self.experiment_id,
            page=page,
            page_size=page_size,
            row_id=row_id,
            options=options,
        )

    def stats(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        return self._resource.stats(self.experiment_id, options=options)

    def eval_stats(
        self, evaluation_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        return self._resource.eval_stats(self.experiment_id, evaluation_id, options=options)

    def traces(
        self,
        *,
        run_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        options: RequestOptions | None = None,
    ) -> dict[str, Any]:
        """Fetch traces joined to this experiment run.

        An experiment with several sources has one run per source; name one with ``run_id``.
        """
        target_id = (
            run_id or _known_run_id(self.run_id, self.workflow_id, self.raw) or self.run_id or self.experiment_id
        )
        if not target_id:
            raise ValueError("ExperimentRun has no run_id or experiment_id.")

        def fetch(target: str) -> Any:
            return self._resource._t.raw(
                "GET",
                f"/model-hub/experiment-runs/{quote(target, safe='')}/traces/",
                query={"limit": limit, "offset": offset},
                unwrap=None,
                options=options,
            )

        try:
            res = fetch(target_id)
        except NotFoundError as exc:
            if run_id or not self.experiment_id:
                raise
            recorded = _only_recorded_run_id(self.refresh(options=options).raw, exc)
            if recorded == target_id:
                raise
            res = fetch(recorded)
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def trace_url(
        self,
        trace_id: str | None = None,
        *,
        project_id: str | None = None,
        base_url: str | None = None,
    ) -> str | None:
        """Return the UI traces URL for this experiment run or a specific trace ID."""
        resolved_base = _resolve_experiment_ui_base_url(self._resource, base_url=base_url)
        return _build_experiment_trace_url(
            experiment_id=self.experiment_id,
            run_id=self.run_id,
            dataset_id=self.dataset_id,
            raw=self.raw,
            base_url=resolved_base,
            trace_id=trace_id,
            project_id=project_id,
            explicit_base_url=base_url is not None,
            workflow_id=self.workflow_id,
        )

    def open_trace(
        self,
        trace_id: str | None = None,
        *,
        project_id: str | None = None,
        base_url: str | None = None,
        opener: Callable[[str], Any] | None = None,
    ) -> str:
        """Open this run's traces page (or a specific trace) in the browser and return the URL."""
        url = self.trace_url(trace_id, project_id=project_id, base_url=base_url)
        if not url:
            raise ValueError(
                "Cannot build trace URL: ExperimentRun has no experiment_id, run_id, or trace_id."
            )
        _validate_http_url(url)
        if opener is not None:
            opener(url)
        else:
            webbrowser.open(url)
        return url

    def open(
        self,
        *,
        trace_id: str | None = None,
        project_id: str | None = None,
        base_url: str | None = None,
        opener: Callable[[str], Any] | None = None,
    ) -> str:
        """Open this experiment run's traces view in the browser and return the URL."""
        return self.open_trace(
            trace_id, project_id=project_id, base_url=base_url, opener=opener
        )

    def download(
        self,
        path: Optional[Union[str, Path]] = None,
        *,
        format: Optional[str] = None,
        file_path: Optional[Union[str, Path]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Union[bytes, Path]:
        """Download experiment results (the platform endpoint currently returns CSV only)."""
        return self._resource.download(
            self.experiment_id,
            file_path=file_path if file_path is not None else path,
            format=format,
            options=options,
        )

    def stop(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = self._resource.stop(self.experiment_id, options=options)
        self.status = "stopped"
        return res

    def cancel(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        """Alias for `stop()`."""
        return self.stop(options=options)

    def rerun(
        self,
        *,
        name: Optional[str] = None,
        use_temporal: Optional[bool] = None,
        max_concurrent_rows: Optional[int] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Any:
        return self._resource.rerun(
            self.experiment_id,
            name=name,
            use_temporal=use_temporal,
            max_concurrent_rows=max_concurrent_rows,
            options=options,
            **extra,
        )

    def rerun_cells(
        self,
        *,
        source_ids: Optional[Sequence[str]] = None,
        cells: Optional[Union[Sequence[Mapping[str, Any]], Mapping[str, Sequence[str]]]] = None,
        user_eval_metric_ids: Optional[Sequence[str]] = None,
        evaluator_version_ids: Optional[Mapping[str, str]] = None,
        acknowledge_http_side_effects: Optional[bool] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return self._resource.rerun_cells(
            self.experiment_id,
            source_ids=source_ids,
            cells=cells,
            user_eval_metric_ids=user_eval_metric_ids,
            evaluator_version_ids=evaluator_version_ids,
            acknowledge_http_side_effects=acknowledge_http_side_effects,
            options=options,
        )

    def compare(
        self,
        *,
        eval_template_ids: Optional[Sequence[str]] = None,
        weights: Optional[Mapping[str, Any]] = None,
        compare_experiment_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        return self._resource.compare(
            self.experiment_id,
            eval_template_ids=eval_template_ids,
            weights=weights,
            compare_experiment_ids=compare_experiment_ids,
            options=options,
            **extra,
        )

    def add_eval(
        self, metric: ExperimentEvalInput, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        return self._resource.add_eval(self.experiment_id, metric, options=options)

    def run_evaluations(
        self,
        *,
        eval_template_ids: Optional[Sequence[str]] = None,
        evaluation_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return self._resource.run_evaluations(
            self.experiment_id,
            eval_template_ids=eval_template_ids,
            evaluation_ids=evaluation_ids,
            options=options,
        )

    def rescore(
        self,
        *,
        eval_template_ids: Optional[Sequence[str]] = None,
        evaluation_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Alias for `run_evaluations()`."""
        return self.run_evaluations(
            eval_template_ids=eval_template_ids,
            evaluation_ids=evaluation_ids,
            options=options,
        )


class AsyncExperimentRun:
    """Async handle for a dataset experiment run (wait, rows, stats, download, cancel)."""

    def __init__(self, resource: "AsyncExperiments", fields: Dict[str, Any]) -> None:
        self._resource = resource
        self._apply(fields)

    def _apply(self, fields: Dict[str, Any]) -> None:
        prev_run_id = getattr(self, "run_id", "")
        self.id: str = str(fields.get("id") or fields.get("experiment_id") or "")
        self.experiment_id: str = self.id
        self.run_id: str = str(fields.get("run_id") or prev_run_id or "")
        self.name: str = str(fields.get("name") or "")
        self.status: str = str(fields.get("status") or "")
        self.dataset_id: str = str(fields.get("dataset_id") or "")
        self.snapshot_dataset_id: Optional[str] = fields.get("snapshot_dataset_id")
        self.experiment_type: str = str(fields.get("experiment_type") or "llm")
        # The detail that refresh() reads does not name the workflow.
        self.workflow_id: Optional[str] = fields.get("workflow_id") or getattr(self, "workflow_id", None)
        self.message: str = str(fields.get("message") or "")
        self.raw: Dict[str, Any] = dict(fields.get("raw") or {})

    @property
    def is_terminal(self) -> bool:
        return _is_terminal_status(self.status)

    async def refresh(self, *, options: Optional[RequestOptions] = None) -> "AsyncExperimentRun":
        detail = await self._resource._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(self.experiment_id, safe='')}/",
            unwrap=None,
            options=options,
        )
        parsed = _parse_experiment_fields(
            detail, fallback_name=self.name, fallback_dataset_id=self.dataset_id
        )
        if not parsed["id"]:
            parsed["id"] = self.id
            parsed["experiment_id"] = self.experiment_id
        if not parsed["run_id"]:
            parsed["run_id"] = self.run_id
        self._apply(parsed)
        return self

    async def wait(
        self,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        on_poll: Optional[Callable[["AsyncExperimentRun"], None]] = None,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> "AsyncExperimentRun":
        """Poll asynchronously until the experiment reaches a terminal status."""
        _validate_wait_args(timeout, poll_interval)
        deadline = time.monotonic() + timeout
        while True:
            await self.refresh(options=options)
            if on_poll is not None:
                on_poll(self)
            if self.is_terminal:
                return self
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"experiment {self.experiment_id} did not finish within {timeout:g}s (last status: {self.status or 'unknown'})"
                )
            await sleep_fn(min(poll_interval, remaining))

    async def rows(
        self,
        *,
        page: int = 1,
        page_size: int = 50,
        row_id: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return await self._resource.rows(
            self.experiment_id,
            page=page,
            page_size=page_size,
            row_id=row_id,
            options=options,
        )

    async def stats(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        return await self._resource.stats(self.experiment_id, options=options)

    async def eval_stats(
        self, evaluation_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        return await self._resource.eval_stats(
            self.experiment_id, evaluation_id, options=options
        )

    async def traces(
        self,
        *,
        run_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        options: RequestOptions | None = None,
    ) -> dict[str, Any]:
        """Fetch traces joined to this experiment run.

        An experiment with several sources has one run per source; name one with ``run_id``.
        """
        target_id = (
            run_id or _known_run_id(self.run_id, self.workflow_id, self.raw) or self.run_id or self.experiment_id
        )
        if not target_id:
            raise ValueError("AsyncExperimentRun has no run_id or experiment_id.")

        async def fetch(target: str) -> Any:
            return await self._resource._t.raw(
                "GET",
                f"/model-hub/experiment-runs/{quote(target, safe='')}/traces/",
                query={"limit": limit, "offset": offset},
                unwrap=None,
                options=options,
            )

        try:
            res = await fetch(target_id)
        except NotFoundError as exc:
            if run_id or not self.experiment_id:
                raise
            recorded = _only_recorded_run_id((await self.refresh(options=options)).raw, exc)
            if recorded == target_id:
                raise
            res = await fetch(recorded)
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def trace_url(
        self,
        trace_id: str | None = None,
        *,
        project_id: str | None = None,
        base_url: str | None = None,
    ) -> str | None:
        """Return the UI traces URL for this experiment run or a specific trace ID."""
        resolved_base = _resolve_experiment_ui_base_url(self._resource, base_url=base_url)
        return _build_experiment_trace_url(
            experiment_id=self.experiment_id,
            run_id=self.run_id,
            dataset_id=self.dataset_id,
            raw=self.raw,
            base_url=resolved_base,
            trace_id=trace_id,
            project_id=project_id,
            explicit_base_url=base_url is not None,
            workflow_id=self.workflow_id,
        )

    async def open_trace(
        self,
        trace_id: str | None = None,
        *,
        project_id: str | None = None,
        base_url: str | None = None,
        opener: Callable[[str], Any] | None = None,
    ) -> str:
        """Open this run's traces page (or a specific trace) in the browser and return the URL."""
        url = self.trace_url(trace_id, project_id=project_id, base_url=base_url)
        if not url:
            raise ValueError(
                "Cannot build trace URL: AsyncExperimentRun has no experiment_id, run_id, or trace_id."
            )
        _validate_http_url(url)
        if opener is not None:
            res = opener(url)
            if asyncio.iscoroutine(res):
                await res
        else:
            webbrowser.open(url)
        return url

    async def open(
        self,
        *,
        trace_id: str | None = None,
        project_id: str | None = None,
        base_url: str | None = None,
        opener: Callable[[str], Any] | None = None,
    ) -> str:
        """Open this experiment run's traces view in the browser and return the URL."""
        return await self.open_trace(
            trace_id, project_id=project_id, base_url=base_url, opener=opener
        )

    async def download(
        self,
        path: Optional[Union[str, Path]] = None,
        *,
        format: Optional[str] = None,
        file_path: Optional[Union[str, Path]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Union[bytes, Path]:
        """Download experiment results (the platform endpoint currently returns CSV only)."""
        return await self._resource.download(
            self.experiment_id,
            file_path=file_path if file_path is not None else path,
            format=format,
            options=options,
        )

    async def stop(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = await self._resource.stop(self.experiment_id, options=options)
        self.status = "stopped"
        return res

    async def cancel(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        """Alias for `stop()`."""
        return await self.stop(options=options)

    async def rerun(
        self,
        *,
        name: Optional[str] = None,
        use_temporal: Optional[bool] = None,
        max_concurrent_rows: Optional[int] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Any:
        return await self._resource.rerun(
            self.experiment_id,
            name=name,
            use_temporal=use_temporal,
            max_concurrent_rows=max_concurrent_rows,
            options=options,
            **extra,
        )

    async def rerun_cells(
        self,
        *,
        source_ids: Optional[Sequence[str]] = None,
        cells: Optional[Union[Sequence[Mapping[str, Any]], Mapping[str, Sequence[str]]]] = None,
        user_eval_metric_ids: Optional[Sequence[str]] = None,
        evaluator_version_ids: Optional[Mapping[str, str]] = None,
        acknowledge_http_side_effects: Optional[bool] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return await self._resource.rerun_cells(
            self.experiment_id,
            source_ids=source_ids,
            cells=cells,
            user_eval_metric_ids=user_eval_metric_ids,
            evaluator_version_ids=evaluator_version_ids,
            acknowledge_http_side_effects=acknowledge_http_side_effects,
            options=options,
        )

    async def compare(
        self,
        *,
        eval_template_ids: Optional[Sequence[str]] = None,
        weights: Optional[Mapping[str, Any]] = None,
        compare_experiment_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        return await self._resource.compare(
            self.experiment_id,
            eval_template_ids=eval_template_ids,
            weights=weights,
            compare_experiment_ids=compare_experiment_ids,
            options=options,
            **extra,
        )

    async def add_eval(
        self, metric: ExperimentEvalInput, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        return await self._resource.add_eval(self.experiment_id, metric, options=options)

    async def run_evaluations(
        self,
        *,
        eval_template_ids: Optional[Sequence[str]] = None,
        evaluation_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return await self._resource.run_evaluations(
            self.experiment_id,
            eval_template_ids=eval_template_ids,
            evaluation_ids=evaluation_ids,
            options=options,
        )

    async def rescore(
        self,
        *,
        eval_template_ids: Optional[Sequence[str]] = None,
        evaluation_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Alias for `run_evaluations()`."""
        return await self.run_evaluations(
            eval_template_ids=eval_template_ids,
            evaluation_ids=evaluation_ids,
            options=options,
        )


def _build_create_body(
    *,
    name: str,
    dataset_id: str,
    sources: Sequence[ExperimentSource],
    evaluations: Sequence[ExperimentEvalInput],
    experiment_type: ExperimentType = "llm",
    description: Optional[str] = None,
    column_id: Optional[str] = None,
    row_ids: Optional[Sequence[str]] = None,
    split_ids: Optional[Sequence[str]] = None,
    sample: Optional[Union[int, Dict[str, Any]]] = None,
    trials: Optional[int] = None,
    max_concurrency: Optional[int] = None,
    limits: Optional[Dict[str, Any]] = None,
    error_policy: Optional[Union[str, Dict[str, Any]]] = None,
    metadata: Optional[Mapping[str, Any]] = None,
    record: Optional[bool] = None,
    start_from_experiment_id: Optional[str] = None,
    carry_over_from_experiment_id: Optional[str] = None,
    dataset_version_id: Optional[str] = None,
) -> Dict[str, Any]:
    if not sources:
        raise ValueError("At least one experiment source is required.")
    if not evaluations:
        raise ValueError("At least one evaluation metric is required.")
    serialized_sources = [_serialize_source(s) for s in as_list(sources)]
    if experiment_type == "llm" and any(
        source.get("messages")
        and not source.get("prompt_id")
        and not source.get("copy_of")
        for source in serialized_sources
    ):
        raise ValueError(
            "InlineMessagesSource is not supported for llm experiments; use PromptSource "
            "with prompt_id and prompt_version instead."
        )
    body: Dict[str, Any] = {
        "name": name,
        "dataset_id": dataset_id,
        "experiment_type": experiment_type,
        "prompt_config": serialized_sources,
        "user_eval_metrics": [_serialize_eval(e) for e in as_list(evaluations)],
    }
    if description is not None:
        body["description"] = description
    if column_id is not None:
        body["column_id"] = column_id
    if row_ids is not None:
        body["row_ids"] = as_list(row_ids)
    if split_ids is not None:
        body["split_ids"] = as_list(split_ids)
    if sample is not None:
        body["sample"] = dict(sample) if isinstance(sample, Mapping) else sample
    if trials is not None:
        body["trials"] = trials
    if max_concurrency is not None:
        body["max_concurrency"] = int(max_concurrency)
    if limits is not None:
        body["limits"] = dict(limits)
    if error_policy is not None:
        body["error_policy"] = (
            dict(error_policy) if isinstance(error_policy, Mapping) else error_policy
        )
    if metadata is not None:
        body["metadata"] = dict(metadata)
    if record is not None:
        body["record"] = bool(record)
    if start_from_experiment_id is not None:
        body["start_from_experiment_id"] = start_from_experiment_id
    if carry_over_from_experiment_id is not None:
        body["carry_over_from_experiment_id"] = carry_over_from_experiment_id
    if dataset_version_id is not None:
        body["dataset_version_id"] = dataset_version_id
    return body


def _extract_latest_dataset_version_id(payload: Any) -> Optional[str]:
    result = _extract_result(payload)
    if isinstance(result, Mapping):
        versions = result.get("versions")
        if isinstance(versions, list) and versions:
            first = versions[0]
            if isinstance(first, Mapping) and first.get("id"):
                return str(first["id"]).strip() or None
        if result.get("id") and result.get("version_number") is not None:
            return str(result["id"]).strip() or None
    return None


def _is_uuid_str(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _error_status_and_text(exc: BaseException) -> tuple[Optional[int], str]:
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(exc, "status", None)
    if status_code is None:
        resp = getattr(exc, "response", None)
        status_code = getattr(resp, "status_code", None)
    parts: List[str] = [str(exc)]
    body = getattr(exc, "body", None)
    if body is not None:
        try:
            parts.append(body if isinstance(body, str) else json.dumps(body, default=str))
        except Exception:
            parts.append(str(body))
    detail = getattr(exc, "detail", None)
    if detail is not None:
        parts.append(str(detail))
    return (int(status_code) if isinstance(status_code, int) else None), " ".join(parts).lower()


def _should_retry_with_live_snapshot(exc: BaseException) -> bool:
    status_code, text = _error_status_and_text(exc)
    if status_code == 400 and ("dataset_version_id" in text or "dataset_id" in text):
        return True
    if status_code == 409 and "outside the dataset version" in text:
        return True
    return False


def _extract_created_version_id(payload: Any) -> Optional[str]:
    result = _extract_result(payload)
    if isinstance(result, Mapping):
        for key in ("id", "version_id"):
            raw = result.get(key)
            if raw not in (None, ""):
                val = str(raw).strip()
                if val:
                    return val
        nested = result.get("version")
        if isinstance(nested, Mapping) and nested.get("id") not in (None, ""):
            val = str(nested["id"]).strip()
            if val:
                return val
    return None


def _extract_live_rows_from_table_page(
    payload: Any,
    page_index: int,
    page_size: int,
) -> tuple[List[tuple[str, Dict[str, Any]]], Optional[int]]:
    data = _extract_result(payload)
    if not isinstance(data, Mapping):
        return [], None
    col_entries = data.get("column_config") or data.get("columns") or []
    id_to_name: Dict[str, str] = {}
    if isinstance(col_entries, list):
        for col in col_entries:
            if not isinstance(col, Mapping):
                continue
            cid = str(col.get("id") or "").strip()
            cname = str(col.get("name") or cid).strip()
            if cid and cname:
                id_to_name[cid] = cname
    raw_rows: List[Any] = []
    for key in ("table", "rows", "data", "items"):
        val = data.get(key)
        if isinstance(val, list):
            raw_rows = val
            break
    extracted: List[tuple[str, Dict[str, Any]]] = []
    for row in raw_rows:
        if not isinstance(row, Mapping):
            continue
        rid = str(row.get("row_id") or row.get("rowId") or row.get("example_id") or row.get("id") or "").strip()
        if not rid:
            continue
        values: Dict[str, Any] = {}
        cells = row.get("cells")
        if isinstance(cells, list):
            for cell in cells:
                if not isinstance(cell, Mapping):
                    continue
                cid = str(cell.get("column_id") or cell.get("columnId") or "").strip()
                cname = str(
                    cell.get("column_name") or cell.get("columnName") or id_to_name.get(cid) or cid
                ).strip()
                if not cname:
                    continue
                val = cell.get("value")
                if val is None and "cell_value" in cell:
                    val = cell.get("cell_value")
                if val is None and "cellValue" in cell:
                    val = cell.get("cellValue")
                values[cname] = val
        elif isinstance(cells, Mapping):
            for key, cell in cells.items():
                cname = id_to_name.get(str(key), str(key))
                if isinstance(cell, Mapping):
                    val = cell.get("value")
                    if val is None and "cell_value" in cell:
                        val = cell.get("cell_value")
                    if val is None and "cellValue" in cell:
                        val = cell.get("cellValue")
                    values[cname] = val
                else:
                    values[cname] = cell
        elif isinstance(row.get("values"), Mapping):
            for key, val in row["values"].items():
                values[id_to_name.get(str(key), str(key))] = val
        else:
            for key, raw_cell in row.items():
                if key in ("row_id", "rowId", "id", "order", "dataset_id", "workspace_id", "row_meta", "rowMeta"):
                    continue
                cname = id_to_name.get(str(key), str(key))
                if isinstance(raw_cell, Mapping):
                    if "cell_value" in raw_cell:
                        val = raw_cell.get("cell_value")
                    elif "cellValue" in raw_cell:
                        val = raw_cell.get("cellValue")
                    elif "value" in raw_cell:
                        val = raw_cell.get("value")
                    else:
                        val = dict(raw_cell)
                else:
                    val = raw_cell
                values[cname] = val
        extracted.append((rid, values))

    if not raw_rows:
        return extracted, None
    raw_meta = data.get("metadata")
    meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
    has_more = meta.get("has_more", data.get("has_more"))
    if isinstance(has_more, bool):
        if not has_more:
            return extracted, None
        nxt = meta.get("next_page_index")
        if isinstance(nxt, int) and nxt > page_index:
            return extracted, nxt
        return extracted, page_index + 1
    total_pages = meta.get("total_pages", data.get("total_pages"))
    if isinstance(total_pages, int):
        return extracted, (page_index + 1 if page_index + 1 < total_pages else None)
    if len(raw_rows) >= page_size:
        return extracted, page_index + 1
    return extracted, None


def _build_live_snapshot_items(
    live_rows: Sequence[tuple[str, Dict[str, Any]]],
    expected_items: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for row_id, values in live_rows:
        rid = str(row_id).strip()
        if not rid or rid in seen:
            continue
        seen.add(rid)
        entry: Dict[str, Any] = {"input": {"values": dict(values)}}
        if _is_uuid_str(rid):
            entry["legacy_row_id"] = rid
        else:
            entry["external_id"] = rid
        items.append(entry)
        if len(items) >= 10_000:
            break
    if not items:
        for planned in expected_items:
            ex_id = str(planned.get("example_id") or planned.get("row_id") or "").strip()
            if not ex_id or ex_id in seen:
                continue
            seen.add(ex_id)
            entry = {"input": {}}
            if _is_uuid_str(ex_id):
                entry["legacy_row_id"] = ex_id
            else:
                entry["external_id"] = ex_id
            items.append(entry)
            if len(items) >= 10_000:
                break
    return items


def _normalize_rerun_cells_list(
    cells: Optional[Union[Sequence[Mapping[str, Any]], Mapping[str, Sequence[str]]]],
) -> Optional[List[Dict[str, Any]]]:
    if cells is None:
        return None
    # A mapping is row ids by column id, unless it is one cell on its own.
    if isinstance(cells, Mapping) and "column_id" not in cells:
        out: List[Dict[str, Any]] = []
        for col_id, rids in cells.items():
            for rid in as_list(rids):
                out.append({"column_id": str(col_id), "row_id": str(rid)})
        return out
    return [dict(item) for item in as_list(cells)]


def _refuse_compare_experiment_ids(value: Any) -> None:
    if value is not None:
        raise ValueError("compare() cannot send 'compare_experiment_ids': the server does not take it.")


def _only_source(method: str, sources: Optional[Sequence[ExperimentSource]]) -> Optional[Dict[str, Any]]:
    """The one source that a call can use. More raise, because only the first would be sent."""
    given = [] if sources is None else as_list(sources)
    if len(given) > 1:
        raise ValueError(f"{method}() takes one source, not {len(given)}.")
    return _serialize_source(given[0]) if given else None


def _normalize_quick_test_config(
    config: Optional[Mapping[str, Any]],
    sources: Sequence[ExperimentSource],
) -> Dict[str, Any]:
    first = _only_source("quick_test", sources)
    if config is not None:
        if first is not None:
            raise ValueError("Give quick_test() either config or sources, not both.")
        return dict(config)
    if first is None:
        raise ValueError("Provide config or at least one source for quick_test.")
    target_type = first.get("target_type")
    if target_type == "http":
        return {
            "kind": "http",
            "http": dict(first.get("http") or {}),
            "variable_mapping": dict(first.get("variable_mapping") or {}),
        }
    if target_type == "a2a":
        return {
            "kind": "a2a",
            "a2a": dict(first.get("a2a") or {}),
        }
    if first.get("agent_id") and first.get("agent_version"):
        return {
            "kind": "agent",
            "agent_id": first["agent_id"],
            "agent_version": first["agent_version"],
        }
    prompt_version_id = first.get("prompt_version") or first.get("prompt_version_id")
    if prompt_version_id:
        raw_model = first.get("model")
        if isinstance(raw_model, Mapping):
            model_spec = dict(raw_model)
        else:
            model_spec = {"id": str(raw_model or "")}
            if first.get("model_params"):
                model_spec["params"] = dict(first["model_params"])
        return {
            "kind": "prompt",
            "prompt_version_id": prompt_version_id,
            "model": model_spec,
        }
    raise ValueError("Cannot derive QuickTestConfig from the supplied source; pass config explicitly.")


def _normalize_external_run_result_item(run_id: str, item: Mapping[str, Any]) -> Dict[str, Any]:
    # ``row_id`` is the source dataset identity used by ``get_examples`` and
    # must win when callers include both aliases; the backend resolves it to
    # the corresponding example id.
    example_id = str(item.get("row_id") or item.get("example_id") or "").strip()
    if not example_id:
        raise ValueError("Each uploaded result item requires example_id (or row_id).")
    trial_number = int(item.get("trial_number") or 1)
    receipt_key = str(
        item.get("receipt_key") or f"{run_id}:{example_id}:{trial_number}"
    )[:255]
    raw_error = item.get("error")
    status = str(
        item.get("status") or ("failed" if raw_error is not None else "completed")
    )
    out: Dict[str, Any] = {
        "example_id": example_id,
        "trial_number": trial_number,
        "receipt_key": receipt_key,
        "status": status,
    }
    if "output" in item:
        # A stored result cannot be changed: what has no form in JSON is refused and not stored as its text.
        out["output"] = to_json_value(item["output"], refuse)
    if status != "completed" and raw_error is not None:
        out["error"] = raw_error
    for optional_key in (
        "trace_id",
        "root_span_id",
        "latency_ms",
        "token_usage",
        "cost",
        "score_refs",
    ):
        if item.get(optional_key) is not None:
            other = _uuid_text_or_refuse if optional_key == "score_refs" else refuse
            out[optional_key] = to_json_value(item[optional_key], other)
    return out


def _build_external_expected_items(
    rows: Sequence[Mapping[str, Any]],
    expected_items: Optional[Union[int, Sequence[Mapping[str, Any]]]],
) -> List[Dict[str, Any]]:
    if expected_items is not None and not isinstance(expected_items, (int, float)):
        identities: List[Dict[str, Any]] = []
        seen = set()
        for entry in as_list(expected_items):
            ex_id = str(entry.get("row_id") or entry.get("example_id") or "").strip()
            trial = int(entry.get("trial_number") or 1)
            if not ex_id:
                raise ValueError("Each expected_items entry requires example_id.")
            key = (ex_id, trial)
            if key not in seen:
                seen.add(key)
                identities.append({"example_id": ex_id, "trial_number": trial})
        if identities:
            return identities
    identities = []
    seen = set()
    for row in rows:
        ex_id = str(row.get("example_id") or row.get("row_id") or "").strip()
        trial = int(row.get("trial_number") or 1)
        if not ex_id:
            raise ValueError("Each uploaded result item requires example_id (or row_id).")
        key = (ex_id, trial)
        if key not in seen:
            seen.add(key)
            identities.append({"example_id": ex_id, "trial_number": trial})
    if not identities:
        raise ValueError("At least one item or expected_items entry is required to create an experiment run.")
    return identities


def _trace_run_metric_ids(
    evaluator_metric_ids: Optional[Sequence[str]],
    evaluations: Optional[Sequence[Union[ExperimentEvalInput, str]]],
) -> List[str]:
    """The evaluator ids of a trace run. ``evaluations`` is another way to give them."""
    metric_ids = as_list(evaluator_metric_ids or [])
    given = as_list(evaluations or [])
    if metric_ids and given:
        raise ValueError("Give only one of evaluator_metric_ids and evaluations.")
    for e in given:
        metric = {"id": e} if isinstance(e, str) else _serialize_eval(e)
        metric_id = metric.get("evaluator_metric_id") or metric.get("id") or metric.get("template_id")
        if not metric_id:
            raise ValueError("Each evaluation of a trace run needs the id of a saved evaluator.")
        metric_ids.append(str(metric_id))
    return metric_ids


def _build_iterate_body(
    *,
    parent_run_id: Optional[str],
    kind: str,
    scope: Optional[Mapping[str, Any]],
    trials: int,
    carry_over: bool,
    changes: Optional[Sequence[Mapping[str, Any]]],
    sources: Optional[Sequence[ExperimentSource]],
    extra: Mapping[str, Any],
) -> Dict[str, Any]:
    body: Dict[str, Any] = dict(extra)
    body.pop("prompt_config", None)
    if parent_run_id is not None:
        body["parent_run_id"] = parent_run_id
    body.setdefault("kind", kind)
    if scope is not None:
        body["scope"] = dict(scope)
    else:
        body.setdefault("scope", {"type": "all"})
    body.setdefault("trials", int(trials))
    if "carry_over" not in body:
        body["carry_over"] = bool(carry_over)
    first = _only_source("create_run", sources)
    if first is not None and (changes is not None or "changes" in body):
        raise ValueError("Give create_run() either changes or sources, not both.")
    if changes is not None:
        body["changes"] = [dict(c) for c in as_list(changes)]
    elif "changes" not in body:
        derived: List[Dict[str, Any]] = []
        if first is not None:
            model = first.get("model")
            if isinstance(model, str) and model.strip():
                derived.append({"axis": "model", "field": "id", "value": model})
            elif isinstance(model, Mapping) and isinstance(model.get("id"), str):
                derived.append({"axis": "model", "field": "id", "value": model["id"]})
            messages = first.get("messages")
            if isinstance(messages, list):
                for idx, msg in enumerate(messages):
                    if isinstance(msg, Mapping) and isinstance(msg.get("content"), str):
                        derived.append({"axis": "prompt", "field": f"messages.{idx}", "value": msg["content"]})
        body["changes"] = derived
    return body


def _validate_schedule_threshold(threshold: int) -> int:
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 0:
        raise ValueError("threshold must be a non-negative integer.")
    return threshold


def _build_pairwise_judge_body(
    *,
    run_a: Optional[str],
    run_b: Optional[str],
    judge_version: Optional[str],
    candidate_a: Optional[str],
    candidate_b: Optional[str],
    judge_template_id: Optional[str],
    extra: Mapping[str, Any],
) -> Dict[str, Any]:
    body: Dict[str, Any] = {}
    resolved_a = run_a or candidate_a or extra.get("run_a")
    resolved_b = run_b or candidate_b or extra.get("run_b")
    resolved_judge = judge_version or judge_template_id or extra.get("judge_version")
    if resolved_a is not None:
        body["run_a"] = resolved_a
    if resolved_b is not None:
        body["run_b"] = resolved_b
    if resolved_judge is not None:
        body["judge_version"] = resolved_judge
    return body


def _build_review_body(
    *,
    name: str,
    mode: str,
    run_id: Optional[str],
    example_ids: Optional[Sequence[str]],
    row_ids: Optional[Sequence[str]],
    label_ids: Optional[Sequence[str]],
    instructions: Optional[str],
    run_b_id: Optional[str],
    blind: Optional[bool],
    queue_id: Optional[str],
    extra: Mapping[str, Any],
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        k: v
        for k, v in extra.items()
        if k not in ("experiment_id", "row_ids", "reviewer_ids")
    }
    if extra.get("reviewer_ids") is not None:
        raise ValueError("start_review() cannot send 'reviewer_ids': the server does not take it.")
    body["name"] = name
    body.setdefault("mode", mode)
    if run_id is not None:
        body["run_id"] = run_id
    resolved_examples = one_list(example_ids=example_ids, row_ids=row_ids)
    if resolved_examples is not None:
        body["example_ids"] = resolved_examples
    if label_ids is not None:
        body["label_ids"] = as_list(label_ids)
    if instructions is not None:
        body["instructions"] = instructions
    if run_b_id is not None:
        body["run_b_id"] = run_b_id
    if blind is not None:
        body["blind"] = bool(blind)
    if queue_id is not None:
        body["queue_id"] = queue_id
    return body


def _extract_reviews_result(payload: Any) -> List[Dict[str, Any]]:
    data = _extract_result(payload)
    items = _extract_list_items(data)
    if items:
        return items
    if isinstance(data, Mapping) and data:
        return [dict(data)]
    return []


def _encode_download_bytes(payload: Any) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode("utf-8")
    import json

    return json.dumps(payload, sort_keys=True).encode("utf-8")


class Experiments(ExperimentsResource):
    """`client.experiments`: generated `experiments.*` methods plus `ExperimentRun` workflows."""

    def _resolve_latest_dataset_version_id(
        self,
        dataset_id: str,
        *,
        options: Optional[RequestOptions] = None,
        allow_missing: bool = False,
    ) -> Optional[str]:
        res = self._t.raw(
            "GET",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/versions/",
            query={"limit": 1, "offset": 0},
            unwrap=None,
            options=options,
        )
        ver_id = _extract_latest_dataset_version_id(res)
        if not ver_id and not allow_missing:
            raise ValueError(
                f"No saved dataset version found for dataset {dataset_id}; pass dataset_version_id explicitly."
            )
        return ver_id or None

    def run(
        self,
        *,
        name: str,
        dataset_id: str,
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput],
        experiment_type: ExperimentType = "llm",
        description: Optional[str] = None,
        column_id: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        split_ids: Optional[Sequence[str]] = None,
        sample: Optional[Union[int, Dict[str, Any]]] = None,
        trials: Optional[int] = None,
        max_concurrency: Optional[int] = None,
        limits: Optional[Dict[str, Any]] = None,
        error_policy: Optional[Union[str, Dict[str, Any]]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        record: Optional[bool] = None,
        start_from_experiment_id: Optional[str] = None,
        carry_over_from_experiment_id: Optional[str] = None,
        dataset_version_id: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        on_poll: Optional[Callable[[ExperimentRun], None]] = None,
        options: Optional[RequestOptions] = None,
    ) -> ExperimentRun:
        """Start a V2 dataset experiment with typed sources and return an `ExperimentRun` handle."""
        dataset_id = _normalize_uuid_identifier(dataset_id)
        column_id = _normalize_uuid_identifier(column_id)
        row_ids = _normalize_uuid_identifiers(row_ids)
        split_ids = _normalize_uuid_identifiers(split_ids)
        start_from_experiment_id = _normalize_uuid_identifier(start_from_experiment_id)
        carry_over_from_experiment_id = _normalize_uuid_identifier(carry_over_from_experiment_id)
        dataset_version_id = _normalize_uuid_identifier(dataset_version_id)
        body = _build_create_body(
            name=name,
            dataset_id=dataset_id,
            sources=sources,
            evaluations=evaluations,
            experiment_type=experiment_type,
            description=description,
            column_id=column_id,
            row_ids=row_ids,
            split_ids=split_ids,
            sample=sample,
            trials=trials,
            max_concurrency=max_concurrency,
            limits=limits,
            error_policy=error_policy,
            metadata=metadata,
            record=record,
            start_from_experiment_id=start_from_experiment_id,
            carry_over_from_experiment_id=carry_over_from_experiment_id,
            dataset_version_id=dataset_version_id,
        )
        raw = self._t.raw(
            "POST",
            "/model-hub/experiments/v2/",
            body=body,
            unwrap=None,
            options=options,
        )
        fields = _parse_experiment_fields(
            raw, fallback_name=name, fallback_dataset_id=dataset_id
        )
        if not fields["id"]:
            listing = self._t.raw(
                "GET",
                "/model-hub/experiments/v2/list/",
                query={"dataset_id": dataset_id, "search": name},
                unwrap=None,
                options=options,
            )
            for item in _extract_list_items(listing):
                if item.get("name") == name and (item.get("id") or item.get("experiment_id")):
                    exp_id = str(item.get("id") or item.get("experiment_id"))
                    fields["id"] = exp_id
                    fields["experiment_id"] = exp_id
                    fields["run_id"] = str(item.get("run_id") or exp_id)
                    if item.get("status"):
                        fields["status"] = str(item["status"])
                    break

        handle = ExperimentRun(self, fields)
        if wait:
            if not handle.experiment_id:
                raise RuntimeError(
                    f"Experiment '{name}' started without an experiment_id; cannot wait."
                )
            handle.wait(
                timeout=timeout,
                poll_interval=poll_interval,
                on_poll=on_poll,
                options=options,
            )
        return handle

    def run_local(
        self,
        dataset_id: str,
        task: Callable[[Mapping[str, Any]], Any],
        *,
        experiment_id: Optional[str] = None,
        name: Optional[str] = None,
        run_id: Optional[str] = None,
        limit: Optional[int] = None,
        evaluators: Optional[Sequence[str]] = None,
        wait: bool = True,
        max_workers: int = 1,
        dataset_version_id: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        options: Optional[RequestOptions] = None,
        **upload_options: Any,
    ) -> Dict[str, Any]:
        """Run a Python callable against platform dataset rows and upload results.

        ``task`` receives each row's ``values`` mapping.  A result may be a scalar
        (stored as ``output``) or a mapping containing ``output``, ``status`` and
        related result fields.  Rows are fetched in bounded pages and retain their
        source ``row_id`` when uploaded.

        A row is ``failed`` when ``task`` raises or returns an exception, and also when it
        returns a dict with an ``error`` that is not empty, or with a ``status`` such as
        ``failed``, ``timeout`` or ``in_progress`` beside its ``output`` (also ``result`` or
        ``response``).  The error text is uploaded with the row.  With the status ``skipped``
        the row is skipped, and with ``completed`` it is completed, also with an ``error``.
        A ``status`` without an output or an error is a part of the answer:
        ``{"status": "pending", "order_id": 5}`` is a completed row.  A dataclass or a model is
        an answer as it is.  Do not return the ``error`` or ``status`` of the input row beside
        the output: it would be read as the one of the result.

        ``score``, ``scores`` and ``passed`` of a result are not uploaded.  To score the
        rows on the platform, pass ``evaluators=[metric_id]`` and call
        `evaluate_external_run` with the ``run_id`` of the result, the same
        ``evaluator_metric_id``, the ``evaluator_version_id`` that `get_external_run` gives in
        ``evaluator_bindings``, and a ``mapping`` such as ``{"output": "output"}``.
        """
        dataset_id = _normalize_uuid_identifier(dataset_id)
        experiment_id = _normalize_uuid_identifier(experiment_id)
        run_id = _normalize_uuid_identifier(run_id)
        dataset_version_id = _normalize_uuid_identifier(dataset_version_id)
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 1
        ):
            raise ValueError("limit must be a positive integer or None")
        if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        from .datasets import Datasets

        datasets = Datasets(self._t)
        rows: List[Dict[str, Any]] = []
        offset = 0
        page_size = min(200, limit) if limit else 200
        while limit is None or len(rows) < limit:
            requested = page_size if limit is None else min(page_size, limit - len(rows))
            if requested <= 0:
                break
            page = datasets.get_examples(
                dataset_id,
                limit=requested,
                offset=offset,
                options=options,
            )
            page_rows = page.get("examples") if isinstance(page, Mapping) else []
            if not isinstance(page_rows, Sequence) or isinstance(page_rows, (str, bytes)):
                page_rows = []
            normalized = [dict(row) for row in page_rows if isinstance(row, Mapping)]
            rows.extend(normalized)
            offset += len(normalized)
            if not normalized or not bool(page.get("has_more")):
                break
        if limit is not None:
            rows = rows[:limit]

        def execute(row: Mapping[str, Any]) -> Dict[str, Any]:
            row_id = str(row.get("row_id") or row.get("example_id") or "").strip()
            values = row.get("values")
            if not isinstance(values, Mapping):
                values = dict(row)
            try:
                result = task(values)
                status, error, is_state = returned_status(result)
                if isinstance(result, Mapping):
                    item = dict(result)
                    if isinstance(item.get("error"), BaseException):
                        item["error"] = error
                    if "output" not in item:
                        # A status that is not the one of the row stays in its answer.
                        left_out = {"row_id", "example_id"} | ({"status"} if is_state else set())
                        item["output"] = item.get(
                            "result", {key: value for key, value in item.items() if key not in left_out}
                        )
                else:
                    item = {} if isinstance(result, BaseException) else {"output": result}
                item.update(status=status, error=error)
            except Exception as exc:
                item = {"status": "failed", "error": exception_text(exc)}
            if row_id:
                item["row_id"] = row_id
            return item

        if max_workers == 1:
            result_items = [execute(row) for row in rows]
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                result_items = list(pool.map(execute, rows))
        upload_kwargs = dict(upload_options)
        if dataset_version_id is not None:
            upload_kwargs["dataset_version_id"] = dataset_version_id
        if evaluators is not None:
            upload_kwargs["evaluator_metric_ids"] = as_list(evaluators)
        return self.upload_results(
            [
                {
                    key: value
                    for key, value in item.items()
                    if key not in {"score", "scores", "passed"}
                }
                for item in result_items
            ],
            dataset_id=dataset_id,
            experiment_id=experiment_id,
            run_id=run_id,
            name=name,
            metadata=metadata,
            wait=wait,
            options=options,
            **upload_kwargs,
        )

    def open(
        self, experiment_id: str, *, options: Optional[RequestOptions] = None
    ) -> ExperimentRun:
        """Open an `ExperimentRun` handle for an existing experiment ID."""
        handle = ExperimentRun(
            self,
            {
                "id": experiment_id,
                "experiment_id": experiment_id,
            },
        )
        return handle.refresh(options=options)

    def rows(
        self,
        experiment_id: str,
        *,
        page: int = 1,
        page_size: int = 50,
        row_id: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        if row_id is not None:
            path = f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/rows/{quote(row_id, safe='')}/"
            query = None
        else:
            path = f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/rows/"
            # The experiment table endpoint uses the dataset-table contract:
            # ``current_page_index`` is zero based, while this hand-written
            # SDK method has historically exposed a one-based ``page`` option.
            query = {
                "current_page_index": max(0, int(page) - 1),
                "page_size": page_size,
            }
        res = self._t.raw("GET", path, query=query, unwrap=None, options=options)
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def stats(
        self, experiment_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        res = self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/stats/",
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def eval_stats(
        self,
        experiment_id: str,
        evaluation_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/evaluations/{quote(evaluation_id, safe='')}/stats/",
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def download(
        self,
        experiment_id: str,
        *,
        file_path: Optional[Union[str, Path]] = None,
        format: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> Union[bytes, Path]:
        """Download experiment results (the platform endpoint currently returns CSV only)."""
        query = {"format": format} if format else None
        res = self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/download/",
            query=query,
            decode="bytes",
            unwrap=None,
            options=options,
        )
        content = _encode_download_bytes(res)
        if file_path is not None:
            target = Path(file_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            return target
        return content

    def stop(
        self, experiment_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        res = self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/stop/",
            body={},
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def cancel(
        self, experiment_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        """Alias for `stop()`."""
        return self.stop(experiment_id, options=options)

    def delete(
        self,
        experiment_ids: Sequence[str],
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = self._t.raw(
            "DELETE",
            "/model-hub/experiments/v2/delete/",
            body={"experiment_ids": as_list(experiment_ids)},
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def rerun(
        self,
        experiment_id: str,
        *,
        name: Optional[str] = None,
        experiment_ids: Optional[Sequence[str]] = None,
        use_temporal: Optional[bool] = None,
        max_concurrent_rows: Optional[int] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        return_handle: bool = False,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Any:
        del name  # Rerun endpoint rejects unknown fields (400).
        body: Dict[str, Any] = {
            "experiment_ids": as_list(experiment_ids if experiment_ids is not None else experiment_id),
            **{k: v for k, v in extra.items() if k not in ("experiment_id", "name")},
        }
        if use_temporal is not None:
            body["use_temporal"] = bool(use_temporal)
        if max_concurrent_rows is not None:
            body["max_concurrent_rows"] = int(max_concurrent_rows)
        res = self._t.raw(
            "POST",
            "/model-hub/experiments/v2/re-run/",
            body=body,
            unwrap=None,
            options=options,
        )
        if wait or return_handle:
            fields = _parse_experiment_fields(res)
            if not fields["experiment_id"]:
                fields["id"] = experiment_id
                fields["experiment_id"] = experiment_id
            handle = ExperimentRun(self, fields)
            if wait:
                handle.wait(
                    timeout=timeout,
                    poll_interval=poll_interval,
                    options=options,
                    sleep_fn=sleep_fn,
                )
            return handle
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def rerun_cells(
        self,
        experiment_id: str,
        *,
        source_ids: Optional[Sequence[str]] = None,
        cells: Optional[Union[Sequence[Mapping[str, Any]], Mapping[str, Sequence[str]]]] = None,
        user_eval_metric_ids: Optional[Sequence[str]] = None,
        evaluator_version_ids: Optional[Mapping[str, str]] = None,
        acknowledge_http_side_effects: Optional[bool] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if source_ids is not None:
            body["source_ids"] = as_list(source_ids)
        normalized_cells = _normalize_rerun_cells_list(cells)
        if normalized_cells is not None:
            body["cells"] = normalized_cells
        if user_eval_metric_ids is not None:
            body["user_eval_metric_ids"] = as_list(user_eval_metric_ids)
        if evaluator_version_ids is not None:
            body["evaluator_version_ids"] = dict(evaluator_version_ids)
        if acknowledge_http_side_effects is not None:
            body["acknowledge_http_side_effects"] = bool(acknowledge_http_side_effects)
        res = self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/rerun-cells/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def compare(
        self,
        experiment_id: str,
        *,
        eval_template_ids: Optional[Sequence[str]] = None,
        weights: Optional[Mapping[str, Any]] = None,
        compare_experiment_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        _refuse_compare_experiment_ids(compare_experiment_ids)
        body: Dict[str, Any] = {**extra}
        if eval_template_ids is not None:
            body["eval_template_ids"] = as_list(eval_template_ids)
        if weights is not None:
            body["weights"] = dict(weights)
        res = self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/compare-experiments/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def add_eval(
        self,
        experiment_id: str,
        metric: ExperimentEvalInput,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = self._t.raw(
            "POST",
            f"/model-hub/experiments/{quote(experiment_id, safe='')}/add-eval/",
            body=_serialize_eval(metric),
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def run_evaluations(
        self,
        experiment_id: str,
        *,
        eval_template_ids: Optional[Sequence[str]] = None,
        evaluation_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        resolved_ids = one_list(eval_template_ids=eval_template_ids, evaluation_ids=evaluation_ids)
        body: Dict[str, Any] = {}
        if resolved_ids is not None:
            body["eval_template_ids"] = resolved_ids
        res = self._t.raw(
            "POST",
            f"/model-hub/experiments/{quote(experiment_id, safe='')}/run-evaluations/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    # --- W6 / W7 / W11 / W12 / E3 / E4 / E5 / E7 / E8 ---

    def rescore(
        self,
        experiment_id: str,
        *,
        eval_template_ids: Optional[Sequence[str]] = None,
        evaluation_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Alias for `run_evaluations()`."""
        return self.run_evaluations(
            experiment_id,
            eval_template_ids=eval_template_ids,
            evaluation_ids=evaluation_ids,
            options=options,
        )

    def run_on_traces(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Alias for `create_trace_run()`."""
        return self.create_trace_run(*args, **kwargs)

    def create_trace_run(
        self,
        dataset_id: str,
        *,
        dataset_version_id: Optional[str] = None,
        project_id: Optional[str] = None,
        match_key: str = "example_id",
        window: Optional[Mapping[str, Any]] = None,
        filters: Optional[Sequence[Mapping[str, Any]]] = None,
        trace_ids: Optional[Sequence[str]] = None,
        evaluator_metric_ids: Optional[Sequence[str]] = None,
        experiment_id: Optional[str] = None,
        run_id: Optional[str] = None,
        preview: Optional[bool] = None,
        evaluations: Sequence[ExperimentEvalInput] = (),
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Start a dataset trace-run experiment from existing traces (W6).

        The traces are those of ``project_id``, limited by ``window`` and ``filters``. A trace belongs to a row when its
        root span has the row's example id in the attribute named by ``match_key``.

        ``trace_ids`` is deprecated: the server does not take it, so passing it raises ``ValueError``.
        """
        _refuse_arguments("create_trace_run", _TRACE_RUN_REFUSED, {"trace_ids": trace_ids})
        resolved_ver_id =dataset_version_id or self._resolve_latest_dataset_version_id(
            dataset_id, options=options
        )
        body: Dict[str, Any] = {
            k: v
            for k, v in extra.items()
            if k not in ("name", "user_eval_metrics")
        }
        if resolved_ver_id:
            body["dataset_version_id"] = resolved_ver_id
        if project_id is not None:
            body["project_id"] = project_id
        if match_key is not None:
            body["match_key"] = match_key
        if window is not None:
            body["window"] = dict(window)
        if filters is not None:
            body["filters"] = [dict(f) for f in as_list(filters)]
        metric_ids = _trace_run_metric_ids(evaluator_metric_ids, evaluations)
        if metric_ids:
            body["evaluator_metric_ids"] = metric_ids
        if experiment_id is not None:
            body["experiment_id"] = experiment_id
        if run_id is not None:
            body["run_id"] = run_id
        if preview is not None:
            body["preview"] = bool(preview)
        res = self._t.raw(
            "POST",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/trace-runs/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def quick_test(
        self,
        dataset_id: str,
        *,
        sources: Sequence[ExperimentSource] = (),
        config: Optional[Mapping[str, Any]] = None,
        row_id: Optional[str] = None,
        trials: int = 1,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> ExperimentRun:
        """Run a quick test on a single dataset row (W11)."""
        body: Dict[str, Any] = {
            "trials": int(trials),
            "config": _normalize_quick_test_config(config, sources),
            **{k: v for k, v in extra.items() if k not in ("prompt_config", "user_eval_metrics")},
        }
        if row_id is not None:
            body["row_id"] = row_id
        res = self._t.raw(
            "POST",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/quick-tests/",
            body=body,
            unwrap=None,
            options=options,
        )
        return ExperimentRun(self, _parse_experiment_fields(res, fallback_dataset_id=dataset_id))

    def carry_over_preview(
        self,
        *,
        carry_over_from_experiment_id: Optional[str] = None,
        start_from_experiment_id: Optional[str] = None,
        dataset_id: str,
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput] = (),
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Preview unchanged rows that can be carried over from a prior experiment (W12)."""
        resolved_carry_over = carry_over_from_experiment_id or start_from_experiment_id
        if not resolved_carry_over:
            raise ValueError("carry_over_from_experiment_id is required for carry_over_preview.")
        body: Dict[str, Any] = {
            "carry_over_from_experiment_id": resolved_carry_over,
            "dataset_id": dataset_id,
            "prompt_config": [_serialize_source(s) for s in as_list(sources)],
            "user_eval_metrics": [_serialize_eval(e) for e in as_list(evaluations)],
            **extra,
        }
        res = self._t.raw(
            "POST",
            "/model-hub/experiments/v2/carry-over-preview/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def add_variant(
        self,
        experiment_id: str,
        *,
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput] = (),
        append_only: bool = True,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        return_handle: bool = False,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Any:
        """Append variants to an existing experiment (E3).

        ``append_only=False`` sends a full update instead: the server replaces the
        experiment's sources with ``sources`` and removes any source not listed.
        An empty ``sources`` is then an error, and nothing is sent.  ``None`` is the
        default, ``True``.
        """
        body: Dict[str, Any] = {
            "prompt_config": [_serialize_source(s) for s in as_list(sources)],
            **extra,
        }
        body["append_only"] = True if append_only is None else bool(append_only)
        _refuse_empty_replacement(body)
        if evaluations:
            body["user_eval_metrics"] = [_serialize_eval(e) for e in as_list(evaluations)]
        res = self._t.raw(
            "PUT",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/",
            body=body,
            unwrap=None,
            options=options,
        )
        if wait or return_handle:
            fields = _parse_experiment_fields(res)
            if not fields["experiment_id"]:
                fields["id"] = experiment_id
                fields["experiment_id"] = experiment_id
            handle = ExperimentRun(self, fields)
            if wait:
                handle.wait(
                    timeout=timeout,
                    poll_interval=poll_interval,
                    options=options,
                    sleep_fn=sleep_fn,
                )
            return handle
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def create_run(
        self,
        experiment_id: str,
        *,
        parent_run_id: Optional[str] = None,
        kind: str = "iteration",
        scope: Optional[Mapping[str, Any]] = None,
        trials: int = 1,
        carry_over: bool = True,
        changes: Optional[Sequence[Mapping[str, Any]]] = None,
        sources: Optional[Sequence[ExperimentSource]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> ExperimentRun:
        """Create a child iteration run under an existing experiment (E4)."""
        body = _build_iterate_body(
            parent_run_id=parent_run_id,
            kind=kind,
            scope=scope,
            trials=trials,
            carry_over=carry_over,
            changes=changes,
            sources=sources,
            extra=extra,
        )
        res = self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/runs/",
            body=body,
            unwrap=None,
            options=options,
        )
        fields = _parse_experiment_fields(res)
        if not fields["experiment_id"]:
            fields["id"] = experiment_id
            fields["experiment_id"] = experiment_id
        return ExperimentRun(self, fields)

    def resume(
        self,
        experiment_id: str,
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        return_handle: bool = False,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Any:
        """Resume a paused or stopped experiment (E5)."""
        res = self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/resume/",
            body={},
            unwrap=None,
            options=options,
        )
        if wait or return_handle:
            fields = _parse_experiment_fields(res)
            if not fields["experiment_id"]:
                fields["id"] = experiment_id
                fields["experiment_id"] = experiment_id
            handle = ExperimentRun(self, fields)
            if wait:
                handle.wait(
                    timeout=timeout,
                    poll_interval=poll_interval,
                    options=options,
                    sleep_fn=sleep_fn,
                )
            return handle
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def run_control(
        self, experiment_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        """Fetch current run-control state for an experiment (E5)."""
        res = self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/run-control/",
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def control_run(
        self,
        run_id: str,
        *,
        action: str,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Send a run-control action (`stop` or `resume`) to an R4 run (E5)."""
        res = self._t.raw(
            "POST",
            f"/model-hub/r4/runs/{quote(run_id, safe='')}/control/",
            body={"action": action, **extra},
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def get_schedule(
        self, experiment_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        """Get the recurring schedule configuration for an experiment (E7)."""
        res = self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/schedule/",
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def set_schedule(
        self,
        experiment_id: str,
        *,
        frequency: str,
        time: Optional[str] = None,
        weekday: Optional[int] = None,
        timezone: str = "UTC",
        threshold: Optional[int] = None,
        notification_emails: Optional[Sequence[str]] = None,
        webhook_url: Optional[str] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Configure a recurring schedule, alerts, or webhook on an experiment (E7)."""
        body: Dict[str, Any] = {"frequency": frequency, "timezone": timezone, **extra}
        if time is not None:
            body["time"] = time
        if weekday is not None:
            body["weekday"] = int(weekday)
        if threshold is not None:
            body["threshold"] = _validate_schedule_threshold(threshold)
        if notification_emails is not None:
            body["notification_emails"] = as_list(notification_emails)
        if webhook_url is not None:
            body["webhook_url"] = webhook_url
        res = self._t.raw(
            "PUT",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/schedule/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def record_run(
        self,
        experiment_id: str,
        run_id: str,
        *,
        items: Optional[Sequence[Mapping[str, Any]]] = None,
        outputs: Optional[Sequence[Mapping[str, Any]]] = None,
        scores: Optional[Sequence[Mapping[str, Any]]] = None,
        judgements: Optional[Sequence[Mapping[str, Any]]] = None,
        status: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        options: Optional[RequestOptions] = None,
        **payload: Any,
    ) -> Dict[str, Any]:
        """Mark a finished experiment run as recorded and listed (E8).

        ``items``, ``outputs``, ``scores``, ``judgements``, ``status`` and ``metadata`` are deprecated: the server does
        not take them, so passing one raises ``ValueError`` with the call to use instead.
        """
        _refuse_arguments("record_run", _RECORD_RUN_REFUSED, {
            "items": items, "outputs": outputs, "scores": scores, "judgements": judgements, "status": status,
            "metadata": metadata, **payload,
        })
        res = self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/runs/{quote(run_id, safe='')}/record/",
            body={},
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def get_external_run(
        self, run_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        """Fetch header and summary for an external experiment run (W7)."""
        run_id = _normalize_uuid_identifier(run_id)
        res = self._t.raw(
            "GET",
            f"/model-hub/experiment-runs/{quote(run_id, safe='')}/",
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def evaluate_external_run(
        self,
        run_id: str,
        *,
        evaluator_metric_id: str,
        eval_run_id: Optional[str] = None,
        evaluator_version_id: Optional[str] = None,
        item_ids: Optional[Sequence[str]] = None,
        mapping: Optional[Mapping[str, str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Score an external experiment run with an evaluator metric (W7).

        ``evaluator_metric_id`` is the ID of an evaluation of the dataset, as
        ``datasets.evals.list(dataset_id, eval_type="user")`` gives it.  With
        ``evaluator_version_id`` the evaluation must be bound to the run: name it in
        ``evaluator_metric_ids`` of `upload_results`, and read its version from
        ``evaluator_bindings`` of `get_external_run`.  ``mapping`` names what the evaluator
        reads, for example ``{"output": "output"}``.  The scores are in a run of their own,
        which this call returns.
        """
        run_id, eval_run_id, evaluator_metric_id = map(
            _normalize_uuid_identifier, (run_id, eval_run_id, evaluator_metric_id)
        )
        version_id, normalized_item_ids, normalized_mapping = _validate_external_evaluation_scope(
            evaluator_version_id, item_ids, mapping
        )
        body: Dict[str, Any] = {
            "run_id": eval_run_id or str(uuid.uuid4()),
            "evaluator_metric_id": evaluator_metric_id,
        }
        if version_id:
            body["evaluator_version_id"] = version_id
        if normalized_item_ids is not None:
            body["item_ids"] = normalized_item_ids
        if normalized_mapping is not None:
            body["mapping"] = normalized_mapping
        res = self._t.raw(
            "POST",
            f"/model-hub/experiment-runs/{quote(run_id, safe='')}/evaluate/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def _create_live_row_snapshot(
        self,
        dataset_id: str,
        expected_items: Sequence[Mapping[str, Any]],
        *,
        options: Optional[RequestOptions] = None,
    ) -> Optional[str]:
        page_size = 200
        page_index: Optional[int] = 0
        seen_pages: set[int] = set()
        live_rows: List[tuple[str, Dict[str, Any]]] = []
        for _ in range(500):
            if page_index is None or page_index in seen_pages:
                break
            seen_pages.add(page_index)
            page_raw = self._t.raw(
                "GET",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/get-dataset-table/",
                query={"page_size": page_size, "current_page_index": page_index},
                unwrap=None,
                options=options,
            )
            page_rows, next_page = _extract_live_rows_from_table_page(
                page_raw, page_index, page_size
            )
            live_rows.extend(page_rows)
            if len(live_rows) >= 10_000:
                break
            page_index = next_page
        snapshot_items = _build_live_snapshot_items(live_rows, expected_items)
        if not snapshot_items:
            return None
        created = self._t.raw(
            "POST",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/versions/",
            body={
                "items": snapshot_items,
                "description": "Auto-captured live rows for experiment run",
                "metadata": {"capture": "sdk-auto-snapshot-v1"},
            },
            unwrap=None,
            options=options,
        )
        return _extract_created_version_id(created)

    def upload_results(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        dataset_id: Optional[str] = None,
        name: Optional[str] = None,
        run_id: Optional[str] = None,
        dataset_version_id: Optional[str] = None,
        expected_items: Optional[Union[int, Sequence[Mapping[str, Any]]]] = None,
        evaluator_metric_ids: Optional[Sequence[str]] = None,
        experiment_id: Optional[str] = None,
        model_config: Optional[Mapping[str, Any]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        create: Optional[bool] = None,
        batch_size: int = 100,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """Upload per-row experiment run results with strict schema & <=100 batching.

        A row has no ``score``, ``scores`` or ``passed``.  ``evaluator_metric_ids`` binds
        evaluations of the dataset to the run that this call creates; a run that exists
        already keeps its own.  Only bound evaluations can score the run with
        `evaluate_external_run` and a version, and only for these a row can bring its own
        ``score_refs``; see ``docs/experiments-reporter.md`` in the repository.
        """
        dataset_id, run_id, dataset_version_id, experiment_id = map(
            _normalize_uuid_identifier, (dataset_id, run_id, dataset_version_id, experiment_id)
        )
        if not (1 <= batch_size <= 100):
            raise ValueError("batch_size must be between 1 and 100")
        rows = [dict(r) for r in as_list(items)]
        _reject_inline_scores(rows)
        explicit_run_id = (run_id or "").strip()
        should_create = (
            bool(create)
            if create is not None
            else (not explicit_run_id or dataset_version_id is not None or dataset_id is not None)
        )
        target_run_id = explicit_run_id or str(uuid.uuid4())
        target_exp_id = str(experiment_id or "").strip()
        created_app_url: str | None = None
        created_trace_url: str | None = None
        if should_create:
            if not dataset_version_id and not dataset_id:
                raise ValueError(
                    "dataset_version_id or dataset_id is required when creating a new experiment run."
                )
            planned_items = _build_external_expected_items(rows, expected_items)
            create_body: Dict[str, Any] = {
                "run_id": target_run_id,
                "expected_items": planned_items,
            }
            if dataset_version_id:
                create_body["dataset_version_id"] = dataset_version_id
            elif dataset_id:
                create_body["dataset_id"] = dataset_id
            if evaluator_metric_ids is not None:
                create_body["evaluator_metric_ids"] = _normalize_uuid_identifiers(evaluator_metric_ids)
            if experiment_id is not None:
                create_body["experiment_id"] = experiment_id
            if model_config is not None:
                create_body["model_config"] = dict(model_config)
            meta_out = dict(metadata or {})
            if name and "name" not in meta_out:
                meta_out["name"] = name
            if meta_out:
                create_body["metadata"] = meta_out
            try:
                created_raw = self._t.raw(
                    "POST",
                    "/model-hub/experiment-runs/",
                    body=create_body,
                    unwrap=None,
                    options=options,
                )
            except Exception as exc:
                if dataset_version_id or not dataset_id or not _should_retry_with_live_snapshot(exc):
                    raise
                snapshot_ver_id = self._create_live_row_snapshot(
                    dataset_id, planned_items, options=options
                )
                if not snapshot_ver_id:
                    raise
                retry_body = dict(create_body)
                retry_body.pop("dataset_id", None)
                retry_body["dataset_version_id"] = snapshot_ver_id
                created_raw = self._t.raw(
                    "POST",
                    "/model-hub/experiment-runs/",
                    body=retry_body,
                    unwrap=None,
                    options=options,
                )
            created = _extract_result(created_raw)
            if isinstance(created, Mapping):
                target_run_id = str(
                    created.get("run_id") or created.get("id") or target_run_id
                ).strip()
                if created.get("experiment_id"):
                    target_exp_id = str(created["experiment_id"]).strip()
                if isinstance(created.get("app_url"), str) and created["app_url"].strip():
                    created_app_url = created["app_url"].strip()
                raw_turl = created.get("trace_url") or created.get("traces_url")
                if isinstance(raw_turl, str) and raw_turl.strip():
                    created_trace_url = raw_turl.strip()
        normalized_rows = [
            _normalize_external_run_result_item(target_run_id, row) for row in rows
        ]
        batch_count = 0
        for idx in range(0, len(normalized_rows), batch_size):
            batch = normalized_rows[idx : idx + batch_size]
            self._t.raw(
                "POST",
                f"/model-hub/experiment-runs/{quote(target_run_id, safe='')}/results/",
                body={"items": batch},
                unwrap=None,
                options=options,
            )
            batch_count += 1
        out: Dict[str, Any] = {
            "run_id": target_run_id,
            "uploaded_count": len(normalized_rows),
            "batch_count": batch_count,
        }
        if target_exp_id:
            out["experiment_id"] = target_exp_id
        if created_app_url:
            out["app_url"] = created_app_url
        if created_trace_url:
            out["trace_url"] = created_trace_url
        uploaded_trace_ids = list(
            dict.fromkeys(
                str(r["trace_id"]).strip()
                for r in normalized_rows
                if r.get("trace_id") is not None and str(r["trace_id"]).strip()
            )
        )
        if uploaded_trace_ids:
            out["trace_ids"] = uploaded_trace_ids
        if wait:
            if target_exp_id:
                handle = self.open(target_exp_id, options=options)
                handle.wait(
                    timeout=timeout,
                    poll_interval=poll_interval,
                    options=options,
                    sleep_fn=sleep_fn,
                )
                out["status"] = handle.status
                out["experiment"] = handle.raw
            else:
                _validate_wait_args(timeout, poll_interval)
                deadline = time.monotonic() + timeout
                detail = self.get_external_run(target_run_id, options=options)
                while not _is_terminal_status(_extract_status(detail)):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"Experiment run {target_run_id} did not finish within {timeout:g}s"
                        )
                    sleep_fn(min(poll_interval, remaining))
                    detail = self.get_external_run(target_run_id, options=options)
                out["status"] = _extract_status(detail)
                out["run"] = detail
        return out

    def pairwise_judge(
        self,
        experiment_id: str,
        *,
        run_a: Optional[str] = None,
        run_b: Optional[str] = None,
        judge_version: Optional[str] = None,
        candidate_a: Optional[str] = None,
        candidate_b: Optional[str] = None,
        judge_template_id: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Start a pairwise judge job comparing two runs (`run_a`, `run_b`, `judge_version`)."""
        body = _build_pairwise_judge_body(
            run_a=run_a,
            run_b=run_b,
            judge_version=judge_version,
            candidate_a=candidate_a,
            candidate_b=candidate_b,
            judge_template_id=judge_template_id,
            extra=extra,
        )
        res = self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/judges/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        out = dict(data) if isinstance(data, Mapping) else {"result": data}
        if wait:
            _validate_wait_args(timeout, poll_interval)
            job_id = str(out.get("job_id") or out.get("id") or "").strip()
            if job_id:
                deadline = time.monotonic() + timeout
                while not _is_terminal_status(_extract_status(out)):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Pairwise judge job {job_id} did not finish within {timeout}s")
                    sleep_fn(min(poll_interval, max(0.0, deadline - time.monotonic())))
                    out = self.get_pairwise_judge(experiment_id, job_id, options=options)
        return out

    def list_pairwise_judges(
        self,
        experiment_id: str,
        *,
        run_a: str,
        run_b: str,
        offset: int = 0,
        limit: int = 50,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """List pairwise judge jobs comparing two runs (E8)."""
        res = self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/judges/",
            query={"run_a": run_a, "run_b": run_b, "offset": offset, "limit": limit},
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def pairwise_preference(
        self,
        experiment_id: str,
        *,
        run_a: str,
        run_b: str,
        row_id: str,
        winner: str,
        note: str = "",
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Record a human pairwise preference (`a`, `b`, or `tie`) on one row (E8)."""
        res = self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/",
            body={
                "run_a": run_a,
                "run_b": run_b,
                "row_id": row_id,
                "winner": winner,
                "note": note,
            },
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def get_pairwise_judge(
        self,
        experiment_id: str,
        job_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/judges/{quote(job_id, safe='')}/",
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def cancel_pairwise_judge(
        self,
        experiment_id: str,
        job_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/judges/{quote(job_id, safe='')}/cancel/",
            body={},
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def pairwise_summary(
        self,
        experiment_id: str,
        *,
        run_a: Optional[str] = None,
        run_b: Optional[str] = None,
        judge_job: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        query: Dict[str, Any] = {}
        if run_a is not None:
            query["run_a"] = run_a
        if run_b is not None:
            query["run_b"] = run_b
        if judge_job is not None:
            query["judge_job"] = judge_job
        res = self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/summary/",
            query=query or None,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def start_review(
        self,
        dataset_id: str,
        *,
        name: str,
        mode: str = "rubric",
        run_id: Optional[str] = None,
        example_ids: Optional[Sequence[str]] = None,
        row_ids: Optional[Sequence[str]] = None,
        label_ids: Optional[Sequence[str]] = None,
        instructions: Optional[str] = None,
        run_b_id: Optional[str] = None,
        blind: Optional[bool] = None,
        queue_id: Optional[str] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Create a dataset/experiment result review session (X6)."""
        body = _build_review_body(
            name=name,
            mode=mode,
            run_id=run_id,
            example_ids=example_ids,
            row_ids=row_ids,
            label_ids=label_ids,
            instructions=instructions,
            run_b_id=run_b_id,
            blind=blind,
            queue_id=queue_id,
            extra=extra,
        )
        res = self._t.raw(
            "POST",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/result-reviews/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def list_reviews(
        self,
        dataset_id: str,
        *,
        experiment_id: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> List[Dict[str, Any]]:
        """Read result-review capabilities/entries for a dataset (no query params allowed)."""
        del experiment_id  # ResultReviewView GET accepts zero query params.
        res = self._t.raw(
            "GET",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/result-reviews/",
            unwrap=None,
            options=options,
        )
        return _extract_reviews_result(res)

class AsyncExperiments(AsyncExperimentsResource):
    """`client.experiments` for `AsyncClient`: async `ExperimentRun` workflows."""

    async def _resolve_latest_dataset_version_id(
        self,
        dataset_id: str,
        *,
        options: Optional[RequestOptions] = None,
        allow_missing: bool = False,
    ) -> Optional[str]:
        res = await self._t.raw(
            "GET",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/versions/",
            query={"limit": 1, "offset": 0},
            unwrap=None,
            options=options,
        )
        ver_id = _extract_latest_dataset_version_id(res)
        if not ver_id and not allow_missing:
            raise ValueError(
                f"No saved dataset version found for dataset {dataset_id}; pass dataset_version_id explicitly."
            )
        return ver_id or None

    async def run(
        self,
        *,
        name: str,
        dataset_id: str,
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput],
        experiment_type: ExperimentType = "llm",
        description: Optional[str] = None,
        column_id: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        split_ids: Optional[Sequence[str]] = None,
        sample: Optional[Union[int, Dict[str, Any]]] = None,
        trials: Optional[int] = None,
        max_concurrency: Optional[int] = None,
        limits: Optional[Dict[str, Any]] = None,
        error_policy: Optional[Union[str, Dict[str, Any]]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        record: Optional[bool] = None,
        start_from_experiment_id: Optional[str] = None,
        carry_over_from_experiment_id: Optional[str] = None,
        dataset_version_id: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        on_poll: Optional[Callable[[AsyncExperimentRun], None]] = None,
        options: Optional[RequestOptions] = None,
    ) -> AsyncExperimentRun:
        dataset_id = _normalize_uuid_identifier(dataset_id)
        column_id = _normalize_uuid_identifier(column_id)
        row_ids = _normalize_uuid_identifiers(row_ids)
        split_ids = _normalize_uuid_identifiers(split_ids)
        start_from_experiment_id = _normalize_uuid_identifier(start_from_experiment_id)
        carry_over_from_experiment_id = _normalize_uuid_identifier(carry_over_from_experiment_id)
        dataset_version_id = _normalize_uuid_identifier(dataset_version_id)
        body = _build_create_body(
            name=name,
            dataset_id=dataset_id,
            sources=sources,
            evaluations=evaluations,
            experiment_type=experiment_type,
            description=description,
            column_id=column_id,
            row_ids=row_ids,
            split_ids=split_ids,
            sample=sample,
            trials=trials,
            max_concurrency=max_concurrency,
            limits=limits,
            error_policy=error_policy,
            metadata=metadata,
            record=record,
            start_from_experiment_id=start_from_experiment_id,
            carry_over_from_experiment_id=carry_over_from_experiment_id,
            dataset_version_id=dataset_version_id,
        )
        raw = await self._t.raw(
            "POST",
            "/model-hub/experiments/v2/",
            body=body,
            unwrap=None,
            options=options,
        )
        fields = _parse_experiment_fields(
            raw, fallback_name=name, fallback_dataset_id=dataset_id
        )
        if not fields["id"]:
            listing = await self._t.raw(
                "GET",
                "/model-hub/experiments/v2/list/",
                query={"dataset_id": dataset_id, "search": name},
                unwrap=None,
                options=options,
            )
            for item in _extract_list_items(listing):
                if item.get("name") == name and (item.get("id") or item.get("experiment_id")):
                    exp_id = str(item.get("id") or item.get("experiment_id"))
                    fields["id"] = exp_id
                    fields["experiment_id"] = exp_id
                    fields["run_id"] = str(item.get("run_id") or exp_id)
                    if item.get("status"):
                        fields["status"] = str(item["status"])
                    break

        handle = AsyncExperimentRun(self, fields)
        if wait:
            if not handle.experiment_id:
                raise RuntimeError(
                    f"Experiment '{name}' started without an experiment_id; cannot wait."
                )
            await handle.wait(
                timeout=timeout,
                poll_interval=poll_interval,
                on_poll=on_poll,
                options=options,
            )
        return handle

    async def open(
        self, experiment_id: str, *, options: Optional[RequestOptions] = None
    ) -> AsyncExperimentRun:
        handle = AsyncExperimentRun(
            self,
            {
                "id": experiment_id,
                "experiment_id": experiment_id,
            },
        )
        return await handle.refresh(options=options)

    async def rows(
        self,
        experiment_id: str,
        *,
        page: int = 1,
        page_size: int = 50,
        row_id: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        if row_id is not None:
            path = f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/rows/{quote(row_id, safe='')}/"
            query = None
        else:
            path = f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/rows/"
            query = {
                "current_page_index": max(0, int(page) - 1),
                "page_size": page_size,
            }
        res = await self._t.raw("GET", path, query=query, unwrap=None, options=options)
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def stats(
        self, experiment_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/stats/",
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def eval_stats(
        self,
        experiment_id: str,
        evaluation_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/evaluations/{quote(evaluation_id, safe='')}/stats/",
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def download(
        self,
        experiment_id: str,
        *,
        file_path: Optional[Union[str, Path]] = None,
        format: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> Union[bytes, Path]:
        """Download experiment results (the platform endpoint currently returns CSV only)."""
        query = {"format": format} if format else None
        res = await self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/download/",
            query=query,
            decode="bytes",
            unwrap=None,
            options=options,
        )
        content = _encode_download_bytes(res)
        if file_path is not None:
            target = Path(file_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            return target
        return content

    async def stop(
        self, experiment_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/stop/",
            body={},
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def cancel(
        self, experiment_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        return await self.stop(experiment_id, options=options)

    async def delete(
        self,
        experiment_ids: Sequence[str],
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "DELETE",
            "/model-hub/experiments/v2/delete/",
            body={"experiment_ids": as_list(experiment_ids)},
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def rerun(
        self,
        experiment_id: str,
        *,
        name: Optional[str] = None,
        experiment_ids: Optional[Sequence[str]] = None,
        use_temporal: Optional[bool] = None,
        max_concurrent_rows: Optional[int] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        return_handle: bool = False,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Any:
        del name  # Rerun endpoint rejects unknown fields (400).
        body: Dict[str, Any] = {
            "experiment_ids": as_list(experiment_ids if experiment_ids is not None else experiment_id),
            **{k: v for k, v in extra.items() if k not in ("experiment_id", "name")},
        }
        if use_temporal is not None:
            body["use_temporal"] = bool(use_temporal)
        if max_concurrent_rows is not None:
            body["max_concurrent_rows"] = int(max_concurrent_rows)
        res = await self._t.raw(
            "POST",
            "/model-hub/experiments/v2/re-run/",
            body=body,
            unwrap=None,
            options=options,
        )
        if wait or return_handle:
            fields = _parse_experiment_fields(res)
            if not fields["experiment_id"]:
                fields["id"] = experiment_id
                fields["experiment_id"] = experiment_id
            handle = AsyncExperimentRun(self, fields)
            if wait:
                await handle.wait(
                    timeout=timeout,
                    poll_interval=poll_interval,
                    options=options,
                    sleep_fn=sleep_fn,
                )
            return handle
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def rerun_cells(
        self,
        experiment_id: str,
        *,
        source_ids: Optional[Sequence[str]] = None,
        cells: Optional[Union[Sequence[Mapping[str, Any]], Mapping[str, Sequence[str]]]] = None,
        user_eval_metric_ids: Optional[Sequence[str]] = None,
        evaluator_version_ids: Optional[Mapping[str, str]] = None,
        acknowledge_http_side_effects: Optional[bool] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if source_ids is not None:
            body["source_ids"] = as_list(source_ids)
        normalized_cells = _normalize_rerun_cells_list(cells)
        if normalized_cells is not None:
            body["cells"] = normalized_cells
        if user_eval_metric_ids is not None:
            body["user_eval_metric_ids"] = as_list(user_eval_metric_ids)
        if evaluator_version_ids is not None:
            body["evaluator_version_ids"] = dict(evaluator_version_ids)
        if acknowledge_http_side_effects is not None:
            body["acknowledge_http_side_effects"] = bool(acknowledge_http_side_effects)
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/rerun-cells/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def compare(
        self,
        experiment_id: str,
        *,
        eval_template_ids: Optional[Sequence[str]] = None,
        weights: Optional[Mapping[str, Any]] = None,
        compare_experiment_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        _refuse_compare_experiment_ids(compare_experiment_ids)
        body: Dict[str, Any] = {**extra}
        if eval_template_ids is not None:
            body["eval_template_ids"] = as_list(eval_template_ids)
        if weights is not None:
            body["weights"] = dict(weights)
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/compare-experiments/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def add_eval(
        self,
        experiment_id: str,
        metric: ExperimentEvalInput,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/{quote(experiment_id, safe='')}/add-eval/",
            body=_serialize_eval(metric),
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def run_evaluations(
        self,
        experiment_id: str,
        *,
        eval_template_ids: Optional[Sequence[str]] = None,
        evaluation_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        resolved_ids = one_list(eval_template_ids=eval_template_ids, evaluation_ids=evaluation_ids)
        body: Dict[str, Any] = {}
        if resolved_ids is not None:
            body["eval_template_ids"] = resolved_ids
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/{quote(experiment_id, safe='')}/run-evaluations/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def rescore(
        self,
        experiment_id: str,
        *,
        eval_template_ids: Optional[Sequence[str]] = None,
        evaluation_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Alias for `run_evaluations()`."""
        return await self.run_evaluations(
            experiment_id,
            eval_template_ids=eval_template_ids,
            evaluation_ids=evaluation_ids,
            options=options,
        )

    async def run_on_traces(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Alias for `create_trace_run()`."""
        return await self.create_trace_run(*args, **kwargs)

    async def create_trace_run(
        self,
        dataset_id: str,
        *,
        dataset_version_id: Optional[str] = None,
        project_id: Optional[str] = None,
        match_key: str = "example_id",
        window: Optional[Mapping[str, Any]] = None,
        filters: Optional[Sequence[Mapping[str, Any]]] = None,
        trace_ids: Optional[Sequence[str]] = None,
        evaluator_metric_ids: Optional[Sequence[str]] = None,
        experiment_id: Optional[str] = None,
        run_id: Optional[str] = None,
        preview: Optional[bool] = None,
        evaluations: Sequence[ExperimentEvalInput] = (),
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Start a dataset trace-run experiment from existing traces (W6).

        The traces are those of ``project_id``, limited by ``window`` and ``filters``. A trace belongs to a row when its
        root span has the row's example id in the attribute named by ``match_key``.

        ``trace_ids`` is deprecated: the server does not take it, so passing it raises ``ValueError``.
        """
        _refuse_arguments("create_trace_run", _TRACE_RUN_REFUSED, {"trace_ids": trace_ids})
        resolved_ver_id = dataset_version_id or await self._resolve_latest_dataset_version_id(
            dataset_id, options=options
        )
        body: Dict[str, Any] = {
            k: v
            for k, v in extra.items()
            if k not in ("name", "user_eval_metrics")
        }
        body["dataset_version_id"] = resolved_ver_id
        if project_id is not None:
            body["project_id"] = project_id
        if match_key is not None:
            body["match_key"] = match_key
        if window is not None:
            body["window"] = dict(window)
        if filters is not None:
            body["filters"] = [dict(f) for f in as_list(filters)]
        metric_ids = _trace_run_metric_ids(evaluator_metric_ids, evaluations)
        if metric_ids:
            body["evaluator_metric_ids"] = metric_ids
        if experiment_id is not None:
            body["experiment_id"] = experiment_id
        if run_id is not None:
            body["run_id"] = run_id
        if preview is not None:
            body["preview"] = bool(preview)
        res = await self._t.raw(
            "POST",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/trace-runs/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def quick_test(
        self,
        dataset_id: str,
        *,
        sources: Sequence[ExperimentSource] = (),
        config: Optional[Mapping[str, Any]] = None,
        row_id: Optional[str] = None,
        trials: int = 1,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> AsyncExperimentRun:
        body: Dict[str, Any] = {
            "trials": int(trials),
            "config": _normalize_quick_test_config(config, sources),
            **{k: v for k, v in extra.items() if k not in ("prompt_config", "user_eval_metrics")},
        }
        if row_id is not None:
            body["row_id"] = row_id
        res = await self._t.raw(
            "POST",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/quick-tests/",
            body=body,
            unwrap=None,
            options=options,
        )
        return AsyncExperimentRun(self, _parse_experiment_fields(res, fallback_dataset_id=dataset_id))

    async def carry_over_preview(
        self,
        *,
        carry_over_from_experiment_id: Optional[str] = None,
        start_from_experiment_id: Optional[str] = None,
        dataset_id: str,
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput] = (),
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        resolved_carry_over = carry_over_from_experiment_id or start_from_experiment_id
        if not resolved_carry_over:
            raise ValueError("carry_over_from_experiment_id is required for carry_over_preview.")
        body: Dict[str, Any] = {
            "carry_over_from_experiment_id": resolved_carry_over,
            "dataset_id": dataset_id,
            "prompt_config": [_serialize_source(s) for s in as_list(sources)],
            "user_eval_metrics": [_serialize_eval(e) for e in as_list(evaluations)],
            **extra,
        }
        res = await self._t.raw(
            "POST",
            "/model-hub/experiments/v2/carry-over-preview/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def add_variant(
        self,
        experiment_id: str,
        *,
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput] = (),
        append_only: bool = True,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        return_handle: bool = False,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Any:
        body: Dict[str, Any] = {
            "prompt_config": [_serialize_source(s) for s in as_list(sources)],
            **extra,
        }
        body["append_only"] = True if append_only is None else bool(append_only)
        _refuse_empty_replacement(body)
        if evaluations:
            body["user_eval_metrics"] = [_serialize_eval(e) for e in as_list(evaluations)]
        res = await self._t.raw(
            "PUT",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/",
            body=body,
            unwrap=None,
            options=options,
        )
        if wait or return_handle:
            fields = _parse_experiment_fields(res)
            if not fields["experiment_id"]:
                fields["id"] = experiment_id
                fields["experiment_id"] = experiment_id
            handle = AsyncExperimentRun(self, fields)
            if wait:
                await handle.wait(
                    timeout=timeout,
                    poll_interval=poll_interval,
                    options=options,
                    sleep_fn=sleep_fn,
                )
            return handle
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def create_run(
        self,
        experiment_id: str,
        *,
        parent_run_id: Optional[str] = None,
        kind: str = "iteration",
        scope: Optional[Mapping[str, Any]] = None,
        trials: int = 1,
        carry_over: bool = True,
        changes: Optional[Sequence[Mapping[str, Any]]] = None,
        sources: Optional[Sequence[ExperimentSource]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> AsyncExperimentRun:
        body = _build_iterate_body(
            parent_run_id=parent_run_id,
            kind=kind,
            scope=scope,
            trials=trials,
            carry_over=carry_over,
            changes=changes,
            sources=sources,
            extra=extra,
        )
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/runs/",
            body=body,
            unwrap=None,
            options=options,
        )
        fields = _parse_experiment_fields(res)
        if not fields["experiment_id"]:
            fields["id"] = experiment_id
            fields["experiment_id"] = experiment_id
        return AsyncExperimentRun(self, fields)

    async def resume(
        self,
        experiment_id: str,
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        return_handle: bool = False,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Any:
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/resume/",
            body={},
            unwrap=None,
            options=options,
        )
        if wait or return_handle:
            fields = _parse_experiment_fields(res)
            if not fields["experiment_id"]:
                fields["id"] = experiment_id
                fields["experiment_id"] = experiment_id
            handle = AsyncExperimentRun(self, fields)
            if wait:
                await handle.wait(
                    timeout=timeout,
                    poll_interval=poll_interval,
                    options=options,
                    sleep_fn=sleep_fn,
                )
            return handle
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def run_control(
        self, experiment_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/run-control/",
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def control_run(
        self,
        run_id: str,
        *,
        action: str,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "POST",
            f"/model-hub/r4/runs/{quote(run_id, safe='')}/control/",
            body={"action": action, **extra},
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def get_schedule(
        self, experiment_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/schedule/",
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def set_schedule(
        self,
        experiment_id: str,
        *,
        frequency: str,
        time: Optional[str] = None,
        weekday: Optional[int] = None,
        timezone: str = "UTC",
        threshold: Optional[int] = None,
        notification_emails: Optional[Sequence[str]] = None,
        webhook_url: Optional[str] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"frequency": frequency, "timezone": timezone, **extra}
        if time is not None:
            body["time"] = time
        if weekday is not None:
            body["weekday"] = int(weekday)
        if threshold is not None:
            body["threshold"] = _validate_schedule_threshold(threshold)
        if notification_emails is not None:
            body["notification_emails"] = as_list(notification_emails)
        if webhook_url is not None:
            body["webhook_url"] = webhook_url
        res = await self._t.raw(
            "PUT",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/schedule/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def record_run(
        self,
        experiment_id: str,
        run_id: str,
        *,
        items: Optional[Sequence[Mapping[str, Any]]] = None,
        outputs: Optional[Sequence[Mapping[str, Any]]] = None,
        scores: Optional[Sequence[Mapping[str, Any]]] = None,
        judgements: Optional[Sequence[Mapping[str, Any]]] = None,
        status: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        options: Optional[RequestOptions] = None,
        **payload: Any,
    ) -> Dict[str, Any]:
        """Mark a finished experiment run as recorded and listed (E8).

        ``items``, ``outputs``, ``scores``, ``judgements``, ``status`` and ``metadata`` are deprecated: the server does
        not take them, so passing one raises ``ValueError`` with the call to use instead.
        """
        _refuse_arguments("record_run", _RECORD_RUN_REFUSED, {
            "items": items, "outputs": outputs, "scores": scores, "judgements": judgements, "status": status,
            "metadata": metadata, **payload,
        })
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/runs/{quote(run_id, safe='')}/record/",
            body={},
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def get_external_run(
        self, run_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        run_id = _normalize_uuid_identifier(run_id)
        res = await self._t.raw(
            "GET",
            f"/model-hub/experiment-runs/{quote(run_id, safe='')}/",
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def evaluate_external_run(
        self,
        run_id: str,
        *,
        evaluator_metric_id: str,
        eval_run_id: Optional[str] = None,
        evaluator_version_id: Optional[str] = None,
        item_ids: Optional[Sequence[str]] = None,
        mapping: Optional[Mapping[str, str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        run_id, eval_run_id, evaluator_metric_id = map(
            _normalize_uuid_identifier, (run_id, eval_run_id, evaluator_metric_id)
        )
        version_id, normalized_item_ids, normalized_mapping = _validate_external_evaluation_scope(
            evaluator_version_id, item_ids, mapping
        )
        body: Dict[str, Any] = {
            "run_id": eval_run_id or str(uuid.uuid4()),
            "evaluator_metric_id": evaluator_metric_id,
        }
        if version_id:
            body["evaluator_version_id"] = version_id
        if normalized_item_ids is not None:
            body["item_ids"] = normalized_item_ids
        if normalized_mapping is not None:
            body["mapping"] = normalized_mapping
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiment-runs/{quote(run_id, safe='')}/evaluate/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def _create_live_row_snapshot(
        self,
        dataset_id: str,
        expected_items: Sequence[Mapping[str, Any]],
        *,
        options: Optional[RequestOptions] = None,
    ) -> Optional[str]:
        page_size = 200
        page_index: Optional[int] = 0
        seen_pages: set[int] = set()
        live_rows: List[tuple[str, Dict[str, Any]]] = []
        for _ in range(500):
            if page_index is None or page_index in seen_pages:
                break
            seen_pages.add(page_index)
            page_raw = await self._t.raw(
                "GET",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/get-dataset-table/",
                query={"page_size": page_size, "current_page_index": page_index},
                unwrap=None,
                options=options,
            )
            page_rows, next_page = _extract_live_rows_from_table_page(
                page_raw, page_index, page_size
            )
            live_rows.extend(page_rows)
            if len(live_rows) >= 10_000:
                break
            page_index = next_page
        snapshot_items = _build_live_snapshot_items(live_rows, expected_items)
        if not snapshot_items:
            return None
        created = await self._t.raw(
            "POST",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/versions/",
            body={
                "items": snapshot_items,
                "description": "Auto-captured live rows for experiment run",
                "metadata": {"capture": "sdk-auto-snapshot-v1"},
            },
            unwrap=None,
            options=options,
        )
        return _extract_created_version_id(created)

    async def upload_results(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        dataset_id: Optional[str] = None,
        name: Optional[str] = None,
        run_id: Optional[str] = None,
        dataset_version_id: Optional[str] = None,
        expected_items: Optional[Union[int, Sequence[Mapping[str, Any]]]] = None,
        evaluator_metric_ids: Optional[Sequence[str]] = None,
        experiment_id: Optional[str] = None,
        model_config: Optional[Mapping[str, Any]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        create: Optional[bool] = None,
        batch_size: int = 100,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        dataset_id, run_id, dataset_version_id, experiment_id = map(
            _normalize_uuid_identifier, (dataset_id, run_id, dataset_version_id, experiment_id)
        )
        if not (1 <= batch_size <= 100):
            raise ValueError("batch_size must be between 1 and 100")
        rows = [dict(r) for r in as_list(items)]
        _reject_inline_scores(rows)
        explicit_run_id = (run_id or "").strip()
        should_create = (
            bool(create)
            if create is not None
            else (not explicit_run_id or dataset_version_id is not None or dataset_id is not None)
        )
        target_run_id = explicit_run_id or str(uuid.uuid4())
        target_exp_id = str(experiment_id or "").strip()
        created_app_url: str | None = None
        created_trace_url: str | None = None
        if should_create:
            if not dataset_version_id and not dataset_id:
                raise ValueError(
                    "dataset_version_id or dataset_id is required when creating a new experiment run."
                )
            planned_items = _build_external_expected_items(rows, expected_items)
            create_body: Dict[str, Any] = {
                "run_id": target_run_id,
                "expected_items": planned_items,
            }
            if dataset_version_id:
                create_body["dataset_version_id"] = dataset_version_id
            elif dataset_id:
                create_body["dataset_id"] = dataset_id
            if evaluator_metric_ids is not None:
                create_body["evaluator_metric_ids"] = _normalize_uuid_identifiers(evaluator_metric_ids)
            if experiment_id is not None:
                create_body["experiment_id"] = experiment_id
            if model_config is not None:
                create_body["model_config"] = dict(model_config)
            meta_out = dict(metadata or {})
            if name and "name" not in meta_out:
                meta_out["name"] = name
            if meta_out:
                create_body["metadata"] = meta_out
            try:
                created_raw = await self._t.raw(
                    "POST",
                    "/model-hub/experiment-runs/",
                    body=create_body,
                    unwrap=None,
                    options=options,
                )
            except Exception as exc:
                if dataset_version_id or not dataset_id or not _should_retry_with_live_snapshot(exc):
                    raise
                snapshot_ver_id = await self._create_live_row_snapshot(
                    dataset_id, planned_items, options=options
                )
                if not snapshot_ver_id:
                    raise
                retry_body = dict(create_body)
                retry_body.pop("dataset_id", None)
                retry_body["dataset_version_id"] = snapshot_ver_id
                created_raw = await self._t.raw(
                    "POST",
                    "/model-hub/experiment-runs/",
                    body=retry_body,
                    unwrap=None,
                    options=options,
                )
            created = _extract_result(created_raw)
            if isinstance(created, Mapping):
                target_run_id = str(
                    created.get("run_id") or created.get("id") or target_run_id
                ).strip()
                if created.get("experiment_id"):
                    target_exp_id = str(created["experiment_id"]).strip()
                if isinstance(created.get("app_url"), str) and created["app_url"].strip():
                    created_app_url = created["app_url"].strip()
                raw_turl = created.get("trace_url") or created.get("traces_url")
                if isinstance(raw_turl, str) and raw_turl.strip():
                    created_trace_url = raw_turl.strip()
        normalized_rows = [
            _normalize_external_run_result_item(target_run_id, row) for row in rows
        ]
        batch_count = 0
        for idx in range(0, len(normalized_rows), batch_size):
            batch = normalized_rows[idx : idx + batch_size]
            await self._t.raw(
                "POST",
                f"/model-hub/experiment-runs/{quote(target_run_id, safe='')}/results/",
                body={"items": batch},
                unwrap=None,
                options=options,
            )
            batch_count += 1
        out: Dict[str, Any] = {
            "run_id": target_run_id,
            "uploaded_count": len(normalized_rows),
            "batch_count": batch_count,
        }
        if target_exp_id:
            out["experiment_id"] = target_exp_id
        if created_app_url:
            out["app_url"] = created_app_url
        if created_trace_url:
            out["trace_url"] = created_trace_url
        uploaded_trace_ids = list(
            dict.fromkeys(
                str(r["trace_id"]).strip()
                for r in normalized_rows
                if r.get("trace_id") is not None and str(r["trace_id"]).strip()
            )
        )
        if uploaded_trace_ids:
            out["trace_ids"] = uploaded_trace_ids
        if wait:
            if target_exp_id:
                handle = await self.open(target_exp_id, options=options)
                await handle.wait(
                    timeout=timeout,
                    poll_interval=poll_interval,
                    options=options,
                    sleep_fn=sleep_fn,
                )
                out["status"] = handle.status
                out["experiment"] = handle.raw
            else:
                _validate_wait_args(timeout, poll_interval)
                deadline = time.monotonic() + timeout
                detail = await self.get_external_run(target_run_id, options=options)
                while not _is_terminal_status(_extract_status(detail)):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"Experiment run {target_run_id} did not finish within {timeout:g}s"
                        )
                    await sleep_fn(min(poll_interval, remaining))
                    detail = await self.get_external_run(target_run_id, options=options)
                out["status"] = _extract_status(detail)
                out["run"] = detail
        return out

    async def pairwise_judge(
        self,
        experiment_id: str,
        *,
        run_a: Optional[str] = None,
        run_b: Optional[str] = None,
        judge_version: Optional[str] = None,
        candidate_a: Optional[str] = None,
        candidate_b: Optional[str] = None,
        judge_template_id: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        body = _build_pairwise_judge_body(
            run_a=run_a,
            run_b=run_b,
            judge_version=judge_version,
            candidate_a=candidate_a,
            candidate_b=candidate_b,
            judge_template_id=judge_template_id,
            extra=extra,
        )
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/judges/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        out = dict(data) if isinstance(data, Mapping) else {"result": data}
        if wait:
            _validate_wait_args(timeout, poll_interval)
            job_id = str(out.get("job_id") or out.get("id") or "").strip()
            if job_id:
                deadline = time.monotonic() + timeout
                while not _is_terminal_status(_extract_status(out)):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Pairwise judge job {job_id} did not finish within {timeout}s")
                    await sleep_fn(min(poll_interval, max(0.0, deadline - time.monotonic())))
                    out = await self.get_pairwise_judge(experiment_id, job_id, options=options)
        return out

    async def list_pairwise_judges(
        self,
        experiment_id: str,
        *,
        run_a: str,
        run_b: str,
        offset: int = 0,
        limit: int = 50,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/judges/",
            query={"run_a": run_a, "run_b": run_b, "offset": offset, "limit": limit},
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def pairwise_preference(
        self,
        experiment_id: str,
        *,
        run_a: str,
        run_b: str,
        row_id: str,
        winner: str,
        note: str = "",
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/",
            body={
                "run_a": run_a,
                "run_b": run_b,
                "row_id": row_id,
                "winner": winner,
                "note": note,
            },
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def get_pairwise_judge(
        self,
        experiment_id: str,
        job_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/judges/{quote(job_id, safe='')}/",
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def cancel_pairwise_judge(
        self,
        experiment_id: str,
        job_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/judges/{quote(job_id, safe='')}/cancel/",
            body={},
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def pairwise_summary(
        self,
        experiment_id: str,
        *,
        run_a: Optional[str] = None,
        run_b: Optional[str] = None,
        judge_job: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        query: Dict[str, Any] = {}
        if run_a is not None:
            query["run_a"] = run_a
        if run_b is not None:
            query["run_b"] = run_b
        if judge_job is not None:
            query["judge_job"] = judge_job
        res = await self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/summary/",
            query=query or None,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def start_review(
        self,
        dataset_id: str,
        *,
        name: str,
        mode: str = "rubric",
        run_id: Optional[str] = None,
        example_ids: Optional[Sequence[str]] = None,
        row_ids: Optional[Sequence[str]] = None,
        label_ids: Optional[Sequence[str]] = None,
        instructions: Optional[str] = None,
        run_b_id: Optional[str] = None,
        blind: Optional[bool] = None,
        queue_id: Optional[str] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body = _build_review_body(
            name=name,
            mode=mode,
            run_id=run_id,
            example_ids=example_ids,
            row_ids=row_ids,
            label_ids=label_ids,
            instructions=instructions,
            run_b_id=run_b_id,
            blind=blind,
            queue_id=queue_id,
            extra=extra,
        )
        res = await self._t.raw(
            "POST",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/result-reviews/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def list_reviews(
        self,
        dataset_id: str,
        *,
        experiment_id: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> List[Dict[str, Any]]:
        del experiment_id  # ResultReviewView GET accepts zero query params.
        res = await self._t.raw(
            "GET",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/result-reviews/",
            unwrap=None,
            options=options,
        )
        return _extract_reviews_result(res)
__all__ = [
    "PromptSource",
    "AgentSource",
    "InlineMessagesSource",
    "EvalMetric",
    "HttpSource",
    "A2ASource",
    "McpToolSource",
    "VoiceSource",
    "HarnessSource",
    "ExperimentRun",
    "AsyncExperimentRun",
    "Experiments",
    "AsyncExperiments",
]
