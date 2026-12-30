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
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    Dict,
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
_TASK_VALUES = "/tracer/eval-task/get_usage/"
_TASK_LOG = "/tracer/eval-task/get_eval_task_logs/"
_LOG_PAGES = 100  # the server has no more pages than this
_NO_VALUE = "the evaluation succeeded, but its task does not give the value: read it from the trace with client.traces.get"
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

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "dataset_name": self.dataset_name,
            "eval_names": list(self.eval_names),
            "user_eval_ids": list(self.user_eval_ids),
            "status": self.status,
            "rows": [r.to_dict() for r in self.rows],
            "summary": self.summary.to_dict(),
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


class _TaskScores:
    """The scores of one eval task, read from the task itself.

    The page of a trace shows only its latest score, some seconds late, and does not say which
    task wrote it. The task has the value of each of its own evaluations as soon as it is there.
    """

    def __init__(
        self,
        *,
        evals: Any,
        task_id: str,
        config_id: str,
        template_id: str,
        project_id: str,
        eval_name: str,
        trace_ids: List[str],
        span_ids: List[str],
        default_timeout_s: float,
        default_poll_interval_s: float,
    ) -> None:
        self._evals = evals
        self.task_id = task_id
        self.config_id = config_id
        self.template_id = template_id
        self.project_id = project_id
        self.eval_name = eval_name
        self.trace_ids = list(trace_ids)
        self.span_ids = list(span_ids)
        self._default_timeout_s = default_timeout_s
        self._default_poll_interval_s = default_poll_interval_s

    def _read(self, path: str, query: Dict[str, Any], options: Optional[RequestOptions]) -> Any:
        """The answer to a GET request, or None when the server cannot give it yet."""
        raise NotImplementedError

    def _values_query(self) -> Dict[str, Any]:
        return {"eval_task_id": self.task_id, "eval_id": self.config_id, "span_aggregation": "true"}

    def _scores(self, values: Any) -> List[TraceScore]:
        """One score per trace; ``pending`` for a trace without a successful evaluation so far."""
        by_span = _as_dict(_as_dict(values).get("span_aggregation"))
        scores = []
        for trace_id, span_id in zip(self.trace_ids, self.span_ids):
            found = [e for e in map(_as_dict, _as_dict(by_span.get(span_id)).values()) if e.get("id") == self.config_id]
            score = TraceScore(
                trace_id=trace_id,
                span_id=span_id,
                eval_name=self.eval_name,
                config_id=self.config_id,
                task_id=self.task_id,
                status="completed" if found else "pending",
                result=None,
                score=None,
                passed=None,
                error=None,
            )
            scores.append(_valued(score, found[0].get("value")) if found else score)
        return scores

    def _steps(self, options: Optional[RequestOptions]) -> Any:
        """The steps of ``results``: each request is yielded, and its answer sent back."""
        # The status comes first: the values of a completed task do not change any more.
        status = _as_dict((yield self._evals.tasks.get(self.task_id, options=options))).get("status")
        values = yield self._read(_TASK_VALUES, self._values_query(), options)
        scores = self._scores(values)
        if values is None:
            return scores
        if status == "failed":
            scores = _failed(scores, "eval task failed")
        elif status == "completed" and any(score.status == "pending" for score in scores):
            scores = self._finished(scores, (yield self._read(_TASK_LOG, {"eval_task_id": self.task_id}, options)))
        if any(map(_without_value, scores)):
            scores = yield from self._logged(scores, options)
        return scores

    def _logged(self, scores: List[TraceScore], options: Optional[RequestOptions]) -> Any:
        """``scores`` with the values that the task gives only in its log.

        The server reads the value for the output type that the evaluator declares. A composite evaluator, or
        one made with the form for custom evaluators, declares none, and then the value is null.
        """
        missing = {score.span_id for score in scores if _without_value(score)}
        query = {"eval_task_id": self.task_id, "eval_id": self.config_id, "include_summary": "false",
                 "period": "365d", "page_size": 100}
        later = [replace(score, status="pending") if _without_value(score) else score for score in scores]
        rows: Dict[Any, Dict[str, Any]] = {}
        for page in range(1, _LOG_PAGES + 1):
            answer = yield self._read(_TASK_VALUES, {**query, "page": page}, options)
            if answer is None:  # the server cannot give it now
                return later
            log = _as_dict(_as_dict(answer).get("logs"))
            for row in map(_as_dict, log.get("results") or []):  # the newest first
                rows.setdefault(row.get("span_id"), row)
            if missing <= rows.keys() or not log.get("has_more"):
                break

        found = {span_id: _logged_value(_as_dict(rows.get(span_id, {}).get("detail"))) for span_id in missing}
        template: Any = {}
        if any(isinstance(value, str) for value in found.values()):
            template = yield self._read(f"/model-hub/eval-templates/{self.template_id}/detail/", {}, options)
            if template is None:  # a text can be a choice or not
                return later
        return [
            _with_logged(score, found[score.span_id], rows.get(score.span_id, {}).get("reason"), _as_dict(template))
            if _without_value(score) else score
            for score in scores
        ]

    def _finished(self, scores: List[TraceScore], log: Any) -> List[TraceScore]:
        """``scores`` of a completed task. A trace that has none failed, when all successful ones are there."""
        counts = _as_dict(log)
        successful = counts.get("success_count")
        if not isinstance(successful, int) or successful > sum(score.status == "completed" for score in scores):
            return scores
        reasons = [str(_as_dict(group).get("sample")) for group in counts.get("error_groups") or [] if _as_dict(group).get("sample")]
        if counts.get("skipped_count"):
            reasons.append("skipped, for example because the span has no value for an input")
        reason = " or ".join(dict.fromkeys(reasons)) or "the task has no evaluation of this trace"
        return _failed(scores, reason)


