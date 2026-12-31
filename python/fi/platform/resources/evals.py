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
import uuid
import warnings
from dataclasses import dataclass, field, replace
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
    same_value,
    version_inputs,
    with_other_defaults,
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
    """Pass/fail aggregate summary across all rows of a dataset eval run.

    ``pass_rate`` is ``passed / (passed + failed)``, and None when nothing was judged. It leaves out the rows that say neither: ``no_result``, where an
    evaluation broke, was stopped or gave no score between 0 and 1, and ``skipped``, where every evaluator answered
    "N/A". A gate should look at ``no_result`` too.
    """

    total_rows: int
    passed: int
    failed: int
    pending: int
    pass_rate: Optional[float]
    per_eval: Dict[str, Dict[str, Any]]
    no_result: int = 0
    skipped: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_rows": self.total_rows,
            "passed": self.passed,
            "failed": self.failed,
            "pending": self.pending,
            "no_result": self.no_result,
            "skipped": self.skipped,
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
    # "partial": the run ended, and only some rows have a result.
    status: Literal["completed", "partial", "pending", "failed"]
    rows: List[EvalRowScore]
    summary: EvalRunSummary
    # Why rows are missing: the run failed as a whole or for some rows, or it had not ended when the time was over.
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


def _normalize_uuid_identifier(value: Any) -> Any:
    return str(value) if isinstance(value, uuid.UUID) else value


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
    """The mapping to score spans with, and what ``_ConfigWant`` needs to say what the evaluator may miss."""
    template = yield evals.templates.get(template_id, options=options)
    inputs = yield from _template_inputs(evals, None, template, options)
    evaluator_settings = _evaluator_settings(template)
    if inputs is None:
        return dict(mapping or {}), {}
    if mapping is None and declared_inputs(template) is not None:
        return _default_mapping(name, inputs.names), {}
    complete, notes = _span_mapping(name, template, inputs, mapping, config)
    if declared_inputs(template) is None:
        asked = _as_dict((config or {}).get("params"))
        sent = [key for key in mapping or () if key in complete]
        notes += _unlisted_note(name, inputs, [*sent, *given_params(config)], {*complete, *asked}, evaluator_settings)
    misplaced = _misplaced_note(config, inputs, evaluator_settings, template.owner == "system", runs_code=False)
    notes += [misplaced] if misplaced else []
    return complete, {"notes": tuple(notes), "inputs": inputs, "evaluator_settings": evaluator_settings,
                      "has_mapping": mapping is not None, "whole_span": gets_whole_row(template.config, config)}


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
        return complete, notes

    certain = [key for key in inputs.without_value(complete, given) if key in inputs.required]
    if certain:
        raise ScoreTracesError(
            f'eval template "{name}" needs a value for {quoted(certain)}; '
            f'add it to mapping, e.g. {{{certain[0]!r}: "output.value"}}'
        )
    if mapping is None:
        by_name = [key for key in _open_settings(inputs, complete, config)
                   if isinstance(inputs.settings[key], str) and (key in _OUTPUT_KEYS or key in _INPUT_KEYS)]
        if by_name:
            complete.update(_default_mapping(name, by_name))
            notes.append(_column_taken(name, by_name, "value in the span"))
    return complete, notes


def _column_taken(name: str, keys: Iterable[str], source: str = "column of the dataset") -> str:
    return (
        f"Eval template {name!r} has a default for {quoted(keys)}, and there is a {source} for it. That value is used. "
        'Pass mapping to choose the inputs, or config={"params": {...}} to set a value.'
    )


