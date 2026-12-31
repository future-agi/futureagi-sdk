"""Hand-written additions to `client.evals`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
regeneration. The generated methods live in `fi.platform.resources.base`.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
import warnings
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)
from urllib.parse import quote

from fi.utils._eval_inputs import (
    EvalInputs,
    code_inputs,
    declared_inputs,
    gets_whole_row,
    given_params,
    quoted,
    running_version,
    version_inputs,
)

from .._errors import APIError
from .._transport import NOT_GIVEN, NotGiven, RequestOptions
from .base import (
    AsyncDatasetsResource,
    AsyncEvalsResource,
    AsyncProjectsResource,
    AsyncTracesResource,
    DatasetsResource,
    EvalsResource,
    ProjectsResource,
    TracesResource,
)

TraceScoreStatus = Literal["completed", "pending", "failed"]

DEFAULT_TIMEOUT_S = 120.0
DEFAULT_POLL_INTERVAL_S = 2.0
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)
_OUTPUT_KEYS = frozenset({"text", "output", "response", "answer", "actual_output"})
_INPUT_KEYS = frozenset({"input", "query", "question", "prompt"})
_READBACK_LAG = frozenset({400, 404, 503})
_BUSY_ROW = frozenset({"pending", "running"})
_DATE_MARGIN = timedelta(seconds=60)
_PROJECT_PAGE_SIZE = 100
_PROJECT_PAGES = 50


class ScoreTracesError(ValueError):
    """`score_traces` refused its arguments or could not resolve a project, template, or trace."""


class EvalRunError(ValueError):
    """`client.evals.run` refused its arguments or could not resolve a dataset or eval template."""


@dataclass(frozen=True)
class EvalRowScore:
    """Per-row evaluation results returned by `client.evals.run`."""

    row_id: str
    row_index: int
    scores: Dict[str, Optional[float]]
    results: Dict[str, Any]
    passed: Dict[str, Optional[bool]]
    errors: Dict[str, Optional[str]]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "row_id": self.row_id,
            "row_index": self.row_index,
            "scores": dict(self.scores),
            "results": dict(self.results),
            "passed": dict(self.passed),
            "errors": dict(self.errors),
        }


@dataclass(frozen=True)
class EvalRunSummary:
    """Pass/fail aggregate summary across all rows of a dataset eval run."""

    total_rows: int
    passed: int
    failed: int
    pending: int
    pass_rate: float
    per_eval: Dict[str, Dict[str, Any]]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_rows": self.total_rows,
            "passed": self.passed,
            "failed": self.failed,
            "pending": self.pending,
            "pass_rate": self.pass_rate,
            "per_eval": {k: dict(v) for k, v in self.per_eval.items()},
        }


@dataclass(frozen=True)
class EvalRunResult:
    """Result returned by `client.evals.run` over a dataset."""

    dataset_id: str
    dataset_name: Optional[str]
    eval_names: List[str]
    user_eval_ids: List[str]
    status: TraceScoreStatus
    rows: List[EvalRowScore]
    summary: EvalRunSummary
    # Why there are no rows: the run failed, or it had not ended when the time was over.
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "dataset_name": self.dataset_name,
            "eval_names": list(self.eval_names),
            "user_eval_ids": list(self.user_eval_ids),
            "status": self.status,
            "rows": [r.to_dict() for r in self.rows],
            "summary": self.summary.to_dict(),
            "error": self.error,
        }


@dataclass(frozen=True)
class TraceScore:
    """One trace's result for the eval `score_traces` ran."""

    trace_id: str
    span_id: Optional[str]
    eval_name: str
    config_id: str
    task_id: str
    status: TraceScoreStatus
    result: Any
    score: Optional[float]
    passed: Optional[bool]
    error: Optional[str]


