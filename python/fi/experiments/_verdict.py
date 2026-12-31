"""How the runners and the reporters read a score, a verdict or an error of a user's own code.

Pass, Passed, Fail and Failed are the words of the platform. A value that says neither, such as ``None``,
"N/A" or "running", is no result: it does not pass, it does not fail, and it is not a score of 0.
"""

from __future__ import annotations

import json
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


# Any other text that a task returns as its status, such as "archived", is a field of its answer.
_FAILED = frozenset({
    "failed", "fail", "failure", "error", "errored", "stopped", "cancelled", "canceled", "timeout",
    # Not ended, so there is no result to judge.
    "running", "pending", "queued", "processing", "not_started", "notstarted",
})


def task_status(status: Any, error: Any) -> tuple[str, str | None]:
    """``completed``, ``failed`` or ``skipped`` for the ``status`` and ``error`` that a task returned, and the error text.

    A status of the task's own counts first. Without one an error means failed, but not an empty one:
    ``{"output": ..., "error": ""}`` is a usual form of a good answer.
    """
    word = status.strip().lower() if isinstance(status, str) else ""
    error = to_single(error)
    if isinstance(error, BaseException):
        text: str | None = f"{type(error).__name__}: {error}"
    elif isinstance(error, str):
        text = error if error.strip() else None
    else:
        plain = to_json_value(error)
        text = json.dumps(plain) if plain else None
    if word in _FAILED:
        return "failed", text or f'The task returned the status "{status}".'
    if word in ("skipped", "skip"):
        return "skipped", text
    return "completed" if word == "completed" or text is None else "failed", text