def _value_notes(
    name, inputs: EvalInputs, mapping, params, asked, evaluator_settings, columns, has_mapping: bool, whole_row: bool,
    own_code: bool = False,
) -> List[str]:
    """What the code may read and will not get as the caller would expect, in one place for all kinds of calls.

    It looks at the final ``mapping`` and ``params``. ``asked`` has the params of the call: a None there says that there
    is no value. ``has_mapping`` tells whether the call has a mapping. ``columns`` is None for spans.
    """
    notes: List[str] = []
    given = {key for key, value in params.items() if value is not None}

    def by_column(keys):
        return [key for key in keys if columns and _column_ids(columns, key)]

    def default_counts(keys, advice):
        if keys:
            notes.append(f"Eval template {name!r} has a default for {quoted(keys)}, and there is a column of the dataset for it. "
                         f"It is not in the mapping, so the default is used. {advice}")

    if inputs.is_async:
        notes.append(f"The function of eval template {name!r} is an 'async def'. The platform does not wait for it and scores every "
                     "row 1.0. Write it as 'def'.")
    accepted = inputs.accepted
    if whole_row and accepted is not None and accepted.isdisjoint(
            ("row_context",) if columns is not None else ("span_context", "trace_context", "session_context")):
        what, by_name = ("row", "row_context") if columns is not None else ("span", "span_context")
        notes.append(f"Eval template {name!r} gets the {what} as {by_name}, and the run fails when its function does not take "
                     f"that. The function must take {by_name} or **kwargs.")

    # The runner gives Python code None for an input without a value, whatever default the function has.
    without = inputs.without_value(mapping, given, asked)
    lost = [key for key in without if key in inputs.lost_defaults]
    is_doubtful = {*inputs.required, *inputs.unsure, *(inputs.names if columns is None and not (has_mapping or whole_row) else ())}
    doubtful = [key for key in without if key in is_doubtful and key not in lost]
    # So does a name that the code reads from its **kwargs.
    others = {key: has_default for key, has_default in (inputs.others or {}).items() if key not in {*mapping, *given, *asked}}
    doubtful += [key for key, has_default in others.items() if not has_default]
    if doubtful:
        notes.append(f"Eval template {name!r} runs without a value for {quoted(doubtful)}. Add it to mapping if the score needs it.")
    if lost:
        # A cell is a text, so a column is no way to give a list.
        ways = ["add it to mapping"] if columns is None or all(isinstance(inputs.with_default[key], str) for key in lost) else []
        ways += ["write the value into the code"] if len(_in_params(lost, evaluator_settings)) < len(lost) else ['give the value in config={"params": {...}}']
        notes.append(f"The code of eval template {name!r} runs with None for {quoted(lost)}, and not with the default in the code. "
                     f"If the score needs it, {' or '.join(ways)}.")
    undefined = [key for key in inputs.names if inputs.own_defaults and key in asked and asked[key] is None
                 and key not in {*mapping, *inputs.optional, *inputs.may_be_none}]
    if undefined:
        notes.append(f"JavaScript code gets undefined for {quoted(undefined)}, and not null, so a comparison with === null is false in "
                     f"eval template {name!r}.")
    if not has_mapping:  # else the caller left it out
        default_counts(by_column(key for key in (*without, *others) if key not in {*doubtful, *lost}), "Add it to mapping to use the column.")

    # Also when a name is mapped that the code does not list: it may be one of earlier code. Code that does not say
    # row_context has no use for the row.
    if inputs.others is None and not has_mapping and not (whole_row and "row_context" in inputs.contexts):
        if inputs.names or mapping:
            notes.append(f"The code of eval template {name!r} can read inputs that it does not list. It runs with "
                         f"{quoted(mapping) or 'no input'}. Pass mapping with all inputs that it needs.")
        else:
            notes.append(f"The inputs of eval template {name!r} cannot be read from its code, so it runs without any value. "
                         "Pass mapping, or mapping={} if it needs none.")

    around = inputs.contexts - {*mapping, *given, *asked}
    if columns is None:
        flags = {key: True for key in sorted(around) if key in ("span_context", "trace_context")}
        never = sorted(around & {"row_context", "session_context", "call_context"})  # the platform has no flag that works
        if flags and not whole_row:
            takes = accepted is None or not accepted.isdisjoint(flags)
            notes.append(f"The code of eval template {name!r} reads {quoted(flags)}, which has no value here. "
                         f'Pass config={{"run_config": {{"data_injection": {flags}}}}}.'
                         + ("" if takes else f" The function must take {quoted(flags)} or **kwargs."))
        elif never:
            notes.append(f"The code of eval template {name!r} reads {quoted(never)}, which score_traces does not hand over. Use the "
                         'inputs of the mapping, or take span_context in the function instead and pass config={"run_config": '
                         '{"data_injection": {"span_context": True}}}.')
        elif "context" in around and "span_context" not in inputs.contexts:  # it has no span, whatever the config asks for
            alone = "which JavaScript code does not get" if inputs.own_defaults else 'and context["row"] has only the inputs of the mapping'
            notes.append(f"The code of eval template {name!r} reads 'context', {alone}. To read the span, take span_context in the "
                         'function instead and pass config={"run_config": {"data_injection": {"span_context": True}}}.')
    else:
        is_chosen = has_mapping and bool(inputs.unlisted(mapping))
        advice = _row_advice(inputs, columns, {*mapping, *given, *asked}, whole_row, is_chosen)
        if advice:
            notes.append(f"Eval template {name!r} may run without what it reads. {advice}")
        elsewhere = sorted(around - {"context", "row_context"})
        if elsewhere:
            notes.append(f"The code of eval template {name!r} reads {quoted(elsewhere)}, which a dataset does not have.")

    if columns and not (has_mapping or whole_row or own_code):
        open_settings = by_column(_open_settings(inputs, mapping, {"params": asked}, {"params": params}))
        texts = [key for key in open_settings if isinstance(inputs.settings[key], str)]
        default_counts(texts, "Add it to mapping to use the column.")
        default_counts([key for key in open_settings if key not in texts],
                       'A cell comes as text, where "false" counts as true. Give its value in config={"params": {...}}.')
    twice = [key for key in (*inputs.names, *inputs.settings, *(inputs.others or ())) if key in mapping and asked.get(key) is not None]
    if twice:
        notes.append(f"The call gives {quoted(twice)} in mapping and in params. The mapping counts: leave it out there to use the value.")
    as_text = inputs.as_text_note(name, mapping)
    if as_text and columns is not None:  # also of a kept mapping, since the code may be newer
        notes.append(as_text + ' Give one value for all rows in config={"params": {...}}.')
    # For an empty text, the server fills in the default of the evaluator.
    replaced = {key: evaluator_settings[key] for key, value in asked.items() if key not in mapping and _is_blank(value)
                and evaluator_settings.get(key) is not None and not _is_blank(evaluator_settings[key])}
    if replaced:
        notes.append(f"The platform uses the default of the evaluator for an empty text in params, so eval template {name!r} runs "
                     f"with {_settings_text(replaced)}. For an empty text, make a version of the evaluator with it as the default.")
    return notes