def _failed(scores: List[TraceScore], reason: str) -> List[TraceScore]:
    return [replace(score, status="failed", error=reason) if score.status == "pending" else score for score in scores]


def _valued(score: TraceScore, value: Any) -> TraceScore:
    """``score`` with a stored value, in the form of the page of the trace."""
    if isinstance(value, bool):
        return replace(score, result=value, score=100.0 if value else 0.0, passed=value)
    if isinstance(value, (int, float)):
        return replace(score, score=round(value * 100, 2))  # a percentage
    return replace(score, result=value or None)


def _without_value(score: TraceScore) -> bool:
    return score.status == "completed" and score.score is None and score.result is None


def _with_logged(score: TraceScore, value: Any, reason: Any, template: Dict[str, Any]) -> TraceScore:
    """``score`` with the value of its log row, whose evaluator has the details ``template``."""
    is_choice = template.get("output_type") == "deterministic"
    if value == "None" and not (is_choice and "None" in (template.get("choices") or [])):
        # The text of an evaluation without a result, such as a composite evaluator whose parts all failed.
        return replace(score, status="failed", error="the evaluation gave no result" + (f": {reason}" if reason else ""))
    if is_choice and isinstance(value, str):
        value = _labels(value)
    return replace(score, error=_NO_VALUE) if value is None else _valued(score, value)


def _logged_value(detail: Dict[str, Any]) -> Any:
    for key in ("output_bool", "output_float"):
        if detail.get(key) is not None:
            return detail[key]
    return detail.get("output_str") or _several_choices(detail.get("results_explanation"))


def _several_choices(explanation: Any) -> Optional[List[Any]]:
    """The choices of an evaluator from the form for custom evaluators that allows several.

    They are in ``data`` when an agent chose them, the default of the form, and else in ``data.result``.
    """
    if isinstance(explanation, str):  # the server cuts a long one, for example after a long reason
        start = re.match(r'\{"data":\s*(?:\{"result":\s*)?(?=\[)', explanation)
        try:
            found = json.JSONDecoder().raw_decode(explanation, start.end())[0] if start else None
        except ValueError:
            return None
    else:
        found = _as_dict(explanation).get("data")
        if isinstance(found, dict):
            found = found.get("result")
    return found if isinstance(found, list) and found else None


def _labels(text: str) -> Optional[List[Any]]:
    """The choices in the stored text of a choices evaluator: one label, or JSON with one entry per item."""
    if text.endswith(" [truncated]"):
        return None
    try:
        stored = json.loads(text)
    except ValueError:
        return [text]
    items = stored if isinstance(stored, list) else [stored]
    if not any(isinstance(item, dict) for item in items):
        return [text]  # a label such as "2"
    labels: List[Any] = []
    for item in items:
        choice = item.get("choice") if isinstance(item, dict) else item
        choices = [choice] if isinstance(choice, str) else _as_dict(item).get("choices")
        for label in choices if isinstance(choices, list) else []:
            if label not in labels:
                labels.append(label)
    return labels or None


class ScoreTracesTask(_TaskScores):
    """Handle returned by `client.evals.score_traces(..., wait=False)`."""

    def _read(self, path: str, query: Dict[str, Any], options: Optional[RequestOptions]) -> Any:
        try:
            return self._evals._t.raw("GET", path, query=query, options=options)
        except APIError as exc:
            if exc.status_code in _READBACK_LAG:
                return None
            raise

    def results(self, *, options: Optional[RequestOptions] = None) -> List[TraceScore]:
        steps = self._steps(options)
        answer = None
        try:
            while True:
                answer = steps.send(answer)
        except StopIteration as done:
            return done.value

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


