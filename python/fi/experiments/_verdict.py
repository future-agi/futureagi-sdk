"""How the runner and the reporters read a score or a verdict of a user's own code.

Pass, Passed, Fail and Failed are the words of the platform. A value that says neither, such as ``None``,
"N/A" or "running", is no result: it does not pass, it does not fail, and it is not a score of 0.
"""

from __future__ import annotations

from typing import Any

from fi.utils._json_values import to_single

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