def _setting_notes(name, inputs: EvalInputs, mapping, params, asked, advice: Optional[str] = None, every_value: bool = False) -> List[str]:
    """The settings of the code that run with another value than its default, although this call does not say so.

    ``params`` has all values that the run gets. ``every_value`` names also those that somebody chose: for code of this
    call, or in a scoring config that the call only finds by its name.
    """
    notes: List[str] = []
    as_none = inputs.settings_without(mapping, params)
    if as_none:
        notes.append(f"The code of eval template {name!r} runs with None for {quoted(as_none)}, because the platform has no value "
                     f"for it. {advice or 'Make a new version of the evaluator with this code, or write the value into the code.'}")
    former = inputs.former_defaults(params, mapping, asked)
    if former:
        # What cannot be read from the code may also have this default today.
        what = (" from its settings, which can be the default of an earlier version of the evaluator" if inputs.others is None
                else ", the default of an earlier version of the evaluator, and not with the default in the code")
        notes.append(f"Eval template {name!r} runs with {_settings_text(former)}{what}. "
                     + (advice or 'Give the value in config={"params": {...}} to choose it.'))
    kept = inputs.kept_settings(params, mapping, asked, every_value=every_value)
    if kept:
        notes.append(f"Eval template {name!r} runs with {_settings_text(kept)}, which does not come from this call. The default in "
                     f"the code is {_settings_text({key: inputs.settings[key] for key in kept})}. "
                     + (advice or 'Give the value in config={"params": {...}} to choose it.'))
    return notes


def _unlisted_note(name, inputs: EvalInputs, keys: Iterable[str], given: Iterable[str], evaluator_settings) -> List[str]:
    """Names in the call that the code gets, but does not list. ``given`` has all names with a value."""
    others = [key for key in inputs.not_listed(keys, given) if key not in evaluator_settings]
    return [f"The call names {quoted(others)}, which the code of eval template {name!r} does not list. Check the name."] if others else []


# What the platform or this client reads in ``config`` or in a dict there. An input may have such a name too.
_CONFIG_NAMES = frozenset({
    "agent_mode", "check_internet", "choice_scores", "config", "data_injection", "description", "error_localizer_enabled",
    "higher_is_better", "kb_id", "knowledge_bases", "mapping", "model", "model_params", "multi_choice", "output", "params",
    "pass_threshold", "reason_column", "run_config", "summary", "tools",
})


_NEAR_NAMES = {"param": "params", "parameters": "params", "mappings": "mapping"}


def _misplaced_note(config, inputs: Optional[EvalInputs], evaluator_settings, is_system: bool, runs_code: bool = True) -> Optional[str]:
    """What the call gives in a place where nothing reads it, and the right place for it.

    ``runs_code`` tells whether the method runs code from the call.
    """
    listed = {*evaluator_settings, *((*inputs.names, *inputs.settings, *(inputs.others or ())) if inputs else ())} - _CONFIG_NAMES
    config = config or {}
    own, run_config = _as_dict(config.get("config")), _as_dict(config.get("run_config"))
    wrong: List[str] = []
    right: Dict[str, Any] = {}

    def look(place: str, values: Mapping[str, Any], in_config: bool = False):
        for key, value in values.items():
            if key in listed:
                right.setdefault("params", {})[key] = value
            elif key in ("threshold", "passThreshold"):
                right["pass_threshold"] = value
            elif in_config and runs_code and key in ("code", "language", "code_language"):
                right.setdefault("config", {})[key] = "..." if key == "code" else value
            elif in_config and key in _NEAR_NAMES and isinstance(value, Mapping):
                right[_NEAR_NAMES[key]] = {**right.get(_NEAR_NAMES[key], {}), **value}
            else:
                continue
            wrong.append(f'{place}["{key}"]')

    look("config", config, in_config=True)
    look('config["run_config"]', run_config)
    if not is_system:  # the settings of a built-in evaluator may stand here
        look('config["config"]', own)
    for place, values in (('config["config"]', own), ('config["run_config"]', run_config)):
        for key in ("params", "mapping"):
            if isinstance(values.get(key), Mapping) and values[key]:
                right[key] = {**right.get(key, {}), **values[key]}
                wrong.append(f'{place}["{key}"]')
    notes = [f"Nothing reads {', '.join(wrong)}. The right place is config={right!r}."] if wrong else []
    if not runs_code and (config.get("code") or own.get("code")):
        notes.append("score_traces runs the code of the evaluator, and not the code in config. Make a new version of the evaluator with it.")
    return " ".join(notes) or None


def _settings_text(settings: Mapping[str, Any]) -> str:
    return ", ".join(f"{key}={value!r}" for key, value in settings.items())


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
    template_name: str = ""
    inputs: Optional[EvalInputs] = None
    # The server fills these in for a new config. One that was made before has the values of that time.
    evaluator_settings: Mapping[str, Any] = field(default_factory=dict)
    notes: Tuple[str, ...] = ()  # to say with the others
    has_mapping: bool = False
    whole_span: bool = False

    def as_asked(self, stored: Any) -> Any:
        """The ``stored`` config without the ``params`` that the server filled in next to those of the call. It also
        stores a 7 as 7.0 when the setting is no integer."""
        asked, params = _as_dict((self.config or {}).get("params")), _as_dict(_as_dict(stored).get("params"))
        if not asked or not params:
            return stored
        kept = {key: asked[key] if key in asked and same_value(value, asked[key]) else value for key, value in params.items()
                if key in asked or value is not None and not same_value(value, self.evaluator_settings.get(key))}
        return {**_as_dict(stored), "params": kept}

    def new_config(self) -> Dict[str, Any]:
        """The config to create. The server would fill in the old default of a setting that is an input now."""
        config = dict(self.config or {})
        asked = _as_dict(config.get("params"))
        former = self.inputs.former_settings({}, self.evaluator_settings, asked, self.mapping) if self.inputs else []
        return {**config, "params": {**asked, **{key: None for key in former}}} if former else config

    def warn_about(self, found: Optional[Mapping[str, Any]] = None) -> None:
        """Say in one warning what the evaluator does not get as expected: with the config ``found``, else with a new one."""
        name, inputs, notes = self.template_name, self.inputs, [*self.notes]
        if inputs is not None:
            asked = _as_dict((self.config or {}).get("params"))
            params = {**self.evaluator_settings, **_as_dict(self.new_config().get("params"))}
            # An evaluator with settings takes no other name in params.
            advice = None if self.evaluator_settings else 'Give the value in config={"params": {...}}.'
            if found is not None:
                params = _as_dict(_as_dict(found.get("config")).get("params"))
                advice = f"Config {self.name!r} has the settings of the time when it was made."
            notes += _value_notes(
                name, inputs, self.mapping, params, asked, self.evaluator_settings, None, self.has_mapping, self.whole_span)
            read = [key for key, has_default in (inputs.others or {}).items() if not has_default]
            old = {key: params[key] for key in (*inputs.names, *read)
                   if params.get(key) is not None and key not in {*self.mapping, *asked}}
            if old:
                notes.append(f"Eval template {name!r} runs with {_settings_text(old)}, which does not come from this call. {advice}")
            notes += _setting_notes(name, inputs, self.mapping, params, asked, advice, found is not None)
        if notes:
            # A call with another mapping or config is refused for the name of a config that exists.
            notes.append(f"Config {self.name!r} exists now and is not changed: with another mapping or config, pass a new config_name.")
            warnings.warn(" ".join(notes), UserWarning, stacklevel=4)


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
    return running_version((yield from _versions(evals, tid, pin, template, options)), pin)


