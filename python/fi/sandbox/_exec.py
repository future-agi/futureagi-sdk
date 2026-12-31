"""The answer to a sandbox command: server-sent events (``started``, ``stdout``, ``stderr``, ``exit``) or one JSON record."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Tuple

import httpx

from fi.platform import RequestOptions

# The service stops a command at its time limit and then reports it, so its answer can come after that limit.
_ANSWER_MARGIN_SECONDS = 30.0


@dataclass(frozen=True)
class ExecResult:
    """How a sandbox command ended. It succeeded only when ``exit_code == 0``.

    A command that was killed, for example because memory ran out, has either ``exit_code`` 137 or no exit code (None)
    with ``signal`` set, such as ``SIGKILL``. ``exit_code == 0`` is false in both cases. ``exit_code`` is None too when
    the command never started or its end could not be read; ``error`` then says why. ``timed_out`` and ``cancelled`` say
    that the service stopped it, ``truncated`` that output over the limit was dropped. ``raw`` is the closing record as
    the service sent it.
    """

    stdout: str = ""
    stderr: str = ""
    exit_code: Optional[int] = 0
    raw: Dict[str, Any] = field(default_factory=dict)
    signal: Optional[str] = None
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False
    duration_ms: Optional[int] = None
    error: Optional[str] = None
    exec_id: Optional[str] = None


class ExecAnswer(NamedTuple):
    """``result`` is complete when ``ended``. ``failure`` is the service's message when it failed after the command
    started, and ``started`` tells a cut answer from one that is not about a command at all."""

    result: ExecResult
    started: bool
    ended: bool
    failure: Optional[str] = None


def read_exec_answer(payload: Any) -> ExecAnswer:
    if isinstance(payload, Mapping):
        ended = any(name in payload for name in ("exit_code", "exitCode", "code"))
        result = _closing_record(payload, stdout=payload.get("stdout"), stderr=payload.get("stderr"))
        return ExecAnswer(result, started=True, ended=ended)
    output: Dict[str, List[str]] = {"stdout": [], "stderr": []}
    exec_id: Optional[str] = None
    closing: Optional[Mapping[str, Any]] = None
    failure: Optional[str] = None
    started = False
    for event, data in _events(payload if isinstance(payload, str) else ""):
        started = started or event in ("started", "stdout", "stderr", "exit", "error")
        if event in output:
            output[event].append(str(data.get("data") or ""))
        elif event == "started":
            exec_id = data.get("execId")
        elif event == "exit":
            closing = data
        elif event == "error":
            failure = str(data.get("message") or "no reason given")
    result = _closing_record(closing or {}, stdout="".join(output["stdout"]), stderr="".join(output["stderr"]))
    return ExecAnswer(replace(result, exec_id=exec_id), started=started, ended=closing is not None, failure=failure)


def exec_options(client: Any, options: Optional[RequestOptions], timeout_seconds: Any) -> Optional[RequestOptions]:
    """``options`` with room for a command of ``timeout_seconds``. A time limit in ``options``, and a longer one of
    the client, stay as they are."""
    if (options is not None and options.timeout is not None) or not isinstance(timeout_seconds, (int, float)):
        return options
    limit = timeout_seconds + _ANSWER_MARGIN_SECONDS
    current = getattr(getattr(client._transport, "config", None), "timeout", None)
    if isinstance(current, httpx.Timeout):
        current = current.read
    if current is None or current >= limit:
        return options
    return replace(options or RequestOptions(), timeout=limit)


def _closing_record(record: Mapping[str, Any], *, stdout: Any, stderr: Any) -> ExecResult:
    code = next((record[name] for name in ("exit_code", "exitCode", "code") if record.get(name) is not None), None)
    try:
        exit_code = None if code is None else int(code)
    except (TypeError, ValueError):
        exit_code = None
    return ExecResult(
        stdout=str(stdout or ""),
        stderr=str(stderr or ""),
        exit_code=exit_code,
        raw=dict(record),
        signal=record.get("signal"),
        timed_out=bool(record.get("timedOut")),
        cancelled=bool(record.get("cancelled")),
        truncated=bool(record.get("truncated")),
        duration_ms=record.get("durationMs"),
        error=record.get("error"),
        exec_id=record.get("execId"),
    )


def _events(text: str) -> Iterator[Tuple[str, Dict[str, Any]]]:
    """Name and data of each complete event. Only CR and LF end a line: the output can hold U+2028 and the like."""
    name, data = "", []
    for line in re.split(r"\r\n|\r|\n", text)[:-1]:  # what follows the last line end is not a line
        field_name, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field_name == "event":
            name = value
        elif field_name == "data":
            data.append(value)
        elif not line:
            try:
                record = json.loads("\n".join(data))
            except ValueError:
                record = None
            if isinstance(record, dict):
                yield name, record
            name, data = "", []