class AsyncScoreTracesTask(_TaskScores):
    """Async handle returned by `await client.evals.score_traces(..., wait=False)`."""

    async def _read(self, path: str, query: Dict[str, Any], options: Optional[RequestOptions]) -> Any:
        try:
            return await self._evals._t.raw("GET", path, query=query, options=options)
        except APIError as exc:
            if exc.status_code in _READBACK_LAG:
                return None
            raise

    async def results(self, *, options: Optional[RequestOptions] = None) -> List[TraceScore]:
        steps = self._steps(options)
        answer = None
        try:
            while True:
                answer = await steps.send(answer)
        except StopIteration as done:
            return done.value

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


def _threshold(evals, metric, template, override, options):
    # The top-level run_config has synthetic defaults. Only config records
    # whether the user actually set a threshold on this attachment.
    config = metric.get("config") or {}
    for value in (override, (config.get("run_config") or {}).get("pass_threshold"),
                  config.get("pass_threshold")):
        if value is not None:
            return _pass_threshold(value)

    pin = metric.get("pinned_version_id")
    if pin or template.has_unsaved_changes or (template.version_count or 0) > 1:
        # The template detail is a working copy. The runner uses an immutable
        # pin or the default version (newest when no version is flagged).
        tid = metric["template_id"]
        result = yield evals._t.raw(
            "GET", f"/model-hub/eval-templates/{quote(tid, safe='')}/versions/", options=options,
        )
        if not isinstance(result, dict) or result.get("template_id") != tid or not isinstance(result.get("versions"), list):
            raise EvalRunError(f"Invalid versions for eval template {tid}")
        versions = [
            v for v in result["versions"]
            if isinstance(v, Mapping) and not v.get("deleted", False)
        ]
        version = next((v for v in versions if pin and str(v.get("id")) == str(pin)), None)
        if version is None:
            version = next((v for v in versions if v.get("is_default")), None)
        if version is None:
            version = max(versions, key=lambda v: int(v.get("version_number") or 0), default=None)
        if version is None and pin:
            raise EvalRunError(f"Cannot resolve pinned version for eval template {tid}")
        if version is not None and version.get("pass_threshold") is not None:
            return _pass_threshold(version["pass_threshold"])
    return _pass_threshold(template.pass_threshold if template.pass_threshold is not None else 0.5)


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


def _auto_mapping(columns, template):
    config = template.config or {}
    optional = config.get("optional_keys") or config.get("optionalKeys") or []
    mapping = {}
    for key in template.required_keys or config.get("requiredKeys") or []:
        ids = [str(_column_value(c, "id")) for c in columns if c and _column_value(c, "name") == key and _column_value(c, "id")]
        if not ids and key in optional:
            continue
        if len(ids) != 1:
            raise EvalRunError(f"Expected one column named {key!r}; supply config.mapping with column IDs")
        mapping[key] = ids[0]
    return mapping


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