def _versions(evals, tid, pin, template, options):
    """The versions of the evaluator. None are read when the template detail itself is the only one."""
    if not (pin or template.has_unsaved_changes or (template.version_count or 0) > 1):
        return []
    # The template detail is a working copy. The runner uses an immutable
    # pin or the default version (newest when no version is flagged).
    result = yield evals._t.raw(
        "GET", f"/model-hub/eval-templates/{quote(tid, safe='')}/versions/", options=options,
    )
    if not isinstance(result, dict) or result.get("template_id") != tid or not isinstance(result.get("versions"), list):
        raise EvalRunError(f"Invalid versions for eval template {tid}")
    if pin and running_version(result["versions"], pin) is None:
        raise EvalRunError(f"Cannot resolve pinned version for eval template {tid}")
    return result["versions"]


def _language(edited, template) -> str:
    """The language of the code that a call gives in ``config``."""
    return str(edited.get("language") or edited.get("code_language") or template.code_language or "python").lower()


def _evaluator_settings(template) -> Dict[str, Any]:
    """The settings that the server fills in for an evaluator, with their defaults."""
    schema = (template.config or {}).get("function_params_schema")
    return {key: _as_dict(setting).get("default") for key, setting in schema.items()} if isinstance(schema, Mapping) else {}


def _without_unused_settings(config, inputs: Optional[EvalInputs], evaluator_settings) -> Dict[str, Any]:
    """The ``params`` to send when the code does not take a setting of the evaluator, or the server does not take a None.

    The server fills in the default of a setting that is not sent, and the function fails on it. None leaves it out.
    Any other name is refused by an evaluator with settings, and a None for it says the same as no value.
    """
    params = config.get("params") or {}
    unused = {key: None for key in evaluator_settings if inputs and inputs.accepted is not None and key not in inputs.accepted}
    known = {key: value for key, value in params.items() if value is not None or not evaluator_settings or key in evaluator_settings}
    return {"params": {**unused, **known}} if unused or len(known) != len(params) else {}


def _not_taken(inputs: Optional[EvalInputs], mapping: Mapping[str, Any]) -> List[str]:
    """The keys of ``mapping`` that make the run fail, because the function does not take them."""
    if inputs is None or inputs.accepted is None:
        return []
    return [key for key in mapping if isinstance(key, str) and key.strip() and key not in inputs.accepted]


def _not_sent(name: str, keys: Iterable[str]) -> str:
    return f"The code of eval template {name!r} has no input {quoted(keys)}: left out of the mapping."


def _template_inputs(evals, metric, template, options, edited=None):
    """The inputs of the version that will run, or None when nothing tells them. ``edited`` holds new code for it."""
    pin = (metric or {}).get("pinned_version_id")
    if edited:  # the server saves it as a version
        inputs = code_inputs(edited["code"], _language(edited, template))
        # Only an attached evaluation has values from before, which may be defaults of an older version.
        versions = (yield from _versions(evals, template.id, pin, template, options)) if metric and inputs.settings else []
        return with_other_defaults(inputs, versions, _evaluator_settings(template), template.code_language, own_code=True)
    inputs = declared_inputs(template)
    code = template.code or (template.config or {}).get("code")
    if inputs is not None or not code:
        return inputs
    versions = yield from _versions(evals, template.id, pin, template, options)
    inputs = version_inputs(running_version(versions, pin), code, template.code_language)
    if template.owner == "system":  # there the value of a setting wins over a mapped column
        return replace(inputs, settings={})
    return with_other_defaults(inputs, versions, _evaluator_settings(template), template.code_language)


def _open_settings(inputs: EvalInputs, mapping, config, attached=None) -> List[str]:
    """Parameters with a default that nobody chose a value for: not this call, not an attached evaluation."""
    chosen, saved = (((c or {}).get("params") or {}) for c in (config, attached))
    return [
        key for key, default in inputs.settings.items()
        if key not in mapping and key not in chosen and saved.get(key, default) == default
    ]