def _non_empty(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _trace_uuid(trace_id: Any) -> str:
    if isinstance(trace_id, str) and _UUID_RE.match(trace_id):
        return trace_id.lower()
    if isinstance(trace_id, str) and _HEX32_RE.match(trace_id):
        h = trace_id.lower()
        return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"
    raise ScoreTracesError(
        f"trace id {trace_id!r} is not a trace id: pass 32 hex characters or a UUID"
    )


def _check_timing(timeout_s: Optional[float], poll_interval_s: Optional[float]) -> None:
    for name, value in (("timeout_s", timeout_s), ("poll_interval_s", poll_interval_s)):
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ScoreTracesError(f"{name} must be a positive number of seconds")


def _check_params(
    trace_ids: Sequence[str],
    eval_template: str,
    project: str,
    mapping: Optional[Mapping[str, str]],
    config: Optional[Mapping[str, Any]],
    model: Union[str, None, NotGiven],
    config_name: Optional[str],
    timeout_s: Optional[float],
    poll_interval_s: Optional[float],
) -> List[str]:
    if isinstance(trace_ids, (str, bytes)) or not isinstance(trace_ids, Sequence) or len(trace_ids) == 0:
        raise ScoreTracesError("trace_ids must list at least one trace id")
    deduped: List[str] = []
    seen = set()
    for tid in trace_ids:
        u = _trace_uuid(tid)
        if u not in seen:
            seen.add(u)
            deduped.append(u)
    if not _non_empty(eval_template):
        raise ScoreTracesError("eval_template must be an eval template name")
    if not _non_empty(project):
        raise ScoreTracesError("project must be a project id or name")
    if mapping is not None:
        if not isinstance(mapping, Mapping):
            raise ScoreTracesError("mapping must be a dict of template input -> span field path")
        for key, path in mapping.items():
            if not _non_empty(path):
                raise ScoreTracesError(
                    f'mapping[{key!r}] must be a span field path string, e.g. "output.value"; leave out inputs you do not map'
                )
    if config is not None and not isinstance(config, Mapping):
        raise ScoreTracesError("config must be a dict")
    if model is not NOT_GIVEN and model is not None and not isinstance(model, str):
        raise ScoreTracesError("model must be a model name or None")
    if config_name is not None and not _non_empty(config_name):
        raise ScoreTracesError("config_name must be a config name")
    _check_timing(timeout_s, poll_interval_s)
    return deduped


def _default_mapping(template_name: str, required_keys: Iterable[Any]) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    unknown: List[str] = []
    for key in required_keys or ():
        if not isinstance(key, str) or key == "":
            continue
        if key in _OUTPUT_KEYS:
            mapping[key] = "output.value"
        elif key in _INPUT_KEYS:
            mapping[key] = "input.value"
        else:
            unknown.append(key)
    if unknown:
        raise ScoreTracesError(
            f'eval template "{template_name}" needs inputs {", ".join(unknown)}; '
            f'pass mapping, e.g. {{{unknown[0]!r}: "output.value"}}'
        )
    return mapping


def _trace_mapping(evals, name, template_id, mapping, config, options):
    """The mapping to score spans with, a warning about inputs that may be missing from it (or None), and the settings
    that need a value in the scoring config."""
    template = yield evals.templates.get(template_id, options=options)
    inputs = yield from _template_inputs(evals, None, template, options)
    if inputs is None:
        return dict(mapping or {}), None, ()
    if mapping is None and declared_inputs(template) is not None:
        return _default_mapping(name, inputs.names), None, ()
    complete, warning = _span_mapping(name, template, inputs, mapping, config)
    return complete, warning, tuple(inputs.settings_without(complete, (config or {}).get("params") or {}))


def _span_mapping(name, template, inputs, mapping, config):
    given = given_params(config)
    notes: List[str] = []
    if mapping is None:
        known = [key for key in inputs.names if key not in given and (key in _OUTPUT_KEYS or key in _INPUT_KEYS)]
        complete = _default_mapping(name, known)
    else:
        left_out = _not_taken(inputs, mapping)
        complete = {key: value for key, value in mapping.items() if key not in left_out}
        if left_out:
            notes.append(_not_sent(name, left_out))
    if gets_whole_row(template.config, config):
        return complete, " ".join(notes) or None

    missing = [key for key in inputs.names if key not in {*complete, *given, *inputs.optional}]
    certain = [key for key in missing if key in inputs.required]
    if certain:
        raise ScoreTracesError(
            f'eval template "{name}" needs a value for {quoted(certain)}; '
            f'add it to mapping, e.g. {{{certain[0]!r}: "output.value"}}'
        )
    if mapping is None and inputs.any_name and not inputs.names and not given:
        return complete, _unknown_inputs(name)
    # With a mapping, an input that has a default was left out on purpose.
    doubtful = [key for key in missing if mapping is None or key in inputs.unsure]
    if doubtful:
        notes.append(_doubtful_inputs(name, doubtful))
    if mapping is None:
        by_name = [key for key in _open_settings(inputs, complete, config)
                   if isinstance(inputs.settings[key], str) and (key in _OUTPUT_KEYS or key in _INPUT_KEYS)]
        if by_name:
            complete.update(_default_mapping(name, by_name))
            notes.append(_named_like_settings(name, by_name, True, "value in the span"))
    return complete, " ".join(notes) or None


def _unknown_inputs(name: str) -> str:
    return (
        f"The inputs of eval template {name!r} cannot be read from its code, so it runs without any value. "
        "Pass mapping, or mapping={} if it needs none."
    )


def _doubtful_inputs(name: str, keys: Iterable[str]) -> str:
    return f"Eval template {name!r} runs without a value for {quoted(keys)}. Add it to mapping if the score needs it."


def _named_like_settings(name: str, keys: Iterable[str], used: bool, source: str = "column of the dataset") -> str:
    what = f"Eval template {name!r} has a default for {quoted(keys)}, and there is a {source} for it. "
    if used:
        return what + 'That value is used. Pass mapping to choose the inputs, or config={"params": {...}} to set a value.'
    return what + "It is not in the mapping, so the default is used. Add it to mapping to use the column, as text."


def _settings_as_none(name: str, keys: Iterable[str]) -> str:
    return (
        f"The code of eval template {name!r} runs with None for {quoted(keys)}, because the platform has no value for it. "
        "Add it to mapping, or make a new version of the evaluator."
    )


def _same_mapping(stored: Any, wanted: Mapping[str, str]) -> bool:
    have = stored if isinstance(stored, Mapping) else {}
    return len(have) == len(wanted) and all(have.get(k) == v for k, v in wanted.items())


def _same_config(stored: Any, wanted: Mapping[str, Any]) -> bool:
    have = stored if isinstance(stored, Mapping) else {}
    return all(
        json.dumps(have.get(k), sort_keys=True) == json.dumps(v, sort_keys=True)
        for k, v in wanted.items()
    )


def _as_dict(obj: Any) -> Dict[str, Any]:
    if isinstance(obj, Mapping):
        return dict(obj)
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        return dump()
    return {}


def _span_of(node: Any) -> Dict[str, Any]:
    d = _as_dict(node)
    obs = d.get("observation_span")
    return dict(obs) if isinstance(obs, Mapping) else {}


def _root_span(detail: Any) -> Optional[Dict[str, Any]]:
    d = _as_dict(detail)
    raw = d.get("observation_spans") or []
    spans = [_span_of(n) for n in raw]
    spans = [s for s in spans if _non_empty(s.get("id"))]
    for s in spans:
        if not s.get("parent_span_id"):
            return s
    return spans[0] if spans else None


def _find_node(nodes: Any, span_id: str) -> Optional[Dict[str, Any]]:
    if not isinstance(nodes, list):
        return None
    for node in nodes:
        d = _as_dict(node)
        if not d:
            continue
        if _span_of(d).get("id") == span_id:
            return d
        child = _find_node(d.get("children"), span_id)
        if child is not None:
            return child
    return None


def _parse_instant(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    iso = value.strip().replace(" ", "T")
    if iso.endswith("Z") or iso.endswith("z"):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _date_range(start_times: Sequence[Any]) -> Optional[List[str]]:
    parsed = [_parse_instant(t) for t in start_times]
    if not parsed or any(dt is None for dt in parsed):
        return None
    earliest = min(dt for dt in parsed if dt is not None) - _DATE_MARGIN
    latest = max(dt for dt in parsed if dt is not None) + _DATE_MARGIN
    return [
        earliest.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        latest.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    ]


def _verdict(result: Any) -> Optional[bool]:
    if isinstance(result, bool):
        return result
    if not isinstance(result, str):
        return None
    word = result.strip().lower()
    if word in ("pass", "passed"):
        return True
    if word in ("fail", "failed"):
        return False
    return None


def _config_rows(detail: Any, span_id: str, config_id: str) -> List[Dict[str, Any]]:
    d = _as_dict(detail)
    node = _find_node(d.get("observation_spans"), span_id)
    rows = node.get("eval_scores") if isinstance(node, Mapping) else None
    if not isinstance(rows, list):
        return []
    out: List[Dict[str, Any]] = []
    for row in rows:
        rd = _as_dict(row)
        if rd.get("eval_config_id") == config_id or rd.get("custom_eval_config_id") == config_id:
            out.append(rd)
    return out


def _row_key(row: Mapping[str, Any]) -> str:
    return json.dumps(
        [
            row.get("status"),
            row.get("result"),
            row.get("score"),
            row.get("explanation"),
            row.get("error"),
            row.get("skipped"),
            row.get("skipped_reason"),
        ],
        sort_keys=True,
    )


def _new_rows(rows: Sequence[Dict[str, Any]], before: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    earlier = Counter(_row_key(r) for r in before)
    out: List[Dict[str, Any]] = []
    for row in rows:
        k = _row_key(row)
        if earlier[k] > 0:
            earlier[k] -= 1
        else:
            out.append(row)
    return out


def _from_row(base: TraceScore, row: Optional[Mapping[str, Any]]) -> TraceScore:
    if not row:
        return base
    eval_name = row["eval_name"] if _non_empty(row.get("eval_name")) else base.eval_name
    status_str = str(row.get("status") or "")
    if status_str in _BUSY_ROW:
        return TraceScore(
            trace_id=base.trace_id,
            span_id=base.span_id,
            eval_name=eval_name,
            config_id=base.config_id,
            task_id=base.task_id,
            status="pending",
            result=None,
            score=None,
            passed=None,
            error=None,
        )
    if row.get("error") is True or status_str == "errored":
        err = row["explanation"] if _non_empty(row.get("explanation")) else "evaluation errored"
        return TraceScore(
            trace_id=base.trace_id,
            span_id=base.span_id,
            eval_name=eval_name,
            config_id=base.config_id,
            task_id=base.task_id,
            status="failed",
            result=None,
            score=None,
            passed=None,
            error=err,
        )
    if row.get("skipped") is True or status_str == "skipped":
        reason = f"skipped: {row['skipped_reason']}" if _non_empty(row.get("skipped_reason")) else "skipped"
        return TraceScore(
            trace_id=base.trace_id,
            span_id=base.span_id,
            eval_name=eval_name,
            config_id=base.config_id,
            task_id=base.task_id,
            status="failed",
            result=None,
            score=None,
            passed=None,
            error=reason,
        )
    result = row.get("result")
    raw_score = row.get("score")
    score = float(raw_score) if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool) else None
    return TraceScore(
        trace_id=base.trace_id,
        span_id=base.span_id,
        eval_name=eval_name,
        config_id=base.config_id,
        task_id=base.task_id,
        status="completed",
        result=result,
        score=score,
        passed=_verdict(result),
        error=None,
    )


def _merge_extra_query(options: Optional[RequestOptions], extra: Dict[str, Any]) -> RequestOptions:
    base_extra = dict(options.extra_query) if options and options.extra_query else {}
    base_extra.update(extra)
    if options is None:
        return RequestOptions(extra_query=base_extra)
    return RequestOptions(
        timeout=options.timeout,
        max_retries=options.max_retries,
        extra_headers=options.extra_headers,
        extra_query=base_extra,
        resolution_id=options.resolution_id,
    )


@dataclass
class _ConfigWant:
    project_id: str
    template_id: str
    name: str
    mapping: Dict[str, str]
    config: Optional[Dict[str, Any]]
    model: Union[str, None, NotGiven]
    # The settings of the code that this call gives no value. The server fills in their defaults in a new config.
    settings: Tuple[str, ...] = ()

    def warn_about(self, found: Mapping[str, Any]) -> None:
        """Say that the evaluator got a setting after the config ``found`` was made: its code gets None for it."""
        without = [key for key in self.settings if key not in (_as_dict(found.get("config")).get("params") or {})]
        if without:
            warnings.warn(
                f"The code of the evaluator runs with None for {quoted(without)}: config {self.name!r} was made before the "
                "evaluator had it. Pass config_name to make another config.", UserWarning, stacklevel=4)


class ScoreTracesTask:
    """Handle returned by `client.evals.score_traces(..., wait=False)`."""

    def __init__(
        self,
        *,
        evals: "Evals",
        traces: TracesResource,
        task_id: str,
        config_id: str,
        template_id: str,
        project_id: str,
        eval_name: str,
        trace_ids: List[str],
        span_ids: List[str],
        before: List[List[Dict[str, Any]]],
        default_timeout_s: float,
        default_poll_interval_s: float,
    ) -> None:
        self._evals = evals
        self._traces = traces
        self.task_id = task_id
        self.config_id = config_id
        self.template_id = template_id
        self.project_id = project_id
        self.eval_name = eval_name
        self.trace_ids = list(trace_ids)
        self.span_ids = list(span_ids)
        self._before = before
        self._default_timeout_s = default_timeout_s
        self._default_poll_interval_s = default_poll_interval_s

    def _read_trace(self, index: int, options: Optional[RequestOptions]) -> TraceScore:
        trace_id = self.trace_ids[index]
        span_id = self.span_ids[index]
        base = TraceScore(
            trace_id=trace_id,
            span_id=span_id,
            eval_name=self.eval_name,
            config_id=self.config_id,
            task_id=self.task_id,
            status="pending",
            result=None,
            score=None,
            passed=None,
            error=None,
        )
        try:
            detail = self._traces.get(trace_id, project_id=self.project_id, options=options)
        except APIError as exc:
            if exc.status_code in _READBACK_LAG:
                return base
            raise
        mine = _new_rows(_config_rows(detail, span_id, self.config_id), self._before[index])
        settled = next((r for r in mine if str(r.get("status") or "") not in _BUSY_ROW), None)
        return _from_row(base, settled if settled is not None else (mine[0] if mine else None))

    def results(self, *, options: Optional[RequestOptions] = None) -> List[TraceScore]:
        scores = [self._read_trace(i, options) for i in range(len(self.trace_ids))]
        if any(s.status == "pending" for s in scores):
            task = self._evals.tasks.get(self.task_id, options=options)
            if _as_dict(task).get("status") == "failed":
                return [
                    TraceScore(
                        trace_id=s.trace_id,
                        span_id=s.span_id,
                        eval_name=s.eval_name,
                        config_id=s.config_id,
                        task_id=s.task_id,
                        status="failed",
                        result=None,
                        score=None,
                        passed=None,
                        error="eval task failed",
                    )
                    if s.status == "pending"
                    else s
                    for s in scores
                ]
        return scores

    def wait(
        self,
        *,
        timeout_s: Optional[float] = None,
        poll_interval_s: Optional[float] = None,
        options: Optional[RequestOptions] = None,
    ) -> List[TraceScore]:
        _check_timing(timeout_s, poll_interval_s)
        budget = self._default_timeout_s if timeout_s is None else float(timeout_s)
        interval = self._default_poll_interval_s if poll_interval_s is None else float(poll_interval_s)
        deadline = time.monotonic() + budget
        while True:
            scores = self.results(options=options)
            if not any(s.status == "pending" for s in scores) or time.monotonic() + interval > deadline:
                return scores
            time.sleep(interval)


class AsyncScoreTracesTask:
    """Async handle returned by `await client.evals.score_traces(..., wait=False)`."""

    def __init__(
        self,
        *,
        evals: "AsyncEvals",
        traces: AsyncTracesResource,
        task_id: str,
        config_id: str,
        template_id: str,
        project_id: str,
        eval_name: str,
        trace_ids: List[str],
        span_ids: List[str],
        before: List[List[Dict[str, Any]]],
        default_timeout_s: float,
        default_poll_interval_s: float,
    ) -> None:
        self._evals = evals
        self._traces = traces
        self.task_id = task_id
        self.config_id = config_id
        self.template_id = template_id
        self.project_id = project_id
        self.eval_name = eval_name
        self.trace_ids = list(trace_ids)
        self.span_ids = list(span_ids)
        self._before = before
        self._default_timeout_s = default_timeout_s
        self._default_poll_interval_s = default_poll_interval_s

    async def _read_trace(self, index: int, options: Optional[RequestOptions]) -> TraceScore:
        trace_id = self.trace_ids[index]
        span_id = self.span_ids[index]
        base = TraceScore(
            trace_id=trace_id,
            span_id=span_id,
            eval_name=self.eval_name,
            config_id=self.config_id,
            task_id=self.task_id,
            status="pending",
            result=None,
            score=None,
            passed=None,
            error=None,
        )
        try:
            detail = await self._traces.get(trace_id, project_id=self.project_id, options=options)
        except APIError as exc:
            if exc.status_code in _READBACK_LAG:
                return base
            raise
        mine = _new_rows(_config_rows(detail, span_id, self.config_id), self._before[index])
        settled = next((r for r in mine if str(r.get("status") or "") not in _BUSY_ROW), None)
        return _from_row(base, settled if settled is not None else (mine[0] if mine else None))

    async def results(self, *, options: Optional[RequestOptions] = None) -> List[TraceScore]:
        scores = [await self._read_trace(i, options) for i in range(len(self.trace_ids))]
        if any(s.status == "pending" for s in scores):
            task = await self._evals.tasks.get(self.task_id, options=options)
            if _as_dict(task).get("status") == "failed":
                return [
                    TraceScore(
                        trace_id=s.trace_id,
                        span_id=s.span_id,
                        eval_name=s.eval_name,
                        config_id=s.config_id,
                        task_id=s.task_id,
                        status="failed",
                        result=None,
                        score=None,
                        passed=None,
                        error="eval task failed",
                    )
                    if s.status == "pending"
                    else s
                    for s in scores
                ]
        return scores

    async def wait(
        self,
        *,
        timeout_s: Optional[float] = None,
        poll_interval_s: Optional[float] = None,
        options: Optional[RequestOptions] = None,
    ) -> List[TraceScore]:
        _check_timing(timeout_s, poll_interval_s)
        budget = self._default_timeout_s if timeout_s is None else float(timeout_s)
        interval = self._default_poll_interval_s if poll_interval_s is None else float(poll_interval_s)
        deadline = time.monotonic() + budget
        while True:
            scores = await self.results(options=options)
            if not any(s.status == "pending" for s in scores) or time.monotonic() + interval > deadline:
                return scores
            await asyncio.sleep(interval)


def _normalize_eval_templates(eval_templates: Union[str, Sequence[str]]) -> List[str]:
    if isinstance(eval_templates, str):
        items = [eval_templates]
    elif isinstance(eval_templates, Sequence) and not isinstance(eval_templates, (bytes, bytearray)):
        items = list(eval_templates)
    else:
        raise EvalRunError("eval_templates must be a template name or non-empty list of template names")
    cleaned: List[str] = []
    seen = set()
    for item in items:
        if not _non_empty(item):
            raise EvalRunError("each eval template name must be a non-empty string")
        name = item.strip()
        if name not in seen:
            seen.add(name)
            cleaned.append(name)
    if not cleaned:
        raise EvalRunError("eval_templates must list at least one eval template")
    return cleaned


def _pass_threshold(value):
    if isinstance(value, bool):
        raise EvalRunError("pass_threshold must be a number between 0 and 1")
    try:
        threshold = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise EvalRunError("Invalid evaluation pass threshold") from exc
    if not 0 <= threshold <= 1:
        raise EvalRunError("pass_threshold must be between 0 and 1")
    return threshold


def _run_config_threshold(config):
    run_config = (config or {}).get("run_config")
    return run_config.get("pass_threshold") if isinstance(run_config, Mapping) else None


def _threshold(evals, metric, template, override, options):
    # The top-level run_config has synthetic defaults. Only config records
    # whether the user actually set a threshold on this attachment.
    config = metric.get("config") or {}
    for value in (override, (config.get("run_config") or {}).get("pass_threshold"),
                  config.get("pass_threshold")):
        if value is not None:
            return _pass_threshold(value)

    version = yield from _running_version(
        evals, metric["template_id"], metric.get("pinned_version_id"), template, options)
    if version is not None and version.get("pass_threshold") is not None:
        return _pass_threshold(version["pass_threshold"])
    return _pass_threshold(template.pass_threshold if template.pass_threshold is not None else 0.5)


def _running_version(evals, tid, pin, template, options):
    """The version the runner uses, or None when it is the template detail itself."""
    if not (pin or template.has_unsaved_changes or (template.version_count or 0) > 1):
        return None
    # The template detail is a working copy. The runner uses an immutable
    # pin or the default version (newest when no version is flagged).
    result = yield evals._t.raw(
        "GET", f"/model-hub/eval-templates/{quote(tid, safe='')}/versions/", options=options,
    )
    if not isinstance(result, dict) or result.get("template_id") != tid or not isinstance(result.get("versions"), list):
        raise EvalRunError(f"Invalid versions for eval template {tid}")
    version = running_version(result["versions"], pin)
    if version is None and pin:
        raise EvalRunError(f"Cannot resolve pinned version for eval template {tid}")
    return version


def _language(edited, template) -> str:
    """The language of the code that a call gives in ``config``."""
    return str(edited.get("language") or edited.get("code_language") or template.code_language or "python").lower()


def _evaluator_settings(template) -> Dict[str, Any]:
    """The settings that the server fills in for an evaluator, with their defaults."""
    schema = (template.config or {}).get("function_params_schema")
    return {key: _as_dict(setting).get("default") for key, setting in schema.items()} if isinstance(schema, Mapping) else {}


def _without_unused_settings(config, inputs: Optional[EvalInputs], evaluator_settings) -> Dict[str, Any]:
    """The ``params`` to send when the code does not take a setting of the evaluator.

    The server fills in the default of a setting that is not sent, and the function fails on it. None leaves it out.
    """
    unused = {key: None for key in evaluator_settings if inputs and inputs.accepted is not None and key not in inputs.accepted}
    return {"params": {**unused, **(config.get("params") or {})}} if unused else {}


def _not_taken(inputs: Optional[EvalInputs], mapping: Mapping[str, Any]) -> List[str]:
    """The keys of ``mapping`` that make the run fail, because the function does not take them."""
    if inputs is None or inputs.accepted is None:
        return []
    return [key for key in mapping if isinstance(key, str) and key.strip() and key not in inputs.accepted]


def _not_sent(name: str, keys: Iterable[str]) -> str:
    return f"The code of eval template {name!r} has no input {quoted(keys)}: left out of the mapping."


def _template_inputs(evals, metric, template, options, edited=None):
    """The inputs of the version that will run, or None when nothing tells them. ``edited`` holds new code for it."""
    if edited:  # the server saves it as a version
        return code_inputs(edited["code"], _language(edited, template))
    inputs = declared_inputs(template)
    code = template.code or (template.config or {}).get("code")
    if inputs is not None or not code:
        return inputs
    version = yield from _running_version(
        evals, template.id, (metric or {}).get("pinned_version_id"), template, options)
    inputs = version_inputs(version, code, template.code_language)
    # In a system evaluator the value of a setting wins over a mapped column.
    return replace(inputs, settings={}) if template.owner == "system" else inputs


def _open_settings(inputs: EvalInputs, mapping, config, attached=None) -> List[str]:
    """Parameters with a default that nobody chose a value for: not this call, not an attached evaluation."""
    chosen, saved = (((c or {}).get("params") or {}) for c in (config, attached))
    return [
        key for key, default in inputs.settings.items()
        if key not in mapping and key not in chosen and saved.get(key, default) == default
    ]


def _column_ids(columns, name: str) -> List[str]:
    return [str(_column_value(c, "id")) for c in columns if c and _column_value(c, "name") == name and _column_value(c, "id")]


def _drive(steps):
    """Run a generator of requests with the sync client; ``_adrive`` does so with the async one."""
    result = None
    try:
        while True:
            result = steps.send(result)
    except StopIteration as done:
        return done.value


async def _adrive(steps):
    result = None
    try:
        while True:
            result = await steps.send(result)
    except StopIteration as done:
        return done.value


def _column_value(column: Any, key: str) -> Any:
    if isinstance(column, Mapping):
        return column.get(key)
    return getattr(column, key, None)


def _resolve_mapping_columns(columns: Iterable[Any], mapping: Mapping[str, Any]) -> Dict[str, str]:
    """Resolve user-friendly dataset column names to the UUIDs required by the API.

    The model-hub endpoints accept column IDs in ``config.mapping``.  ``client.evals.run``
    also accepts names because those are what users see in the dataset table; resolve names
    here and fail before mutating an evaluation when a name is unknown or ambiguous.
    """
    available = [c for c in columns if c is not None]
    ids = {str(value) for c in available if (value := _column_value(c, "id"))}
    by_name: Dict[str, List[str]] = {}
    for column in available:
        name = _column_value(column, "name")
        cid = _column_value(column, "id")
        if name is not None and cid:
            by_name.setdefault(str(name), []).append(str(cid))

    resolved: Dict[str, str] = {}
    for key, value in mapping.items():
        if not isinstance(key, str) or not key.strip():
            raise EvalRunError("mapping keys must be non-empty strings")
        if not isinstance(value, str) or not value.strip():
            raise EvalRunError(f"mapping[{key!r}] must be a non-empty column name or ID")
        value = value.strip()
        # IDs returned by the table metadata are authoritative.  Accept UUID-shaped
        # IDs even if a provider omitted them from column_config (the historic API
        # accepted IDs directly and callers may cache them).
        if value in ids or _UUID_RE.match(value):
            resolved[key] = value
            continue
        matches = by_name.get(value, [])
        if len(matches) != 1:
            if not matches:
                raise EvalRunError(f"Column {value!r} (mapped from key {key!r}) was not found in the dataset")
            raise EvalRunError(f"Column name {value!r} (mapped from key {key!r}) is ambiguous")
        resolved[key] = matches[0]
    return resolved


def _open_inputs(inputs: EvalInputs, mapping: Mapping[str, str], given: FrozenSet[str]) -> List[str]:
    """The inputs that still need a column: all of them without a mapping, else those it may not leave out.

    ``given`` has the inputs with a value in ``config["params"]``.
    """
    mapped = any(inputs.any_name or key in inputs.names for key in mapping)
    return [
        key for key in inputs.names
        if key not in mapping and key not in given and (key in inputs.required or not mapped)
    ]


def _complete_mapping(name, columns, inputs, mapping, given, needed) -> Dict[str, str]:
    """Map open inputs to columns of the same name, and refuse when one of ``needed`` stays without a value."""
    complete = dict(mapping)
    missing = []
    for key in _open_inputs(inputs, mapping, given):
        ids = _column_ids(columns, key)
        if len(ids) == 1:
            complete[key] = ids[0]
        elif key in needed or (ids and needed):
            missing.append(key)
    if missing:
        raise EvalRunError(
            f"Eval template {name!r} needs a value for {quoted(missing)}, and the dataset has no single "
            f"column of that name. {_mapping_hint(columns, missing[0])}{' ' + _NO_ROW if inputs.reads_row else ''}"
        )
    return complete


def _same_value(a: Any, b: Any) -> bool:
    return a == b and isinstance(a, bool) == isinstance(b, bool)  # True == 1 in Python


def _is_blank(value: Any) -> bool:
    return isinstance(value, str) and not value.strip()


def _own_code_mapping(name, columns, inputs, whole_row, mapping, stored, params, asked, evaluator_settings):
    """The mapping for code that the call gives, and the inputs that take the column of their name without being asked.

    A wrong guess would be a wrong score here, so everything that the code takes needs a value: from the call, from
    what the evaluation has already, or from a column of its name. ``mapping`` is the one of the call (or None),
    ``stored`` the one on the platform, ``params`` the values that would be sent and ``asked`` those of the call.
    ``evaluator_settings`` has the defaults that the server fills in for the settings of the evaluator.
    """
    if mapping is None and (not inputs.readable or (inputs.any_name and not whole_row)):
        raise EvalRunError(
            f"The inputs of the code in config for {name!r} cannot be read from it. "
            "Pass mapping with all its inputs, or mapping={} if it needs none."
        )
    used, taken, without, wanted, differs = dict(mapping or {}), [], [], {}, []

    def take_column(key):
        if mapping is None and stored.get(key):
            used[key] = stored[key]
            return True
        ids = _column_ids(columns, key)
        if len(ids) != 1 or stored.get(key) not in (None, "", ids[0]):
            return False
        used[key] = ids[0]
        taken.append(key)
        return True

    for key in inputs.names:
        chosen = key in asked and (asked[key] is not None or key not in inputs.required)
        may_miss = key in inputs.optional or key in inputs.may_be_none
        if key in used or chosen or (may_miss and mapping is not None):
            continue
        # The server prefers a column to a value that the evaluation has.
        has_value = params.get(key) is not None and (mapping is not None or not stored.get(key))
        if not has_value and not take_column(key) and not may_miss:
            without.append(key)
    for key, default in inputs.settings.items():
        if key in used or key in asked:
            continue
        # The server fills in the defaults of the evaluator, and passes None for a setting that only this code has.
        filled = evaluator_settings.get(key)
        sent = filled if params.get(key) is None else params[key]
        is_filled = sent is None or _same_value(sent, filled)
        # A cell is a text, so only a text takes the column of its name: "false" would count as true.
        if mapping is None and (stored.get(key) or (isinstance(default, str) and is_filled)) and take_column(key):
            continue
        if sent is None and inputs.own_defaults:
            continue
        if sent is None or (is_filled and not _same_value(sent, default)):
            wanted[key] = default
            differs.append(f"{key!r} ({default!r} in the code, but {sent!r} would be sent)")
    extra = [key for key, value in asked.items() if value is not None and inputs.accepted is not None and key not in inputs.accepted]
    # With settings of its own, an evaluator takes only their names in params. The server refuses any other one.
    only_here = [key for key in {**wanted, **asked} if evaluator_settings and key not in evaluator_settings]
    # For an empty text, the server fills in the default of the evaluator.
    blank = [key for key in inputs.settings if key not in used and evaluator_settings.get(key) is not None
             and _is_blank({**asked, **wanted}.get(key)) and not _is_blank(evaluator_settings[key])]
    if not (without or wanted or extra or only_here or blank):
        return used, taken

    by_id = {str(_column_value(c, "id")): _column_value(c, "name") for c in columns if c}
    lines = []
    in_params = {key: value for key, value in {**asked, **wanted}.items() if key not in (*only_here, *extra, *blank)}
    if without:
        known = {**{key: stored[key] for key in without if stored.get(key)}, **used}
        full = {key: by_id.get(known.get(key), "<column>") for key in [*used, *without]}
        lines.append(f"mapping={full!r}")
    if any(key in in_params for key in wanted) or extra:
        lines.append(f'config={{"config": {{"code": ...}}, "params": {in_params!r}}}')
    parts = []
    if without:
        parts.append(f"needs a column{'' if evaluator_settings else ', or a value in params,'} for {quoted(without)}")
    if differs:
        parts.append(f"needs a value for {', '.join(differs)}")
    if extra:
        parts.append(f"does not take {quoted(extra)} from params")
    message = f"The code in config for {name!r} {'; it '.join(parts) or 'cannot run with these params'}. Nothing was changed."
    if lines:
        message += f" Pass {' and '.join(lines)}."
    empty = [key for key in without if key not in inputs.required]
    if empty and not evaluator_settings:
        message += f" If there is no value for {quoted(empty)}, give None for it in params."
    settings_here, inputs_here = ([key for key in only_here if (key in inputs.settings) == wanted_kind] for wanted_kind in (True, False))
    if settings_here:
        message += (
            f" The platform does not take {quoted(settings_here)} in params, because the evaluator has other settings: make a "
            "new version of the evaluator with this code and repeat this call, or write the value into the code."
        )
    if inputs_here:
        message += (
            f" The platform does not take {quoted(inputs_here)} in params, because the evaluator has settings: leave it out of "
            "params and map it to a column, or write the value into the code."
        )
    if blank:
        message += (
            f" The platform uses the default of the evaluator for an empty text in params, so write the value of {quoted(blank)} "
            "into the code."
        )
    if without:
        message += f" Columns: {', '.join(repr(column) for column in by_id.values() if column) or 'none'}."
    raise EvalRunError(message)


_NO_ROW = (
    "The code reads row_context, but the template does not ask for the row: "
    'pass config={"run_config": {"data_injection": {"full_row": True}}}.'
)


def _mapping_hint(columns, key: str) -> str:
    names = [repr(_column_value(c, "name")) for c in columns if c and _column_value(c, "name")]
    return f"Pass mapping, for example {{{key!r}: '<column>'}}. Columns: {', '.join(names) or 'none'}."


def _extract_cell_score(cell, threshold):
    if not isinstance(cell, dict) or cell.get("status") not in (None, "pass"):
        return None, None, False, "Missing or errored evaluation cell"
    result = cell.get("cell_value")
    value = result.get("score") if isinstance(result, dict) else result
    if isinstance(value, str):
        value = value.strip().lower()
        if value in ("passed", "pass", "true", "yes"):
            return 1.0, result, True, None
        if value in ("failed", "fail", "false", "no"):
            return 0.0, result, False, None
        # Choice results in the table's text field can be JSON or Python repr.
        choice = re.fullmatch(r"""\{\s*['"]score['"]\s*:\s*([^,]+),\s*['"]choices?['"]\s*:.*\}""", value)
        if choice:
            value = choice[1]
        if not re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?", value):
            return None, result, False, "Unscorable evaluation result"
    if isinstance(value, bool):
        return float(value), result, value, None
    try:
        score = float(value)
    except (TypeError, ValueError, OverflowError):
        score = math.nan
    if not 0 <= score <= 1:
        return None, result, False, "Unscorable evaluation result"
    return score, result, score >= threshold, None


def _parse_dataset_eval_rows(raw_rows, eval_names, columns, thresholds):
    rows_out: List[EvalRowScore] = []
    per_eval_counts: Dict[str, Dict[str, Any]] = {
        name: {"passed": 0, "failed": 0, "pending": 0, "scores": []} for name in eval_names
    }
    passed_rows = 0
    failed_rows = 0
    pending_rows = 0

    for idx, raw_row in enumerate(raw_rows):
        row_id = raw_row["row_id"]
        scores: Dict[str, Optional[float]] = {}
        results: Dict[str, Any] = {}
        passed: Dict[str, Optional[bool]] = {}
        errors: Dict[str, Optional[str]] = {}
        for name in eval_names:
            sc, res, ok, err = _extract_cell_score(raw_row.get(columns[name]), thresholds[name])
            scores[name] = sc
            results[name] = res
            passed[name] = ok
            errors[name] = err
            stats = per_eval_counts[name]
            if sc is not None:
                stats["scores"].append(sc)
            if ok is True:
                stats["passed"] += 1
            elif ok is False or err is not None:
                stats["failed"] += 1
            else:
                stats["pending"] += 1

        row_has_fail = any(passed[n] is False or errors[n] is not None for n in eval_names)
        row_has_pending = any(passed[n] is None and errors[n] is None for n in eval_names)
        if row_has_fail:
            failed_rows += 1
        elif row_has_pending:
            pending_rows += 1
        else:
            passed_rows += 1

        rows_out.append(
            EvalRowScore(
                row_id=row_id,
                row_index=idx,
                scores=scores,
                results=results,
                passed=passed,
                errors=errors,
            )
        )

    total = len(rows_out)
    per_eval_summary: Dict[str, Dict[str, Any]] = {}
    for name, st in per_eval_counts.items():
        vals = st["scores"]
        avg = (sum(vals) / len(vals)) if vals else None
        per_eval_summary[name] = {
            "passed": st["passed"],
            "failed": st["failed"],
            "pending": st["pending"],
            "average_score": round(avg, 4) if avg is not None else None,
            "pass_rate": round(st["passed"] / total, 4) if total > 0 else 0.0,
        }
    summary = EvalRunSummary(
        total_rows=total,
        passed=passed_rows,
        failed=failed_rows,
        pending=pending_rows,
        pass_rate=round(passed_rows / total, 4) if total > 0 else 0.0,
        per_eval=per_eval_summary,
    )
    return rows_out, summary


_RUNNING = ("NotStarted", "Queued", "Running", "Processing")


def _states(states: Mapping[str, Any], names: Iterable[str]) -> str:
    return ", ".join(f"{name!r} is {states[name] or 'no longer attached'}" for name in names)


def _edit_evaluation(evals, dataset_id, metric, settings, model, options):
    """Send ``settings`` as the config of an attached evaluation, which stays at its version of the evaluator."""
    # Without the version, the server takes a run_config for an edit of the evaluator: it saves the
    # present code as a new version and binds the evaluation to it. None follows the default version.
    body = {"config": settings, "run": False, "pinned_version_id": metric.get("pinned_version_id") or None}
    if metric.get("name") is not None:
        body["name"] = metric["name"]
    if metric.get("template_id") is not None:
        body["template_id"] = metric["template_id"]
    if model is not None:
        body["model"] = model
    return evals._t.raw(
        "POST", f"/model-hub/develops/{dataset_id}/edit_and_run_user_eval/{metric['id']}/", body=body, options=options)


def _dataset_run(evals, datasets, sleep, dataset_id, dataset_name, names, config, mapping, model,
                 wait, timeout_s, poll_interval_s, pass_threshold, options):
    """Share all attachment, polling and paging decisions between sync and async clients."""
    def attached():
        return datasets.evals.list(dataset_id, eval_type="user", options=options)

    # The server stores a value of another kind, and then answers no call about the dataset any more.
    for value, path in ((config, "config"), *(((config or {}).get(key), f'config["{key}"]') for key in (
            "config", "run_config", "params", "mapping") if isinstance(config, Mapping))):
        if value is not None and not isinstance(value, Mapping):
            raise EvalRunError(f"{path} must be a dict, not {type(value).__name__}")
    asked = (config or {}).get("params") or {}
    threshold, own_threshold = (config or {}).get("pass_threshold"), _run_config_threshold(config)
    for value in (threshold, own_threshold):
        if value is not None:
            _pass_threshold(value)  # a wrong one would stay on the platform and stop later runs too
    edited = (config or {}).get("config")
    new_code = edited.get("code") if isinstance(edited, Mapping) else None
    if new_code is not None and (not isinstance(new_code, str) or _is_blank(new_code)):
        what = "an empty text" if isinstance(new_code, str) else type(new_code).__name__
        raise EvalRunError(f'config["config"]["code"] must be the code as text, not {what}')

    existing = (yield attached()).evals
    if existing is None:
        raise EvalRunError("Missing attached evaluations")
    selected, additions, edits, details = {}, {}, [], {}
    columns = None
    for name in names:
        matches = [m for m in existing if m and m.get("name") == name]
        if len(matches) > 1:
            raise EvalRunError(f"Ambiguous attached evaluation: {name}")
        metric = matches[0] if matches else None
        tid = metric["template_id"] if metric else (yield evals._scoring_template(name, options))
        details[name] = yield evals.templates.get(tid, options=options)

        # ``mapping`` is intentionally a first-class run argument.  A mapping in
        # ``config`` remains supported for compatibility, but both forms are
        # normalized from column names to IDs before any mutation is sent.
        requested_mapping = mapping
        if requested_mapping is None and isinstance(config, Mapping) and "mapping" in config:
            requested_mapping = config.get("mapping")
        current = metric.get("config") if metric and isinstance(metric.get("config"), Mapping) else {}
        attached_mapping = current.get("mapping") if isinstance(current.get("mapping"), Mapping) else {}
        if new_code and isinstance(current.get("params"), Mapping):
            # A None is there because earlier code did not take the setting. This code may take it.
            current = {**current, "params": {key: value for key, value in current["params"].items() if value is not None}}
        # The server replaces the whole config of an attached evaluation: start from the one it has.
        settings = dict(current)
        for key, value in (config or {}).items():
            nested = isinstance(value, Mapping) and isinstance(settings.get(key), Mapping)
            settings[key] = {**settings[key], **value} if nested else value
        if threshold is not None and own_threshold is None and _run_config_threshold(settings) is not None:
            # The one in run_config counts first, and here it is the older one.
            settings["run_config"] = {**settings["run_config"], "pass_threshold": threshold}
        template = details[name]
        if new_code and (template.owner == "system" or template.template_type == "composite" or template.eval_type not in (None, "code")):
            raise EvalRunError(f"Eval template {name!r} does not run code from config: only your own code evaluators do")
        inputs = yield from _template_inputs(evals, metric, details[name], options, edited if new_code else None)
        evaluator_settings = _evaluator_settings(details[name])
        # The server prefers a column to a value for all rows, so a value in this call takes the column's place.
        replaced = given_params(config)
        used_mapping = {key: value for key, value in attached_mapping.items() if value and key not in replaced}
        if inputs is not None and inputs.accepted is not None:
            # The attached evaluation may have inputs of earlier code. The runner passes them all, and the code fails.
            used_mapping = {key: value for key, value in used_mapping.items() if key in inputs.accepted}
            if metric and isinstance(settings.get("params"), Mapping):
                # The server fills in the default of a setting of the evaluator again, unless None is sent for it.
                settings["params"] = {
                    key: value if key in inputs.accepted or key in asked else None
                    for key, value in settings["params"].items()
                    if key in inputs.accepted or key in asked or key in evaluator_settings}
        given = given_params(settings)
        if requested_mapping is not None:
            if not isinstance(requested_mapping, Mapping):
                raise EvalRunError("mapping must be a dict of template input -> dataset column name or ID")
            left_out = _not_taken(inputs, requested_mapping)
            if left_out:
                warnings.warn(_not_sent(name, left_out), UserWarning, stacklevel=4)
                requested_mapping = {key: value for key, value in requested_mapping.items() if key not in left_out}
            if columns is None:
                columns = (yield datasets.get(dataset_id, column_config_only=True, options=options)).column_config or []
            used_mapping = _resolve_mapping_columns(columns, requested_mapping)
        needs_values = not gets_whole_row(details[name].config, settings)
        if new_code:
            if columns is None:
                columns = (yield datasets.get(dataset_id, column_config_only=True, options=options)).column_config or []
            used_mapping, taken = _own_code_mapping(
                name, columns, inputs, not needs_values,
                None if requested_mapping is None else used_mapping, attached_mapping,
                {**(current.get("params") or {}), **asked}, asked, evaluator_settings)
            if taken:
                warnings.warn(f"The code in config for {name!r} takes {quoted(taken)}, and the columns with these names are "
                              "used. Pass mapping to choose the columns.", UserWarning, stacklevel=4)
            empty = [key for key in inputs.names if key in inputs.may_be_none and key not in {*used_mapping, *given, *asked}]
            if empty and needs_values:
                warnings.warn(_doubtful_inputs(name, empty), UserWarning, stacklevel=4)
            if needs_values and inputs.reads_row and "row_context" not in {*used_mapping, *given}:
                warnings.warn(f"Eval template {name!r} runs without the row. {_NO_ROW}", UserWarning, stacklevel=4)
        elif inputs is not None:
            if _open_inputs(inputs, used_mapping, given):
                if columns is None:
                    columns = (yield datasets.get(dataset_id, column_config_only=True, options=options)).column_config or []
                needed = frozenset(inputs.names) - inputs.optional - inputs.may_be_none if needs_values else frozenset()
                if metric and declared_inputs(details[name]) is not None:
                    needed &= inputs.required  # it ran without the others before
                used_mapping = _complete_mapping(name, columns, inputs, used_mapping, given, needed)
            if needs_values and (requested_mapping is not None or not attached_mapping) and inputs.names:
                doubtful = [key for key in inputs.names if key in inputs.unsure and key not in used_mapping and key not in given]
                if doubtful:
                    warnings.warn(_doubtful_inputs(name, doubtful), UserWarning, stacklevel=4)
            elif (needs_values and inputs.any_name and not inputs.names
                  and not used_mapping and not given and requested_mapping is None):
                warnings.warn(_unknown_inputs(name), UserWarning, stacklevel=4)
            if needs_values and inputs.reads_row and "row_context" not in {*used_mapping, *given}:
                warnings.warn(f"Eval template {name!r} runs without the row. {_NO_ROW}", UserWarning, stacklevel=4)
            open_settings = _open_settings(inputs, used_mapping, config, current) if needs_values else []
            if open_settings and requested_mapping is None:
                if columns is None:
                    columns = (yield datasets.get(dataset_id, column_config_only=True, options=options)).column_config or []
                by_name = {key: ids[0] for key in open_settings for ids in [_column_ids(columns, key)] if len(ids) == 1}
                # A mapping that is on the platform already is not changed without being asked. A cell is a text, so
                # only a setting with a text as default takes one: "false" would count as true.
                taken = {key: column for key, column in by_name.items()
                         if isinstance(inputs.settings[key], str) and not any(attached_mapping.values())}
                used_mapping = {**used_mapping, **taken}
                for keys in (taken, [key for key in by_name if key not in taken]):
                    if keys:
                        warnings.warn(_named_like_settings(name, keys, keys is taken), UserWarning, stacklevel=4)
            lacking = inputs.settings_without(used_mapping, settings.get("params") or {}) if metric else {}
            if lacking:
                # The evaluator got these after it was attached. The server fills in their defaults only with an edit.
                filled = {key: default for key, default in lacking.items() if not evaluator_settings or (
                    key in evaluator_settings and (_is_blank(evaluator_settings[key]) or not _is_blank(default)))}
                settings["params"] = {**(settings.get("params") or {}), **filled}
                if filled.keys() != lacking.keys():
                    warnings.warn(_settings_as_none(name, sorted(lacking.keys() - filled.keys())), UserWarning, stacklevel=4)
        if requested_mapping is not None and inputs is not None and (new_code or declared_inputs(details[name]) is None):
            unknown = inputs.not_listed(used_mapping)
            if unknown:
                warnings.warn(f"The mapping names {quoted(unknown)}, which the code of eval template {name!r} does not list. "
                              "Check the name.", UserWarning, stacklevel=4)
        settings["mapping"] = used_mapping

        if metric:
            selected[name] = metric["id"]
            # Existing attachments are mutable server-side resources.  Reusing an
            # ID without applying a corrected mapping leaves the old column IDs in
            # place and produces zero scored rows.
            before = {**current, "mapping": {key: value for key, value in attached_mapping.items() if value}}
            if settings != before or new_code:
                settings.update(_without_unused_settings(settings, inputs, evaluator_settings))
                # The server takes the code that the app stores with an evaluation for an edit of the evaluator, once
                # that has newer code. Only the code of this call is meant as one. A run does not use the stored copy.
                stored = settings.get("config")
                if isinstance(stored, Mapping) and not new_code:
                    settings["config"] = {key: value for key, value in stored.items() if key != "code"}
                edits.append((metric, settings))
        else:
            settings.update(_without_unused_settings(settings, inputs, evaluator_settings))
            additions[name] = tid, settings, new_code

    # Every template has passed its checks: only now change anything.
    for metric, settings in edits:
        yield _edit_evaluation(evals, dataset_id, metric, settings, model, options)

    # add_user_eval returns a message, not the ID accepted by start_evals_process.
    for name, (tid, settings, _) in additions.items():
        yield datasets.evals.add(dataset_id, name=name, template_id=tid, config=settings,
                                 model=model if model is not None else NOT_GIVEN, run=False, options=options)
    if additions:
        metrics = (yield attached()).evals or []
        for name, (tid, settings, new_code) in additions.items():
            added = [m for m in metrics if m and m.get("name") == name and m.get("template_id") == tid]
            if len(added) != 1:
                raise EvalRunError(f"Cannot identify newly attached evaluation: {name}")
            selected[name] = added[0]["id"]
            if new_code:  # add_user_eval only stores it, and the run would use the code of the evaluator
                yield _edit_evaluation(evals, dataset_id, added[0], settings, model, options)

    ids = [selected[name] for name in names]
    yield datasets.evals.run(dataset_id, user_eval_ids=ids, options=options)
    deadline = time.monotonic() + timeout_s
    status, error = "pending", None
    rows = []
    thresholds = {}
    score_columns = {}
    while wait:
        metrics = {m["id"]: m for m in (yield attached()).evals or [] if m}
        states = {name: metrics.get(selected[name], {}).get("status") for name in names}
        stopped = [name for name, state in states.items() if state not in (*_RUNNING, "Completed")]
        if stopped:
            # After a failed run the list says "Failed" until the next run has ended. The table has the state of that run.
            table = (yield datasets.get(dataset_id, column_config_only=True, options=options)).column_config or []
            current = {str(_column_value(c, "id")): _column_value(c, "status") for c in table if c}
            for name in stopped:
                state = current.get(str(metrics.get(selected[name], {}).get("column_id")))
                if state in (*_RUNNING, "Completed"):  # the list follows at the next look
                    states[name] = state if state in _RUNNING else "Running"
            stopped = [name for name in stopped if states[name] not in _RUNNING]
        if stopped:
            status, error = "failed", f"The run failed: {_states(states, stopped)}"
            break
        waiting = [name for name in names if states[name] != "Completed"]
        if not waiting:
            status = "completed"
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            error = (f"No result after {timeout_s:g} seconds: {_states(states, waiting)}. The platform may still finish the "
                     "run; its scores are then in the dataset. Pass a longer timeout_s to wait for them.")
            break
        yield sleep(min(remaining, poll_interval_s))

    # Never expose stale cells from a previous invocation on failure or timeout.
    if status == "completed":
        for name in names:
            metric = metrics[selected[name]]
            if metric.get("template_id") != details[name].id or not metric.get("column_id"):
                raise EvalRunError(f"Missing or changed score column for {name}")
            thresholds[name] = yield from _threshold(evals, metric, details[name], pass_threshold, options)
            score_columns[name] = metric["column_id"]
        cursor = None
        index = 0
        seen = set()
        while True:
            page = yield datasets.get(dataset_id, exact_snapshot=True, current_page_index=index,
                                      page_size=100, cursor=cursor or NOT_GIVEN, options=options)
            meta = page.metadata
            if not meta or meta.error_messages or not meta.is_exact or not page.table:
                raise EvalRunError("Dataset is empty or scored snapshot is incomplete")
            for row in page.table:
                if not row or not row.row_id or row.row_id in seen:
                    raise EvalRunError("Missing or repeated dataset row ID")
                seen.add(row.row_id)
                rows.append(row.model_dump())
            if not meta.has_more:
                if len(rows) != meta.total_rows:
                    raise EvalRunError("Incomplete dataset row count")
                break
            if not meta.next_cursor or meta.next_cursor == cursor or meta.next_page_index != index + 1:
                raise EvalRunError("Missing or repeated dataset cursor")
            cursor, index = meta.next_cursor, index + 1

    scored, summary = _parse_dataset_eval_rows(rows, names, score_columns, thresholds)
    return EvalRunResult(dataset_id, dataset_name, names, ids, status, scored, summary, error)


class Evals(EvalsResource):
    """`client.evals`: every generated `evals.*` method, plus the hand-written additions in this module."""

    def score_traces(
        self,
        *,
        trace_ids: Sequence[str],
        eval_template: str,
        project: str,
        mapping: Optional[Mapping[str, str]] = None,
        config: Optional[Mapping[str, Any]] = None,
        model: Union[str, None, NotGiven] = NOT_GIVEN,
        config_name: Optional[str] = None,
        wait: bool = True,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        options: Optional[RequestOptions] = None,
    ) -> Union[List[TraceScore], ScoreTracesTask]:
        """Score traces with an eval template in one call so results land on the trace Evals tab.

        Without ``mapping``, inputs with a name such as ``output``, ``text``, ``input`` or ``question`` read
        the output or the input of the span. For a parameter of a code evaluator with a text, number or
        boolean as default that happens with a warning; under any other name its default counts.
        """
        deduped = _check_params(
            trace_ids, eval_template, project, mapping, config, model, config_name, timeout_s, poll_interval_s
        )
        traces = TracesResource(self._t)
        project_id = self._scoring_project(project, options)
        template_id = self._scoring_template(eval_template, options)
        try:
            resolved_mapping, warning, lacking = _drive(
                _trace_mapping(self, eval_template, template_id, mapping, config, options))
        except (APIError, EvalRunError) as exc:
            if mapping is None:
                raise
            resolved_mapping, lacking = dict(mapping), ()
            warning = f"The mapping for {eval_template!r} could not be checked: {exc}"
        if warning:
            warnings.warn(warning, UserWarning, stacklevel=2)
        eval_name = config_name if config_name is not None else eval_template
        want = _ConfigWant(
            project_id=project_id,
            template_id=template_id,
            name=eval_name,
            mapping=resolved_mapping,
            config=dict(config) if config is not None else None,
            model=model,
            settings=lacking,
        )
        config_id = self._find_scoring_config(want, options) or self._create_scoring_config(want, options)

        span_ids: List[str] = []
        start_times: List[Any] = []
        before: List[List[Dict[str, Any]]] = []
        for tid in deduped:
            root, detail = self._scoring_root(traces, tid, project_id, options)
            sid = str(root["id"])
            span_ids.append(sid)
            start_times.append(root.get("start_time"))
            before.append(_config_rows(detail, sid, config_id))

        filters: Dict[str, Any] = {"trace_id": deduped, "span_id": span_ids}
        dr = _date_range(start_times)
        if dr is not None:
            filters["date_range"] = dr
        created = self.tasks.create(
            project=project_id,
            name=f"Score {eval_template} on {len(deduped)} trace(s)",
            run_type="historical",
            row_type="spans",
            sampling_rate=100,
            spans_limit=len(span_ids),
            evals=[config_id],
            filters=filters,
            options=options,
        )
        task_id = _as_dict(created).get("id")
        if not _non_empty(task_id):
            raise ScoreTracesError(f"the eval task for config {config_id} was created without an id")

        task = ScoreTracesTask(
            evals=self,
            traces=traces,
            task_id=str(task_id),
            config_id=config_id,
            template_id=template_id,
            project_id=project_id,
            eval_name=eval_name,
            trace_ids=deduped,
            span_ids=span_ids,
            before=before,
            default_timeout_s=float(timeout_s),
            default_poll_interval_s=float(poll_interval_s),
        )
        return task.wait(options=options) if wait else task

    def _scoring_project(self, project: str, options: Optional[RequestOptions]) -> str:
        if _UUID_RE.match(project):
            return project.lower()
        projects = ProjectsResource(self._t)
        ids: List[str] = []
        for page_number in range(_PROJECT_PAGES):
            page = projects.list(
                name=project,
                project_type="observe",
                page_number=page_number,
                page_size=_PROJECT_PAGE_SIZE,
                options=options,
            )
            rows = _as_dict(page).get("projects") or []
            for row in rows:
                rd = _as_dict(row)
                if rd.get("name") == project and _non_empty(rd.get("id")):
                    ids.append(str(rd["id"]))
            if len(rows) < _PROJECT_PAGE_SIZE:
                break
        if len(ids) != 1:
            if not ids:
                raise ScoreTracesError(f'project "{project}" not found; pass the project id or the exact project name')
            raise ScoreTracesError(f'{len(ids)} projects are named "{project}"; pass the project id')
        return ids[0]

    def _scoring_template(self, name: str, options: Optional[RequestOptions]) -> str:
        page = self.templates.list(
            search=name,
            page_size=100,
            owner_filter="all",
            filters={"names": [name]},
            options=options,
        )
        items = [_as_dict(i) for i in (_as_dict(page).get("items") or [])]
        matches = [i for i in items if i.get("name") == name and _non_empty(i.get("id"))]
        pick = next((i for i in matches if i.get("owner") == "user"), matches[0] if matches else None)
        if pick is None:
            raise ScoreTracesError(
                f'eval template "{name}" not found; template names match exactly (see client.evals.templates.list)'
            )
        return str(pick["id"])

    def _find_scoring_config(self, want: _ConfigWant, options: Optional[RequestOptions]) -> Optional[str]:
        extra_query = {"project_id": want.project_id, "eval_template_id": want.template_id, "name": want.name}
        for row in self.configs.list(limit=100, extra_query=extra_query, options=options):
            rd = _as_dict(row)
            if (
                rd.get("name") != want.name
                or rd.get("project") != want.project_id
                or rd.get("eval_template") != want.template_id
                or not _non_empty(rd.get("id"))
            ):
                continue
            differs: Optional[str] = None
            if not _same_mapping(rd.get("mapping"), want.mapping):
                differs = "mapping"
            elif want.model is not NOT_GIVEN and (rd.get("model") or None) != want.model:
                differs = "model"
            elif want.config is not None and not _same_config(rd.get("config"), want.config):
                differs = "config"
            if differs is not None:
                raise ScoreTracesError(
                    f'config "{want.name}" exists in project {want.project_id} with a different {differs}; '
                    "pass config_name to use another config"
                )
            want.warn_about(rd)
            return str(rd["id"])
        return None

    def _create_scoring_config(self, want: _ConfigWant, options: Optional[RequestOptions]) -> str:
        try:
            created = self.configs.create(
                eval_template=want.template_id,
                project=want.project_id,
                name=want.name,
                mapping=want.mapping,
                config=want.config if want.config is not None else {},
                model=None if want.model is NOT_GIVEN else want.model,
                options=options,
            )
        except APIError as exc:
            if exc.status_code == 400:
                winner = self._find_scoring_config(want, options)
                if winner:
                    return winner
            raise
        cid = _as_dict(created).get("id")
        if not _non_empty(cid):
            raise ScoreTracesError(f'config "{want.name}" was created without an id')
        return str(cid)

    def _scoring_root(
        self, traces: TracesResource, trace_id: str, project_id: str, options: Optional[RequestOptions]
    ) -> Tuple[Dict[str, Any], Any]:
        missing = ScoreTracesError(
            f"trace {trace_id} not found in project {project_id}; traces can take a few seconds to appear after export"
        )
        try:
            detail = traces.get(trace_id, project_id=project_id, options=options)
        except APIError as exc:
            if exc.status_code == 404:
                raise missing from exc
            raise
        root = _root_span(detail)
        if root is None:
            raise missing
        return root, detail

    def run(
        self,
        *,
        dataset: str,
        eval_templates: Union[str, Sequence[str]],
        config: Optional[Mapping[str, Any]] = None,
        mapping: Optional[Mapping[str, str]] = None,
        model: Optional[str] = None,
        wait: bool = True,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        pass_threshold: Optional[float] = None,
        options: Optional[RequestOptions] = None,
    ) -> EvalRunResult:
        """Execute one or more eval templates over a dataset, poll completion, and return per-row scores + summary.

        ``mapping`` gives inputs of the templates their columns, by name or ID. Without it each input takes
        the column with its name. For a parameter of a code evaluator with a text, number or boolean as
        default, such as ``reference=""``, that happens with a warning; without such a column its default
        counts. ``config={"params": {"reference": "..."}}`` sets a value for all rows.

        An evaluation that is attached to the dataset already keeps its settings. ``mapping`` replaces only
        its mapping, and ``config`` only the settings it names, for this run and for later ones.
        """
        if not _non_empty(dataset):
            raise EvalRunError("dataset must be a dataset id or name")
        templates = _normalize_eval_templates(eval_templates)
        _check_timing(timeout_s, poll_interval_s)

        if pass_threshold is not None:
            _pass_threshold(pass_threshold)
        datasets = DatasetsResource(self._t)
        dataset_id, dataset_name = self._resolve_dataset(datasets, dataset, options)
        steps = _dataset_run(self, datasets, time.sleep, dataset_id, dataset_name, templates,
                             config, mapping, model, wait, timeout_s, poll_interval_s, pass_threshold, options)
        return _drive(steps)

    def _resolve_dataset(
        self, datasets: DatasetsResource, dataset: str, options: Optional[RequestOptions]
    ) -> Tuple[str, Optional[str]]:
        if _UUID_RE.match(dataset):
            return dataset.lower(), None
        matches: List[Tuple[str, str]] = []
        for row in datasets.list(search_text=dataset, page_size=100, options=options):
            rd = _as_dict(row)
            if rd.get("name") == dataset and _non_empty(rd.get("id")):
                matches.append((str(rd["id"]), str(rd["name"])))
        if len(matches) != 1:
            if not matches:
                raise EvalRunError(f'dataset "{dataset}" not found; pass a dataset id or exact name')
            raise EvalRunError(f'{len(matches)} datasets are named "{dataset}"; pass the dataset id')
        return matches[0]


class AsyncEvals(AsyncEvalsResource):
    """`client.evals` for `AsyncClient`: the same methods as `Evals`, awaited."""

    async def score_traces(
        self,
        *,
        trace_ids: Sequence[str],
        eval_template: str,
        project: str,
        mapping: Optional[Mapping[str, str]] = None,
        config: Optional[Mapping[str, Any]] = None,
        model: Union[str, None, NotGiven] = NOT_GIVEN,
        config_name: Optional[str] = None,
        wait: bool = True,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        options: Optional[RequestOptions] = None,
    ) -> Union[List[TraceScore], AsyncScoreTracesTask]:
        """Score traces with an eval template in one call so results land on the trace Evals tab.

        Without ``mapping``, inputs with a name such as ``output``, ``text``, ``input`` or ``question`` read
        the output or the input of the span. For a parameter of a code evaluator with a text, number or
        boolean as default that happens with a warning; under any other name its default counts.
        """
        deduped = _check_params(
            trace_ids, eval_template, project, mapping, config, model, config_name, timeout_s, poll_interval_s
        )
        traces = AsyncTracesResource(self._t)
        project_id = await self._scoring_project(project, options)
        template_id = await self._scoring_template(eval_template, options)
        try:
            resolved_mapping, warning, lacking = await _adrive(
                _trace_mapping(self, eval_template, template_id, mapping, config, options))
        except (APIError, EvalRunError) as exc:
            if mapping is None:
                raise
            resolved_mapping, lacking = dict(mapping), ()
            warning = f"The mapping for {eval_template!r} could not be checked: {exc}"
        if warning:
            warnings.warn(warning, UserWarning, stacklevel=2)
        eval_name = config_name if config_name is not None else eval_template
        want = _ConfigWant(
            project_id=project_id,
            template_id=template_id,
            name=eval_name,
            mapping=resolved_mapping,
            config=dict(config) if config is not None else None,
            model=model,
            settings=lacking,
        )
        config_id = (await self._find_scoring_config(want, options)) or (
            await self._create_scoring_config(want, options)
        )

        span_ids: List[str] = []
        start_times: List[Any] = []
        before: List[List[Dict[str, Any]]] = []
        for tid in deduped:
            root, detail = await self._scoring_root(traces, tid, project_id, options)
            sid = str(root["id"])
            span_ids.append(sid)
            start_times.append(root.get("start_time"))
            before.append(_config_rows(detail, sid, config_id))

        filters: Dict[str, Any] = {"trace_id": deduped, "span_id": span_ids}
        dr = _date_range(start_times)
        if dr is not None:
            filters["date_range"] = dr
        created = await self.tasks.create(
            project=project_id,
            name=f"Score {eval_template} on {len(deduped)} trace(s)",
            run_type="historical",
            row_type="spans",
            sampling_rate=100,
            spans_limit=len(span_ids),
            evals=[config_id],
            filters=filters,
            options=options,
        )
        task_id = _as_dict(created).get("id")
        if not _non_empty(task_id):
            raise ScoreTracesError(f"the eval task for config {config_id} was created without an id")

        task = AsyncScoreTracesTask(
            evals=self,
            traces=traces,
            task_id=str(task_id),
            config_id=config_id,
            template_id=template_id,
            project_id=project_id,
            eval_name=eval_name,
            trace_ids=deduped,
            span_ids=span_ids,
            before=before,
            default_timeout_s=float(timeout_s),
            default_poll_interval_s=float(poll_interval_s),
        )
        return await task.wait(options=options) if wait else task

    async def _scoring_project(self, project: str, options: Optional[RequestOptions]) -> str:
        if _UUID_RE.match(project):
            return project.lower()
        projects = AsyncProjectsResource(self._t)
        ids: List[str] = []
        for page_number in range(_PROJECT_PAGES):
            page = await projects.list(
                name=project,
                project_type="observe",
                page_number=page_number,
                page_size=_PROJECT_PAGE_SIZE,
                options=options,
            )
            rows = _as_dict(page).get("projects") or []
            for row in rows:
                rd = _as_dict(row)
                if rd.get("name") == project and _non_empty(rd.get("id")):
                    ids.append(str(rd["id"]))
            if len(rows) < _PROJECT_PAGE_SIZE:
                break
        if len(ids) != 1:
            if not ids:
                raise ScoreTracesError(f'project "{project}" not found; pass the project id or the exact project name')
            raise ScoreTracesError(f'{len(ids)} projects are named "{project}"; pass the project id')
        return ids[0]

    async def _scoring_template(self, name: str, options: Optional[RequestOptions]) -> str:
        page = await self.templates.list(
            search=name,
            page_size=100,
            owner_filter="all",
            filters={"names": [name]},
            options=options,
        )
        items = [_as_dict(i) for i in (_as_dict(page).get("items") or [])]
        matches = [i for i in items if i.get("name") == name and _non_empty(i.get("id"))]
        pick = next((i for i in matches if i.get("owner") == "user"), matches[0] if matches else None)
        if pick is None:
            raise ScoreTracesError(
                f'eval template "{name}" not found; template names match exactly (see client.evals.templates.list)'
            )
        return str(pick["id"])

    async def _find_scoring_config(self, want: _ConfigWant, options: Optional[RequestOptions]) -> Optional[str]:
        extra_query = {"project_id": want.project_id, "eval_template_id": want.template_id, "name": want.name}
        async for row in self.configs.list(limit=100, extra_query=extra_query, options=options):
            rd = _as_dict(row)
            if (
                rd.get("name") != want.name
                or rd.get("project") != want.project_id
                or rd.get("eval_template") != want.template_id
                or not _non_empty(rd.get("id"))
            ):
                continue
            differs: Optional[str] = None
            if not _same_mapping(rd.get("mapping"), want.mapping):
                differs = "mapping"
            elif want.model is not NOT_GIVEN and (rd.get("model") or None) != want.model:
                differs = "model"
            elif want.config is not None and not _same_config(rd.get("config"), want.config):
                differs = "config"
            if differs is not None:
                raise ScoreTracesError(
                    f'config "{want.name}" exists in project {want.project_id} with a different {differs}; '
                    "pass config_name to use another config"
                )
            want.warn_about(rd)
            return str(rd["id"])
        return None

    async def _create_scoring_config(self, want: _ConfigWant, options: Optional[RequestOptions]) -> str:
        try:
            created = await self.configs.create(
                eval_template=want.template_id,
                project=want.project_id,
                name=want.name,
                mapping=want.mapping,
                config=want.config if want.config is not None else {},
                model=None if want.model is NOT_GIVEN else want.model,
                options=options,
            )
        except APIError as exc:
            if exc.status_code == 400:
                winner = await self._find_scoring_config(want, options)
                if winner:
                    return winner
            raise
        cid = _as_dict(created).get("id")
        if not _non_empty(cid):
            raise ScoreTracesError(f'config "{want.name}" was created without an id')
        return str(cid)

    async def _scoring_root(
        self, traces: AsyncTracesResource, trace_id: str, project_id: str, options: Optional[RequestOptions]
    ) -> Tuple[Dict[str, Any], Any]:
        missing = ScoreTracesError(
            f"trace {trace_id} not found in project {project_id}; traces can take a few seconds to appear after export"
        )
        try:
            detail = await traces.get(trace_id, project_id=project_id, options=options)
        except APIError as exc:
            if exc.status_code == 404:
                raise missing from exc
            raise
        root = _root_span(detail)
        if root is None:
            raise missing
        return root, detail

    async def run(
        self,
        *,
        dataset: str,
        eval_templates: Union[str, Sequence[str]],
        config: Optional[Mapping[str, Any]] = None,
        mapping: Optional[Mapping[str, str]] = None,
        model: Optional[str] = None,
        wait: bool = True,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        pass_threshold: Optional[float] = None,
        options: Optional[RequestOptions] = None,
    ) -> EvalRunResult:
        """Async mirror of `Evals.run`: run eval templates over a dataset, poll, and return per-row scores + summary."""
        if not _non_empty(dataset):
            raise EvalRunError("dataset must be a dataset id or name")
        templates = _normalize_eval_templates(eval_templates)
        _check_timing(timeout_s, poll_interval_s)

        if pass_threshold is not None:
            _pass_threshold(pass_threshold)
        datasets = AsyncDatasetsResource(self._t)
        dataset_id, dataset_name = await self._resolve_dataset(datasets, dataset, options)
        steps = _dataset_run(self, datasets, asyncio.sleep, dataset_id, dataset_name, templates,
                             config, mapping, model, wait, timeout_s, poll_interval_s, pass_threshold, options)
        return await _adrive(steps)

    async def _resolve_dataset(
        self, datasets: AsyncDatasetsResource, dataset: str, options: Optional[RequestOptions]
    ) -> Tuple[str, Optional[str]]:
        if _UUID_RE.match(dataset):
            return dataset.lower(), None
        matches: List[Tuple[str, str]] = []
        async for row in datasets.list(search_text=dataset, page_size=100, options=options):
            rd = _as_dict(row)
            if rd.get("name") == dataset and _non_empty(rd.get("id")):
                matches.append((str(rd["id"]), str(rd["name"])))
        if len(matches) != 1:
            if not matches:
                raise EvalRunError(f'dataset "{dataset}" not found; pass a dataset id or exact name')
            raise EvalRunError(f'{len(matches)} datasets are named "{dataset}"; pass the dataset id')
        return matches[0]