def _dataset_run(evals, datasets, sleep, dataset_id, dataset_name, names, config, mapping, model,
                 wait, timeout_s, poll_interval_s, pass_threshold, options):
    """Share all attachment, polling and paging decisions between sync and async clients."""
    def attached():
        return datasets.evals.list(dataset_id, eval_type="user", options=options)

    existing = (yield attached()).evals
    if existing is None:
        raise EvalRunError("Missing attached evaluations")
    selected, additions, details = {}, {}, {}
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
        settings = dict(config or {})
        if requested_mapping is not None:
            if not isinstance(requested_mapping, Mapping):
                raise EvalRunError("mapping must be a dict of template input -> dataset column name or ID")
            if columns is None:
                columns = (yield datasets.get(dataset_id, column_config_only=True, options=options)).column_config or []
            settings["mapping"] = _resolve_mapping_columns(columns, requested_mapping)
        elif not metric:
            if columns is None:
                columns = (yield datasets.get(dataset_id, column_config_only=True, options=options)).column_config or []
            settings["mapping"] = _auto_mapping(columns, details[name])

        if metric:
            selected[name] = metric["id"]
            # Existing attachments are mutable server-side resources.  Reusing an
            # ID without applying a corrected mapping leaves the old column IDs in
            # place and produces zero scored rows.
            if requested_mapping is not None:
                current = metric.get("config") if isinstance(metric.get("config"), Mapping) else {}
                current_mapping = current.get("mapping") if isinstance(current, Mapping) else None
                if not _same_mapping(current_mapping, settings["mapping"]):
                    body = {"config": settings, "run": False}
                    if metric.get("name") is not None:
                        body["name"] = metric["name"]
                    if metric.get("template_id") is not None:
                        body["template_id"] = metric["template_id"]
                    if model is not None:
                        body["model"] = model
                    yield evals._t.raw(
                        "POST",
                        f"/model-hub/develops/{dataset_id}/edit_and_run_user_eval/{metric['id']}/",
                        body=body,
                        options=options,
                    )
        else:
            additions[name] = tid, settings

    # add_user_eval returns a message, not the ID accepted by start_evals_process.
    for name, (tid, settings) in additions.items():
        yield datasets.evals.add(dataset_id, name=name, template_id=tid, config=settings,
                                 model=model if model is not None else NOT_GIVEN, run=False, options=options)
    if additions:
        metrics = (yield attached()).evals or []
        for name, (tid, _) in additions.items():
            ids = [m["id"] for m in metrics if m and m.get("name") == name and m.get("template_id") == tid]
            if len(ids) != 1:
                raise EvalRunError(f"Cannot identify newly attached evaluation: {name}")
            selected[name] = ids[0]

    ids = [selected[name] for name in names]
    yield datasets.evals.run(dataset_id, user_eval_ids=ids, options=options)
    deadline = time.monotonic() + timeout_s
    status = "pending"
    rows = []
    thresholds = {}
    score_columns = {}
    while wait:
        metrics = {m["id"]: m for m in (yield attached()).evals or [] if m}
        states = [metrics.get(eid, {}).get("status") for eid in ids]
        if any(state not in ("NotStarted", "Queued", "Running", "Processing", "Completed") for state in states):
            status = "failed"
            break
        if all(state == "Completed" for state in states):
            status = "completed"
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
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
    return EvalRunResult(dataset_id, dataset_name, names, ids, status, scored, summary)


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
        """Score traces with an eval template in one call so results land on the trace Evals tab."""
        deduped = _check_params(
            trace_ids, eval_template, project, mapping, config, model, config_name, timeout_s, poll_interval_s
        )
        traces = TracesResource(self._t)
        project_id = self._scoring_project(project, options)
        template_id = self._scoring_template(eval_template, options)
        if mapping is not None:
            resolved_mapping = dict(mapping)
        else:
            tmpl = self.templates.get(template_id, options=options)
            resolved_mapping = _default_mapping(eval_template, _as_dict(tmpl).get("required_keys") or [])
        eval_name = config_name if config_name is not None else eval_template
        want = _ConfigWant(
            project_id=project_id,
            template_id=template_id,
            name=eval_name,
            mapping=resolved_mapping,
            config=dict(config) if config is not None else None,
            model=model,
        )
        config_id = self._find_scoring_config(want, options) or self._create_scoring_config(want, options)

        span_ids: List[str] = []
        start_times: List[Any] = []
        for tid in deduped:
            root = self._scoring_root(traces, tid, project_id, options)
            span_ids.append(str(root["id"]))
            start_times.append(root.get("start_time"))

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
            task_id=str(task_id),
            config_id=config_id,
            template_id=template_id,
            project_id=project_id,
            eval_name=eval_name,
            trace_ids=deduped,
            span_ids=span_ids,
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
    ) -> Dict[str, Any]:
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
        return root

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
        """Execute one or more eval templates over a dataset, poll completion, and return per-row scores + summary."""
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
        result = None
        try:
            while True:
                result = steps.send(result)
        except StopIteration as done:
            return done.value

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
        """Score traces with an eval template in one call so results land on the trace Evals tab."""
        deduped = _check_params(
            trace_ids, eval_template, project, mapping, config, model, config_name, timeout_s, poll_interval_s
        )
        traces = AsyncTracesResource(self._t)
        project_id = await self._scoring_project(project, options)
        template_id = await self._scoring_template(eval_template, options)
        if mapping is not None:
            resolved_mapping = dict(mapping)
        else:
            tmpl = await self.templates.get(template_id, options=options)
            resolved_mapping = _default_mapping(eval_template, _as_dict(tmpl).get("required_keys") or [])
        eval_name = config_name if config_name is not None else eval_template
        want = _ConfigWant(
            project_id=project_id,
            template_id=template_id,
            name=eval_name,
            mapping=resolved_mapping,
            config=dict(config) if config is not None else None,
            model=model,
        )
        config_id = (await self._find_scoring_config(want, options)) or (
            await self._create_scoring_config(want, options)
        )

        span_ids: List[str] = []
        start_times: List[Any] = []
        for tid in deduped:
            root = await self._scoring_root(traces, tid, project_id, options)
            span_ids.append(str(root["id"]))
            start_times.append(root.get("start_time"))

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
            task_id=str(task_id),
            config_id=config_id,
            template_id=template_id,
            project_id=project_id,
            eval_name=eval_name,
            trace_ids=deduped,
            span_ids=span_ids,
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
    ) -> Dict[str, Any]:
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
        return root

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
        result = None
        try:
            while True:
                result = await steps.send(result)
        except StopIteration as done:
            return done.value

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