def _lacking_settings(inputs: EvalInputs, given, evaluator_settings, is_attached: bool) -> Dict[str, Any]:
    """The settings to send with the default of the code, because the server would not fill in the same value.

    It fills in the settings that it knows of the evaluator, and only when an evaluation is attached or edited. Python
    code gets None for any other one. A name or an empty text that the server does not take is left out here.
    """
    lacking = {}
    for key, default in inputs.settings.items():
        is_known = key in evaluator_settings
        if inputs.own_defaults and not is_known or is_known and same_value(evaluator_settings[key], default) and (
                inputs.own_defaults or not is_attached):
            continue
        is_taken = not evaluator_settings or is_known and (_is_blank(evaluator_settings[key]) or not _is_blank(default))
        if key not in given and is_taken:
            lacking[key] = default
    return lacking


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


def _has_inputs(inputs: EvalInputs, mapping: Mapping[str, str]) -> bool:
    return any(inputs.any_name or key in inputs.names for key in mapping)


def _open_inputs(inputs: EvalInputs, mapping: Mapping[str, str], given: FrozenSet[str], is_kept: bool = False) -> List[str]:
    """The inputs that still need a column: all of them without a mapping, else those it may not leave out.

    ``given`` has the inputs with a value in ``config["params"]``. ``is_kept`` tells that ``mapping`` is not of this
    call: the evaluator may have got an input after it was made. One with a default of None may also have been left out
    on purpose, so it is only named, see ``_value_notes``.
    """
    mapped = _has_inputs(inputs, mapping)
    return [
        key for key in inputs.names
        if key not in mapping and key not in given
        and (key in inputs.required or not mapped or (is_kept and key in inputs.unsure - inputs.may_be_none))
    ]


def _in_params(keys: Iterable[str], evaluator_settings) -> List[str]:
    """Those of ``keys`` that the platform takes in ``params``: an evaluator with settings takes no other name there."""
    return [key for key in keys if not evaluator_settings or key in evaluator_settings]


def _complete_mapping(name, columns, inputs, mapping, given, needed, is_kept: bool, evaluator_settings, is_code: bool) -> Dict[str, str]:
    """Map open inputs to columns of the same name, and refuse when one of ``needed`` stays without a value."""
    complete = dict(mapping)
    missing = []
    if _has_inputs(inputs, mapping):
        needed = needed & inputs.required
    for key in _open_inputs(inputs, mapping, given, is_kept):
        ids = _column_ids(columns, key)
        if len(ids) == 1:
            complete[key] = ids[0]
        elif key in needed or (ids and needed and (key in inputs.required or not _has_inputs(inputs, mapping))):
            missing.append(key)
    if missing:
        message = (
            f"Eval template {name!r} needs a value for {quoted(missing)}, and the dataset has no single "
            f"column of that name. {_mapping_hint(columns, missing[0])}"
        )
        # Only for a default of None: of any other one, such as labels=["a"], the code would get None.
        may_miss = [key for key in missing if key not in {*inputs.required, *inputs.unsure, *inputs.with_default}]
        if may_miss:
            message += f" A mapping that leaves out {quoted(may_miss)} runs without it."
        in_params = _in_params(missing, evaluator_settings) if is_code else []
        if in_params:
            message += f' {quoted(in_params)} can also have one value for all rows, in config={{"params": {{...}}}}.'
        advice = _row_advice(inputs, columns, mapping, whole_row=False)
        raise EvalRunError(message + (f" {advice}" if advice else ""))
    return complete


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
        # The server fills in the defaults of the evaluator, and passes None for a setting that only this code has. What
        # it filled in when the evaluation was attached stays there, also when the evaluator has another default now.
        sent = evaluator_settings.get(key) if params.get(key) is None else params[key]
        is_filled = sent is None or any(same_value(sent, default) for default in inputs.other_defaults.get(key, ()))
        # A cell is a text, so only a text takes the column of its name: "false" would count as true.
        if mapping is None and (stored.get(key) or (isinstance(default, str) and is_filled)) and take_column(key):
            continue
        if sent is None and inputs.own_defaults:
            continue
        if sent is None or (is_filled and not same_value(sent, default)):
            wanted[key] = default
            differs.append(f"{key!r} ({default!r} in the code, but {sent!r} would be sent)")
    extra = [key for key, value in asked.items() if value is not None and inputs.accepted is not None and key not in inputs.accepted]
    # With settings of its own, an evaluator takes only their names in params. The server refuses any other one. A None is
    # not sent then, see _without_unused_settings.
    only_here = [key for key, value in {**wanted, **asked}.items()
                 if evaluator_settings and key not in evaluator_settings and value is not None]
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
        in_all = len(_in_params(without, evaluator_settings)) == len(without)
        parts.append(f"needs a column{', or a value in params,' if in_all else ''} for {quoted(without)}")
    if differs:
        parts.append(f"needs a value for {', '.join(differs)}")
    if extra:
        parts.append(f"does not take {quoted(extra)} from params")
    message = f"The code in config for {name!r} {'; it '.join(parts) or 'cannot run with these params'}. Nothing was changed."
    if lines:
        message += f" Pass {' and '.join(lines)}."
    empty = [key for key in without if key not in inputs.required]
    if empty:
        message += f" If there is no value for {quoted(empty)}, give None for it in params."
        if inputs.own_defaults:
            message += " JavaScript code gets undefined then, so compare it with == null and not with === null."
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


_FULL_ROW = 'config={"run_config": {"data_injection": {"full_row": True}}}'


