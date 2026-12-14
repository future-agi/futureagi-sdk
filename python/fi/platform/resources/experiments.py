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
import time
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
from urllib.parse import quote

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
    """Inline prompt messages source (supports llm, tts, stt, and image experiments)."""

    messages: List[Dict[str, Any]]
    model: Union[str, Dict[str, Any]]
    name: Optional[str] = None
    model_params: Dict[str, Any] = field(default_factory=dict)
    configuration: Dict[str, Any] = field(default_factory=dict)
    output_format: str = "string"
    voice_input_column_id: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "messages": [dict(m) for m in self.messages],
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
        return payload


@dataclass(frozen=True)
class HttpSource:
    """Typed HTTP endpoint source (`target_type="http"`) for an experiment run (W3)."""

    url: str
    method: str = "POST"
    headers: Dict[str, str] = field(default_factory=dict)
    body_template: Optional[Any] = None
    output_path: Optional[str] = None
    streaming: bool = False
    audio: Optional[Dict[str, Any]] = None
    variable_mapping: Dict[str, Any] = field(default_factory=dict)
    name: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        http_cfg: Dict[str, Any] = {
            "url": self.url,
            "method": self.method.upper(),
            "headers": dict(self.headers),
            "streaming": self.streaming,
        }
        if self.body_template is not None:
            http_cfg["body_template"] = self.body_template
        if self.output_path is not None:
            http_cfg["output_path"] = self.output_path
        if self.audio is not None:
            http_cfg["audio"] = dict(self.audio)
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

    card_url: str
    card: Optional[Dict[str, Any]] = None
    skill_id: Optional[str] = None
    text_column: Optional[str] = None
    data_columns: Optional[Sequence[str]] = None
    context_column: Optional[str] = None
    auth: Optional[Dict[str, Any]] = None
    name: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        a2a_cfg: Dict[str, Any] = {"card_url": self.card_url}
        if self.card is not None:
            a2a_cfg["card"] = dict(self.card)
        if self.skill_id is not None:
            a2a_cfg["skill_id"] = self.skill_id
        if self.text_column is not None:
            a2a_cfg["text_column"] = self.text_column
        if self.data_columns is not None:
            a2a_cfg["data_columns"] = list(self.data_columns)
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

    server: str
    tool: str
    arguments: Dict[str, Any] = field(default_factory=dict)
    side_effects: str = "stubs"
    name: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "target_type": "mcp_tool",
            "mcp_tool": {
                "server": self.server,
                "tool": self.tool,
                "arguments": dict(self.arguments),
                "side_effects": self.side_effects,
            },
        }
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
        return dict(source)
    raise TypeError(f"Unsupported experiment source type: {type(source).__name__}")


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
        self.workflow_id: Optional[str] = fields.get("workflow_id")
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

    def download(
        self,
        *,
        file_path: Optional[Union[str, Path]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Union[bytes, Path]:
        return self._resource.download(
            self.experiment_id, file_path=file_path, options=options
        )

    def stop(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = self._resource.stop(self.experiment_id, options=options)
        self.status = "stopped"
        return res

    def cancel(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        """Alias for `stop()`."""
        return self.stop(options=options)

    def rerun(
        self, *, name: Optional[str] = None, options: Optional[RequestOptions] = None, **extra: Any
    ) -> Dict[str, Any]:
        return self._resource.rerun(
            self.experiment_id, name=name, options=options, **extra
        )

    def rerun_cells(
        self,
        *,
        source_ids: Optional[Sequence[str]] = None,
        cells: Optional[Mapping[str, Sequence[str]]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return self._resource.rerun_cells(
            self.experiment_id, source_ids=source_ids, cells=cells, options=options
        )

    def compare(
        self,
        *,
        compare_experiment_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        return self._resource.compare(
            self.experiment_id,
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
        evaluation_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return self._resource.run_evaluations(
            self.experiment_id, evaluation_ids=evaluation_ids, options=options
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
        self.workflow_id: Optional[str] = fields.get("workflow_id")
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

    async def download(
        self,
        *,
        file_path: Optional[Union[str, Path]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Union[bytes, Path]:
        return await self._resource.download(
            self.experiment_id, file_path=file_path, options=options
        )

    async def stop(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = await self._resource.stop(self.experiment_id, options=options)
        self.status = "stopped"
        return res

    async def cancel(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        """Alias for `stop()`."""
        return await self.stop(options=options)

    async def rerun(
        self, *, name: Optional[str] = None, options: Optional[RequestOptions] = None, **extra: Any
    ) -> Dict[str, Any]:
        return await self._resource.rerun(
            self.experiment_id, name=name, options=options, **extra
        )

    async def rerun_cells(
        self,
        *,
        source_ids: Optional[Sequence[str]] = None,
        cells: Optional[Mapping[str, Sequence[str]]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return await self._resource.rerun_cells(
            self.experiment_id, source_ids=source_ids, cells=cells, options=options
        )

    async def compare(
        self,
        *,
        compare_experiment_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        return await self._resource.compare(
            self.experiment_id,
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
        evaluation_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return await self._resource.run_evaluations(
            self.experiment_id, evaluation_ids=evaluation_ids, options=options
        )

def _build_create_body(
    *,
    name: str,
    dataset_id: str,
    sources: Sequence[ExperimentSource],
    evaluations: Sequence[ExperimentEvalInput],
    experiment_type: ExperimentType = "llm",
    column_id: Optional[str] = None,
    row_ids: Optional[Sequence[str]] = None,
    split_ids: Optional[Sequence[str]] = None,
    sample: Optional[Union[int, Dict[str, Any]]] = None,
    trials: Optional[int] = None,
    limits: Optional[Dict[str, Any]] = None,
    error_policy: Optional[Union[str, Dict[str, Any]]] = None,
    start_from_experiment_id: Optional[str] = None,
    dataset_version_id: Optional[str] = None,
) -> Dict[str, Any]:
    if not sources:
        raise ValueError("At least one experiment source is required.")
    if not evaluations:
        raise ValueError("At least one evaluation metric is required.")
    body: Dict[str, Any] = {
        "name": name,
        "dataset_id": dataset_id,
        "experiment_type": experiment_type,
        "prompt_config": [_serialize_source(s) for s in sources],
        "user_eval_metrics": [_serialize_eval(e) for e in evaluations],
    }
    if column_id is not None:
        body["column_id"] = column_id
    if row_ids is not None:
        body["row_ids"] = list(row_ids)
    if split_ids is not None:
        body["split_ids"] = list(split_ids)
    if sample is not None:
        body["sample"] = dict(sample) if isinstance(sample, Mapping) else sample
    if trials is not None:
        body["trials"] = trials
    if limits is not None:
        body["limits"] = dict(limits)
    if error_policy is not None:
        body["error_policy"] = (
            dict(error_policy) if isinstance(error_policy, Mapping) else error_policy
        )
    if start_from_experiment_id is not None:
        body["start_from_experiment_id"] = start_from_experiment_id
    if dataset_version_id is not None:
        body["dataset_version_id"] = dataset_version_id
    return body


def _encode_download_bytes(payload: Any) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode("utf-8")
    import json

    return json.dumps(payload, sort_keys=True).encode("utf-8")


class Experiments(ExperimentsResource):
    """`client.experiments`: generated `experiments.*` methods plus `ExperimentRun` workflows."""

    def run(
        self,
        *,
        name: str,
        dataset_id: str,
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput],
        experiment_type: ExperimentType = "llm",
        column_id: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        split_ids: Optional[Sequence[str]] = None,
        sample: Optional[Union[int, Dict[str, Any]]] = None,
        trials: Optional[int] = None,
        limits: Optional[Dict[str, Any]] = None,
        error_policy: Optional[Union[str, Dict[str, Any]]] = None,
        start_from_experiment_id: Optional[str] = None,
        dataset_version_id: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        on_poll: Optional[Callable[[ExperimentRun], None]] = None,
        options: Optional[RequestOptions] = None,
    ) -> ExperimentRun:
        """Start a V2 dataset experiment with typed sources and return an `ExperimentRun` handle."""
        body = _build_create_body(
            name=name,
            dataset_id=dataset_id,
            sources=sources,
            evaluations=evaluations,
            experiment_type=experiment_type,
            column_id=column_id,
            row_ids=row_ids,
            split_ids=split_ids,
            sample=sample,
            trials=trials,
            limits=limits,
            error_policy=error_policy,
            start_from_experiment_id=start_from_experiment_id,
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
        # Backward compatibility: if an older server returned a message string without ID,
        # resolve the experiment via the V2 list endpoint.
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
            query = {"page": page, "page_size": page_size}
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
        options: Optional[RequestOptions] = None,
    ) -> Union[bytes, Path]:
        res = self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/download/",
            unwrap=None,
            decode="bytes",
            options=options,
        )
        raw_bytes = _encode_download_bytes(res)
        if file_path is not None:
            target = Path(file_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw_bytes)
            return target
        return raw_bytes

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
            body={"experiment_ids": list(experiment_ids)},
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
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        return_handle: bool = False,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Any:
        body: Dict[str, Any] = {"experiment_id": experiment_id, **extra}
        if name is not None:
            body["name"] = name
        res = self._t.raw(
            "POST",
            "/model-hub/experiments/v2/re-run/",
            body=body,
            unwrap=None,
            options=options,
        )
        if wait or return_handle:
            fields = _parse_experiment_fields(res, fallback_name=name)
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
        cells: Optional[Mapping[str, Sequence[str]]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if source_ids is not None:
            body["source_ids"] = list(source_ids)
        if cells is not None:
            body["cells"] = {str(k): list(v) for k, v in cells.items()}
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
        compare_experiment_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {**extra}
        if compare_experiment_ids is not None:
            body["experiment_ids"] = list(compare_experiment_ids)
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
        evaluation_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if evaluation_ids is not None:
            body["evaluation_ids"] = list(evaluation_ids)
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

    def create_trace_run(
        self,
        dataset_id: str,
        *,
        name: Optional[str] = None,
        trace_ids: Optional[Sequence[str]] = None,
        evaluations: Sequence[ExperimentEvalInput] = (),
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Start a dataset trace-run experiment from existing traces (W6)."""
        body: Dict[str, Any] = dict(extra)
        if name is not None:
            body["name"] = name
        if trace_ids is not None:
            body["trace_ids"] = list(trace_ids)
        if evaluations:
            body["user_eval_metrics"] = [_serialize_eval(e) for e in evaluations]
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
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput] = (),
        row_id: Optional[str] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> ExperimentRun:
        """Run a quick test on a single dataset row (W11)."""
        body: Dict[str, Any] = {
            "prompt_config": [_serialize_source(s) for s in sources],
            **extra,
        }
        if evaluations:
            body["user_eval_metrics"] = [_serialize_eval(e) for e in evaluations]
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
        start_from_experiment_id: str,
        dataset_id: str,
        sources: Sequence[ExperimentSource],
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Preview unchanged rows that can be carried over from a prior experiment (W12)."""
        body: Dict[str, Any] = {
            "start_from_experiment_id": start_from_experiment_id,
            "dataset_id": dataset_id,
            "prompt_config": [_serialize_source(s) for s in sources],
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
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        return_handle: bool = False,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Any:
        """Append one or more variants to an existing experiment (E3)."""
        body: Dict[str, Any] = {
            "append_only": True,
            "prompt_config": [_serialize_source(s) for s in sources],
            **extra,
        }
        if evaluations:
            body["user_eval_metrics"] = [_serialize_eval(e) for e in evaluations]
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
        sources: Optional[Sequence[ExperimentSource]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> ExperimentRun:
        """Create a child iteration run under an existing experiment (E4)."""
        body: Dict[str, Any] = dict(extra)
        if sources is not None:
            body["prompt_config"] = [_serialize_source(s) for s in sources]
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
        """Send a run-control action (stop/pause/resume) to an R4 run (E5)."""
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
        weekday: Optional[Union[int, str]] = None,
        timezone: str = "UTC",
        threshold: Optional[float] = None,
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
            body["weekday"] = weekday
        if threshold is not None:
            body["threshold"] = threshold
        if notification_emails is not None:
            body["notification_emails"] = list(notification_emails)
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
        """Record outputs/judgements onto an experiment run (E8)."""
        body: Dict[str, Any] = dict(payload)
        if items is not None:
            body["items"] = [dict(i) for i in items]
        if outputs is not None:
            body["outputs"] = [dict(o) for o in outputs]
        if scores is not None:
            body["scores"] = [dict(s) for s in scores]
        if judgements is not None:
            body["judgements"] = [dict(j) for j in judgements]
        if status is not None:
            body["status"] = status
        if metadata is not None:
            body["metadata"] = dict(metadata)
        res = self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/runs/{quote(run_id, safe='')}/record/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    def upload_results(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        dataset_id: Optional[str] = None,
        name: Optional[str] = None,
        run_id: Optional[str] = None,
        dataset_version_id: Optional[str] = None,
        expected_items: Optional[int] = None,
        batch_size: int = 100,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """Upload per-row experiment run results with automatic <=100 row batching."""
        if not (1 <= batch_size <= 100):
            raise ValueError("batch_size must be between 1 and 100")
        rows = [dict(r) for r in items]
        target_run_id = (run_id or "").strip()
        target_exp_id = ""
        if not target_run_id:
            if not dataset_id or not name:
                raise ValueError("dataset_id and name are required when run_id is not provided")
            create_body: Dict[str, Any] = {
                "dataset_id": dataset_id,
                "name": name,
                "expected_items": len(rows) if expected_items is None else int(expected_items),
            }
            if dataset_version_id is not None:
                create_body["dataset_version_id"] = dataset_version_id
            created_raw = self._t.raw(
                "POST",
                "/model-hub/experiment-runs/",
                body=create_body,
                unwrap=None,
                options=options,
            )
            created = _extract_result(created_raw)
            if isinstance(created, Mapping):
                target_run_id = str(created.get("run_id") or created.get("id") or "").strip()
                target_exp_id = str(created.get("experiment_id") or created.get("id") or "").strip()
            if not target_run_id:
                raise ValueError("Server created experiment run without returning run_id")
        batch_count = 0
        for idx in range(0, len(rows), batch_size):
            batch = rows[idx : idx + batch_size]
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
            "uploaded_count": len(rows),
            "batch_count": batch_count,
        }
        if target_exp_id:
            out["experiment_id"] = target_exp_id
        if wait:
            handle = self.open(target_exp_id or target_run_id, options=options)
            handle.wait(timeout=timeout, poll_interval=poll_interval, options=options, sleep_fn=sleep_fn)
            out["status"] = handle.status
            out["experiment"] = handle.raw
        return out

    def pairwise_judge(
        self,
        experiment_id: str,
        *,
        candidate_a: Optional[str] = None,
        candidate_b: Optional[str] = None,
        judge_template_id: Optional[str] = None,
        model: Optional[str] = None,
        criteria: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Start a pairwise judge job comparing two candidates on an experiment."""
        body: Dict[str, Any] = dict(extra)
        if candidate_a is not None:
            body["candidate_a"] = candidate_a
        if candidate_b is not None:
            body["candidate_b"] = candidate_b
        if judge_template_id is not None:
            body["judge_template_id"] = judge_template_id
        if model is not None:
            body["model"] = model
        if criteria is not None:
            body["criteria"] = criteria
        if row_ids is not None:
            body["row_ids"] = list(row_ids)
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
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/summary/",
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
        experiment_id: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        reviewer_ids: Optional[Sequence[str]] = None,
        instructions: Optional[str] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Create a dataset/experiment result review session."""
        body: Dict[str, Any] = {"name": name, **extra}
        if experiment_id is not None:
            body["experiment_id"] = experiment_id
        if row_ids is not None:
            body["row_ids"] = list(row_ids)
        if reviewer_ids is not None:
            body["reviewer_ids"] = list(reviewer_ids)
        if instructions is not None:
            body["instructions"] = instructions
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
        """List result reviews for a dataset (optionally filtered by experiment_id)."""
        query: Dict[str, Any] = {}
        if experiment_id is not None:
            query["experiment_id"] = experiment_id
        res = self._t.raw(
            "GET",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/result-reviews/",
            query=query or None,
            unwrap=None,
            options=options,
        )
        return _extract_list_items(_extract_result(res))

class AsyncExperiments(AsyncExperimentsResource):
    """`client.experiments` for `AsyncClient`: async `ExperimentRun` workflows."""

    async def run(
        self,
        *,
        name: str,
        dataset_id: str,
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput],
        experiment_type: ExperimentType = "llm",
        column_id: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        split_ids: Optional[Sequence[str]] = None,
        sample: Optional[Union[int, Dict[str, Any]]] = None,
        trials: Optional[int] = None,
        limits: Optional[Dict[str, Any]] = None,
        error_policy: Optional[Union[str, Dict[str, Any]]] = None,
        start_from_experiment_id: Optional[str] = None,
        dataset_version_id: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        on_poll: Optional[Callable[[AsyncExperimentRun], None]] = None,
        options: Optional[RequestOptions] = None,
    ) -> AsyncExperimentRun:
        body = _build_create_body(
            name=name,
            dataset_id=dataset_id,
            sources=sources,
            evaluations=evaluations,
            experiment_type=experiment_type,
            column_id=column_id,
            row_ids=row_ids,
            split_ids=split_ids,
            sample=sample,
            trials=trials,
            limits=limits,
            error_policy=error_policy,
            start_from_experiment_id=start_from_experiment_id,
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
            query = {"page": page, "page_size": page_size}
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
        options: Optional[RequestOptions] = None,
    ) -> Union[bytes, Path]:
        res = await self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/download/",
            unwrap=None,
            decode="bytes",
            options=options,
        )
        raw_bytes = _encode_download_bytes(res)
        if file_path is not None:
            target = Path(file_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw_bytes)
            return target
        return raw_bytes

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
            body={"experiment_ids": list(experiment_ids)},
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
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        return_handle: bool = False,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Any:
        body: Dict[str, Any] = {"experiment_id": experiment_id, **extra}
        if name is not None:
            body["name"] = name
        res = await self._t.raw(
            "POST",
            "/model-hub/experiments/v2/re-run/",
            body=body,
            unwrap=None,
            options=options,
        )
        if wait or return_handle:
            fields = _parse_experiment_fields(res, fallback_name=name)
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
        cells: Optional[Mapping[str, Sequence[str]]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if source_ids is not None:
            body["source_ids"] = list(source_ids)
        if cells is not None:
            body["cells"] = {str(k): list(v) for k, v in cells.items()}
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
        compare_experiment_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {**extra}
        if compare_experiment_ids is not None:
            body["experiment_ids"] = list(compare_experiment_ids)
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
        evaluation_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if evaluation_ids is not None:
            body["evaluation_ids"] = list(evaluation_ids)
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/{quote(experiment_id, safe='')}/run-evaluations/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}

    async def create_trace_run(
        self,
        dataset_id: str,
        *,
        name: Optional[str] = None,
        trace_ids: Optional[Sequence[str]] = None,
        evaluations: Sequence[ExperimentEvalInput] = (),
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = dict(extra)
        if name is not None:
            body["name"] = name
        if trace_ids is not None:
            body["trace_ids"] = list(trace_ids)
        if evaluations:
            body["user_eval_metrics"] = [_serialize_eval(e) for e in evaluations]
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
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput] = (),
        row_id: Optional[str] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> AsyncExperimentRun:
        body: Dict[str, Any] = {
            "prompt_config": [_serialize_source(s) for s in sources],
            **extra,
        }
        if evaluations:
            body["user_eval_metrics"] = [_serialize_eval(e) for e in evaluations]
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
        start_from_experiment_id: str,
        dataset_id: str,
        sources: Sequence[ExperimentSource],
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "start_from_experiment_id": start_from_experiment_id,
            "dataset_id": dataset_id,
            "prompt_config": [_serialize_source(s) for s in sources],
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
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        return_handle: bool = False,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Any:
        body: Dict[str, Any] = {
            "append_only": True,
            "prompt_config": [_serialize_source(s) for s in sources],
            **extra,
        }
        if evaluations:
            body["user_eval_metrics"] = [_serialize_eval(e) for e in evaluations]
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
        sources: Optional[Sequence[ExperimentSource]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> AsyncExperimentRun:
        body: Dict[str, Any] = dict(extra)
        if sources is not None:
            body["prompt_config"] = [_serialize_source(s) for s in sources]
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
        weekday: Optional[Union[int, str]] = None,
        timezone: str = "UTC",
        threshold: Optional[float] = None,
        notification_emails: Optional[Sequence[str]] = None,
        webhook_url: Optional[str] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"frequency": frequency, "timezone": timezone, **extra}
        if time is not None:
            body["time"] = time
        if weekday is not None:
            body["weekday"] = weekday
        if threshold is not None:
            body["threshold"] = threshold
        if notification_emails is not None:
            body["notification_emails"] = list(notification_emails)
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
        body: Dict[str, Any] = dict(payload)
        if items is not None:
            body["items"] = [dict(i) for i in items]
        if outputs is not None:
            body["outputs"] = [dict(o) for o in outputs]
        if scores is not None:
            body["scores"] = [dict(s) for s in scores]
        if judgements is not None:
            body["judgements"] = [dict(j) for j in judgements]
        if status is not None:
            body["status"] = status
        if metadata is not None:
            body["metadata"] = dict(metadata)
        res = await self._t.raw(
            "POST",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/runs/{quote(run_id, safe='')}/record/",
            body=body,
            unwrap=None,
            options=options,
        )
        data = _extract_result(res)
        return dict(data) if isinstance(data, Mapping) else {"result": data}



    async def upload_results(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        dataset_id: Optional[str] = None,
        name: Optional[str] = None,
        run_id: Optional[str] = None,
        dataset_version_id: Optional[str] = None,
        expected_items: Optional[int] = None,
        batch_size: int = 100,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        """Upload per-row experiment run results with automatic <=100 row batching."""
        if not (1 <= batch_size <= 100):
            raise ValueError("batch_size must be between 1 and 100")
        rows = [dict(r) for r in items]
        target_run_id = (run_id or "").strip()
        target_exp_id = ""
        if not target_run_id:
            if not dataset_id or not name:
                raise ValueError("dataset_id and name are required when run_id is not provided")
            create_body: Dict[str, Any] = {
                "dataset_id": dataset_id,
                "name": name,
                "expected_items": len(rows) if expected_items is None else int(expected_items),
            }
            if dataset_version_id is not None:
                create_body["dataset_version_id"] = dataset_version_id
            created_raw = await self._t.raw(
                "POST",
                "/model-hub/experiment-runs/",
                body=create_body,
                unwrap=None,
                options=options,
            )
            created = _extract_result(created_raw)
            if isinstance(created, Mapping):
                target_run_id = str(created.get("run_id") or created.get("id") or "").strip()
                target_exp_id = str(created.get("experiment_id") or created.get("id") or "").strip()
            if not target_run_id:
                raise ValueError("Server created experiment run without returning run_id")
        batch_count = 0
        for idx in range(0, len(rows), batch_size):
            batch = rows[idx : idx + batch_size]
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
            "uploaded_count": len(rows),
            "batch_count": batch_count,
        }
        if target_exp_id:
            out["experiment_id"] = target_exp_id
        if wait:
            handle = await self.open(target_exp_id or target_run_id, options=options)
            await handle.wait(timeout=timeout, poll_interval=poll_interval, options=options, sleep_fn=sleep_fn)
            out["status"] = handle.status
            out["experiment"] = handle.raw
        return out

    async def pairwise_judge(
        self,
        experiment_id: str,
        *,
        candidate_a: Optional[str] = None,
        candidate_b: Optional[str] = None,
        judge_template_id: Optional[str] = None,
        model: Optional[str] = None,
        criteria: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = dict(extra)
        if candidate_a is not None:
            body["candidate_a"] = candidate_a
        if candidate_b is not None:
            body["candidate_b"] = candidate_b
        if judge_template_id is not None:
            body["judge_template_id"] = judge_template_id
        if model is not None:
            body["model"] = model
        if criteria is not None:
            body["criteria"] = criteria
        if row_ids is not None:
            body["row_ids"] = list(row_ids)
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
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = await self._t.raw(
            "GET",
            f"/model-hub/experiments/v2/{quote(experiment_id, safe='')}/pairwise/summary/",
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
        experiment_id: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        reviewer_ids: Optional[Sequence[str]] = None,
        instructions: Optional[str] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name, **extra}
        if experiment_id is not None:
            body["experiment_id"] = experiment_id
        if row_ids is not None:
            body["row_ids"] = list(row_ids)
        if reviewer_ids is not None:
            body["reviewer_ids"] = list(reviewer_ids)
        if instructions is not None:
            body["instructions"] = instructions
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
        query: Dict[str, Any] = {}
        if experiment_id is not None:
            query["experiment_id"] = experiment_id
        res = await self._t.raw(
            "GET",
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/result-reviews/",
            query=query or None,
            unwrap=None,
            options=options,
        )
        return _extract_list_items(_extract_result(res))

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
