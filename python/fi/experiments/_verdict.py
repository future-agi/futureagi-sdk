"""How the runners and the reporters read a score, a verdict or an error of a user's own code.

Pass, Passed, Fail and Failed are the words of the platform. A value that says neither, such as ``None``,
"N/A" or "running", is no result: it does not pass, it does not fail, and it is not a score of 0.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from enum import Enum
from numbers import Number
from typing import Any

from fi.utils._json_values import to_json_value, to_single

_WORDS = {"pass": True, "passed": True, "true": True, "fail": False, "failed": False, "false": False}


def read_verdict(value: Any) -> bool | None:
    """True for a pass, False for a fail, None for no result."""
    value = to_single(value)
    if isinstance(value, str):
        return _WORDS.get(value.strip().lower())
    if isinstance(value, (bool, int, float)) and value in (0, 1):
        return bool(value)
    return None


def read_score(value: Any) -> float | None:
    """The number of a score, 1.0 or 0.0 for a verdict, None for no result.

    ``{"score": ..., "passed": ...}`` is read by its score. Without one, or with None, its verdict counts.
    """
    value = to_single(value)
    if isinstance(value, dict):
        score = to_single(value.get("score"))
        return read_score(read_verdict(value.get("passed")) if score is None else score)
    if isinstance(value, (int, float)):
        return float(value)
    verdict = read_verdict(value)
    return None if verdict is None else float(verdict)


# The states without an answer, in lower case and without blanks, "_" and "-". Any other text that a task returns as its
# status, such as "archived", is a part of its answer. runExperiment has the same words; both tests read
# python/tests/fixtures/returned_answers.json.
_FAILED = frozenset({
    "failed", "fail", "failure", "error", "errored", "stopped", "cancelled", "canceled", "cancelling", "timeout",
    "timedout", "aborted", "expired", "incomplete",
    # Not ended, so there is no result to judge.
    "running", "inprogress", "pending", "queued", "processing", "notstarted", "requiresaction",
})


# The keys that name the output beside it. The runners read "response" and "result" like "output".
_OUTPUT = frozenset({"output", "response", "result"})


def returned_status(answer: Any) -> tuple[str, str | None, bool]:
    """``completed``, ``failed`` or ``skipped`` for what a task returned, the error text, and whether its ``status`` says so.

    An exception that is returned means failed, as one that is raised. Else only a dict is read. Its ``status`` is the
    one of the row only beside the output (``output``, ``response`` or ``result``) or an error. Alone it is a part of the
    answer: ``{"status": "pending", "order_id": 5}`` is what a task that looks up an order found, and is judged as usual.
    """
    if isinstance(answer, BaseException):
        return "failed", exception_text(answer), False
    if not isinstance(answer, Mapping):
        return "completed", None, False
    has_error = _error_text(answer.get("error")) is not None
    is_state = "status" in answer and (has_error or not _OUTPUT.isdisjoint(answer))
    return (*task_status(answer.get("status") if is_state else None, answer.get("error")), is_state)


def task_status(status: Any, error: Any) -> tuple[str, str | None]:
    """``completed``, ``failed`` or ``skipped`` for the ``status`` and ``error`` that a task returned, and the error text.

    A status of the task's own counts first: with ``completed`` the row is completed, also with an error. Without one an
    error means failed, but not an empty one: ``{"output": ..., "error": ""}`` is a usual form of a good answer.
    """
    status = status.value if isinstance(status, Enum) else status
    word = re.sub(r"[\s_-]+", "", status.lower()) if isinstance(status, str) else ""
    text = _error_text(error)
    if word in _FAILED:
        return "failed", text or f"The task returned the status {json.dumps(status, ensure_ascii=False)}."
    if word in ("skipped", "skip"):
        return "skipped", text
    return "completed" if word == "completed" or text is None else "failed", text


def exception_text(error: BaseException) -> str:
    """``Type: message``, or only the type of an exception without a message."""
    message = str(error)
    return f"{type(error).__name__}: {message}" if message else type(error).__name__


def _error_text(error: Any) -> str | None:
    """The text of an error that a task returned. None for an empty one: None, False, 0, NaN, a blank text, [] or {}."""
    error = to_single(error)
    if isinstance(error, BaseException):
        return exception_text(error)
    if isinstance(error, str):
        return error if error.strip() else None
    if isinstance(error, Number) and (error == 0 or error != error):
        return None
    plain = error if isinstance(error, (bool, int, float)) else to_json_value(error)
    if isinstance(plain, dict) and isinstance(plain.get("message"), str) and plain["message"]:
        return plain["message"]
    return json.dumps(plain, ensure_ascii=False, separators=(",", ":")) if plain else None