def _row_advice(inputs: EvalInputs, columns, mapping, whole_row: bool, is_chosen: bool = False) -> Optional[str]:
    """How the code can get what it reads from ``row_context`` or ``context``, or None when it gets that.

    ``row_context`` is the whole row, for code that asks for it. ``context["row"]`` has only the inputs of the mapping,
    in Python code only, with ``row_context`` as one of them. ``is_chosen`` tells that the call maps names for ``context``.
    """
    has_row = whole_row or "row_context" in mapping
    never_given = inputs.own_defaults and "context" in inputs.contexts and "context" not in mapping
    if "row_context" in inputs.contexts and not never_given:
        if has_row:
            return None
        takes_row = inputs.accepted is None or "row_context" in inputs.accepted
        return (f"The code reads row_context, but the evaluator does not ask for the row: pass {_FULL_ROW}."
                + ("" if takes_row else " The function must take row_context or **kwargs."))
    if "context" not in inputs.contexts or "context" in mapping or is_chosen:
        return None
    by_column = ("The dataset has a column 'context': to use it, add 'context': 'context' to mapping. "
                 if _column_ids(columns or (), "context") else "")
    if never_given:
        return (f"The code reads context, which JavaScript code does not get. {by_column}To read the row, take row_context in the "
                f"function instead and pass {_FULL_ROW}.")
    kwargs = "" if inputs.accepted is None else "take **kwargs in the function and "
    return (f"The code reads context, and context[\"row\"] has only the inputs of the mapping. {by_column}To read other columns "
            f"there, {kwargs}pass mapping with each of them, for example {{'gold': 'gold'}} for context[\"row\"][\"gold\"].")


def _mapping_hint(columns, key: str) -> str:
    names = [repr(_column_value(c, "name")) for c in columns if c and _column_value(c, "name")]
    return f"Pass mapping, for example {{{key!r}: '<column>'}}. Columns: {', '.join(names) or 'none'}."


def _extract_cell_score(cell, threshold):
    """The score, the result, the verdict and the error of a cell. A cell without a result has no verdict: it did not fail."""
    if not isinstance(cell, dict) or cell.get("status") not in (None, "pass"):
        return None, None, None, "Missing or errored evaluation cell"
    result = cell.get("cell_value")
    value = result.get("score") if isinstance(result, dict) else result
    if isinstance(value, str):
        value = value.strip().lower()
        if value == "n/a":  # the evaluator skipped the row
            return None, result, None, None
        if value in ("passed", "pass", "true", "yes"):
            return 1.0, result, True, None
        if value in ("failed", "fail", "false", "no"):
            return 0.0, result, False, None
        # Choice results in the table's text field can be JSON or Python repr.
        choice = re.fullmatch(r"""\{\s*['"]score['"]\s*:\s*([^,]+),\s*['"]choices?['"]\s*:.*\}""", value)
        if choice:
            value = choice[1]
        if not re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?", value):
            return None, result, None, "Unscorable evaluation result"
    if isinstance(value, bool):
        return float(value), result, value, None
    try:
        score = float(value)
    except (TypeError, ValueError, OverflowError):
        score = math.nan
    if not 0 <= score <= 1:
        given = f"The result is {value}, but evals.run needs a score between 0 and 1"
        return None, result, None, "Unscorable evaluation result" if math.isnan(score) else given
    return score, result, score >= threshold, None


def _parse_dataset_eval_rows(raw_rows, eval_names, columns, thresholds):
    rows_out: List[EvalRowScore] = []
    per_eval: Dict[str, List[str]] = {name: [] for name in eval_names}
    row_states: List[str] = []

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
            state = "no_result" if err is not None else "skipped" if ok is None else "passed" if ok else "failed"
            per_eval[name].append(state)

        states = [per_eval[name][-1] for name in eval_names]
        row_states.append(next(state for state in ("failed", "no_result", "passed", "skipped") if state in states))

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

    def counts(states: List[str]) -> Dict[str, Any]:
        found = {state: states.count(state) for state in ("passed", "failed", "no_result", "skipped")}
        judged = found["passed"] + found["failed"]
        return {**found, "pending": 0, "pass_rate": round(found["passed"] / judged, 4) if judged else None}

    per_eval_summary: Dict[str, Dict[str, Any]] = {}
    for name, states in per_eval.items():
        values = [row.scores[name] for row in rows_out if row.scores[name] is not None]
        per_eval_summary[name] = {**counts(states), "average_score": round(sum(values) / len(values), 4) if values else None}
    return rows_out, EvalRunSummary(total_rows=len(rows_out), per_eval=per_eval_summary, **counts(row_states))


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
        used = (metric.get("eval_template_name") or metric.get("template_name") or details[name].name) if metric else name
        if used != name:
            named = yield evals._find_template(name, options)
            if named is not None and named != str(tid):
                raise EvalRunError(
                    f"The evaluation {name!r} attached to this dataset uses {f'the evaluator {used!r}' if used else 'another evaluator'}, "
                    f"not the evaluator named {name!r}. Nothing was run or changed. To run the evaluator named {name!r}, attach it to "
                    "the dataset under another name (client.datasets.evals.add) and pass that name. To run the attached "
                    f"evaluation, start it by its ID {metric['id']!r} (client.datasets.evals.run).")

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
        is_code = declared_inputs(template) is None and template.owner != "system"
        if new_code and (template.owner == "system" or template.template_type == "composite" or template.eval_type not in (None, "code")):
            raise EvalRunError(f"Eval template {name!r} does not run code from config: only your own code evaluators do")
        if new_code and (settings["config"].get("language") or template.code_language or "python") != _language(edited, template):
            # The server reads only ``language`` there. Without it, it takes the one of the evaluator or of earlier code.
            settings["config"] = {**settings["config"], "language": _language(edited, template)}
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
        # The platform keeps the default of a setting that is an input now, and still fills it in. Nobody chose it.
        former = inputs.former_settings(settings.get("params") or {}, evaluator_settings, asked) if is_code and inputs else []
        given = given_params(settings) - {*former}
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
            known_ids = {str(_column_value(column, "id")) for column in columns if column}
            unknown = [key for key, column in used_mapping.items() if column not in known_ids]
            if unknown:
                warnings.warn(f"The dataset has no column with the ID that the mapping of {name!r} gives for {quoted(unknown)}. "
                              "Check the ID, or give the name of the column.", UserWarning, stacklevel=4)
        needs_values = not gets_whole_row(details[name].config, settings)
        if new_code:
            if columns is None:
                columns = (yield datasets.get(dataset_id, column_config_only=True, options=options)).column_config or []
            used_mapping, taken = _own_code_mapping(
                name, columns, inputs, not needs_values,
                None if requested_mapping is None else used_mapping, attached_mapping,
                {**{key: value for key, value in (current.get("params") or {}).items() if key not in former}, **asked},
                asked, evaluator_settings)
            if taken:
                warnings.warn(f"The code in config for {name!r} takes {quoted(taken)}, and the columns with these names are "
                              "used. Pass mapping to choose the columns.", UserWarning, stacklevel=4)
        elif inputs is not None:
            is_kept = is_code and requested_mapping is None
            if _open_inputs(inputs, used_mapping, given, is_kept):
                if columns is None:
                    columns = (yield datasets.get(dataset_id, column_config_only=True, options=options)).column_config or []
                needed = frozenset(inputs.names) - inputs.optional - inputs.may_be_none if needs_values else frozenset()
                if metric and declared_inputs(details[name]) is not None:
                    needed &= inputs.required  # it ran without the others before
                complete = _complete_mapping(
                    name, columns, inputs, used_mapping, given, needed, is_kept, evaluator_settings, is_code)
                gained = [key for key in complete if key not in used_mapping]
                if is_kept and gained and _has_inputs(inputs, used_mapping):
                    warnings.warn(f"The mapping of {name!r} had nothing for {quoted(gained)}, so the columns with these names are "
                                  "used and saved with it. Pass mapping to choose others.", UserWarning, stacklevel=4)
                used_mapping = complete
            open_settings = _open_settings(inputs, used_mapping, config, current) if needs_values else []
            if columns is None and (open_settings or inputs.others or inputs.without_value(used_mapping, given, asked)):
                columns = (yield datasets.get(dataset_id, column_config_only=True, options=options)).column_config or []
            if requested_mapping is None and not any(attached_mapping.values()):
                # A mapping that is on the platform already is not changed without being asked. A cell is a text, so
                # only a setting with a text as default takes one: "false" would count as true.
                taken = {key: ids[0] for key in open_settings for ids in [_column_ids(columns, key)]
                         if len(ids) == 1 and isinstance(inputs.settings[key], str)}
                if taken:
                    used_mapping = {**used_mapping, **taken}
                    warnings.warn(_column_taken(name, taken), UserWarning, stacklevel=4)
            # A None that this call does not name is there because the code did not take the setting for a while.
            has_value = {key for key, value in (settings.get("params") or {}).items() if value is not None}
            lacking = _lacking_settings(inputs, {*used_mapping, *has_value, *asked}, evaluator_settings, metric is not None)
            if lacking:
                left_out = {key: value for key, value in lacking.items() if key in (settings.get("params") or {})}
                if left_out and not inputs.own_defaults:
                    warnings.warn(f"The evaluation has None for {quoted(left_out)}. Eval template {name!r} runs with the default in "
                                  f"its code: {_settings_text(left_out)}. To run with None, give None in config={{\"params\": {{...}}}}.",
                                  UserWarning, stacklevel=4)
                settings["params"] = {**(settings.get("params") or {}), **lacking}
        no_value = [key for key in former if key not in used_mapping]  # a column wins over a value
        if no_value:
            settings["params"] = {**{key: value for key, value in (settings.get("params") or {}).items() if key not in no_value},
                                  **{key: None for key in no_value if key in evaluator_settings}}
        settings["mapping"] = used_mapping
        before ={**current, "mapping": {key: value for key, value in attached_mapping.items() if value}}
        is_edited = settings != before or bool(new_code)
        if inputs is not None:
            params = settings.get("params") or {}
            notes = _value_notes(name, inputs, used_mapping, params, asked, evaluator_settings, columns or (),
                                 requested_mapping is not None, not needs_values, bool(new_code))
            # The server fills in the settings of the evaluator when an evaluation is attached or edited.
            sent = {**evaluator_settings, **params} if is_edited or not metric else params
            # With code of this call, a value of an earlier one may be meant for other code. Without, it was chosen for this.
            notes += _setting_notes(name, inputs, used_mapping, sent, asked, every_value=bool(new_code))
            if new_code or declared_inputs(details[name]) is None:
                named = [*(used_mapping if requested_mapping is not None else ()), *replaced]
                notes += _unlisted_note(name, inputs, named, {*used_mapping, *given, *asked}, evaluator_settings)
            for note in notes:
                warnings.warn(note, UserWarning, stacklevel=4)
        misplaced = _misplaced_note(config, inputs, evaluator_settings, template.owner == "system")
        if misplaced:
            warnings.warn(misplaced, UserWarning, stacklevel=4)

        if metric:
            selected[name] = metric["id"]
            # Existing attachments are mutable server-side resources.  Reusing an
            # ID without applying a corrected mapping leaves the old column IDs in
            # place and produces zero scored rows.
            if is_edited:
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
    status, error, has_rows = "pending", None, False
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
            partly = []
            for name in stopped:
                state = current.get(str(metrics.get(selected[name], {}).get("column_id")))
                if state in (*_RUNNING, "Completed"):  # the list follows at the next look
                    states[name] = state if state in _RUNNING else "Running"
                elif state == "PartialCompleted":  # the run has ended, and some rows have a result
                    partly.append(name)
            stopped = [name for name in stopped if states[name] not in _RUNNING and name not in partly]
        else:
            partly = []
        if stopped:
            status, error = "failed", f"The run failed: {_states(states, stopped)}"
            break
        waiting = [name for name in names if states[name] != "Completed" and name not in partly]
        if not waiting:
            status, has_rows = "completed", True
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            error = (f"No result after {timeout_s:g} seconds: {_states(states, waiting)}. The platform may still finish the "
                     "run; its scores are then in the dataset. Pass a longer timeout_s to wait for them.")
            break
        yield sleep(min(remaining, poll_interval_s))

    # Never expose stale cells from a previous invocation on failure or timeout. When only some rows broke, their
    # cells have the status "error".
    if has_rows:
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
    if any(stats["no_result"] for stats in summary.per_eval.values()):
        parts = []
        for name in names:
            missing = [row.row_id for row in scored if row.errors[name] is not None]
            if missing:
                more = f" and {len(missing) - 5} more" if len(missing) > 5 else ""
                parts.append(f"{name!r} for {len(missing)} of {len(scored)} rows ({', '.join(missing[:5])}{more})")
        if any(stats["passed"] + stats["failed"] for stats in summary.per_eval.values()):
            status, error = "partial", f"Some rows have no result: {', '.join(parts)}. The others are in the result."
        else:
            status, error = "failed", f"No row has a result: {', '.join(parts)}."
    return EvalRunResult(dataset_id, dataset_name, names, ids, status, scored, summary, error)


def _template_id(page: Any, name: str) -> Optional[str]:
    """The ID of the evaluator with exactly this name on ``page``, an own one first."""
    items = [_as_dict(i) for i in (_as_dict(page).get("items") or [])]
    matches = [i for i in items if i.get("name") == name and _non_empty(i.get("id"))]
    pick = next((i for i in matches if i.get("owner") == "user"), matches[0] if matches else None)
    return None if pick is None else str(pick["id"])


def _found_template(template_id: Optional[str], name: str) -> str:
    if template_id is None:
        raise ScoreTracesError(
            f'eval template "{name}" not found; template names match exactly (see client.evals.templates.list)'
        )
    return template_id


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
            resolved_mapping, facts = _drive(
                _trace_mapping(self, eval_template, template_id, mapping, config, options))
        except (APIError, EvalRunError) as exc:
            if mapping is None:
                raise
            resolved_mapping, facts = dict(mapping), {"notes": (f"The mapping for {eval_template!r} could not be checked: {exc}",)}
        eval_name = config_name if config_name is not None else eval_template
        want = _ConfigWant(
            project_id=project_id,
            template_id=template_id,
            name=eval_name,
            mapping=resolved_mapping,
            config=dict(config) if config is not None else None,
            model=model,
            template_name=eval_template,
            **facts,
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

    def _find_template(self, name: str, options: Optional[RequestOptions]) -> Optional[str]:
        return _template_id(self.templates.list(
            search=name, page_size=100, owner_filter="all", filters={"names": [name]}, options=options), name)

    def _scoring_template(self, name: str, options: Optional[RequestOptions]) -> str:
        return _found_template(self._find_template(name, options), name)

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
            elif want.config is not None and not _same_config(want.as_asked(rd.get("config")), want.config):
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
                config=want.new_config(),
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
        want.warn_about()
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
        """Execute one or more eval templates over a dataset, poll completion, and return per-row scores + summary.

        ``mapping`` gives inputs of the templates their columns, by name or ID. Without it each input takes
        the column with its name. For a parameter of a code evaluator with a text, number or boolean as
        default, such as ``reference=""``, that happens with a warning; without such a column its default
        counts. ``config={"params": {"reference": "..."}}`` sets a value for all rows.

        An evaluation that is attached to the dataset already keeps its settings. ``mapping`` replaces only
        its mapping, and ``config`` only the settings it names, for this run and for later ones.

        ``docs/evaluations.md`` in the repository says what the warnings mean, and lists the known limits.
        """
        dataset = _normalize_uuid_identifier(dataset)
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
            resolved_mapping, facts = await _adrive(
                _trace_mapping(self, eval_template, template_id, mapping, config, options))
        except (APIError, EvalRunError) as exc:
            if mapping is None:
                raise
            resolved_mapping, facts = dict(mapping), {"notes": (f"The mapping for {eval_template!r} could not be checked: {exc}",)}
        eval_name = config_name if config_name is not None else eval_template
        want = _ConfigWant(
            project_id=project_id,
            template_id=template_id,
            name=eval_name,
            mapping=resolved_mapping,
            config=dict(config) if config is not None else None,
            model=model,
            template_name=eval_template,
            **facts,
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

    async def _find_template(self, name: str, options: Optional[RequestOptions]) -> Optional[str]:
        return _template_id(await self.templates.list(
            search=name, page_size=100, owner_filter="all", filters={"names": [name]}, options=options), name)

    async def _scoring_template(self, name: str, options: Optional[RequestOptions]) -> str:
        return _found_template(await self._find_template(name, options), name)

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
            elif want.config is not None and not _same_config(want.as_asked(rd.get("config")), want.config):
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
                config=want.new_config(),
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
        want.warn_about()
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
        dataset = _normalize_uuid_identifier(dataset)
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
