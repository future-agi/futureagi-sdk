"""Which cells of a dataset hold the result of an evaluation, and which of them have none."""

from __future__ import annotations

from typing import Any

# Columns with the results of evaluations. Those with their reasons keep the text of a failed one: it says why.
_RESULT_SOURCES = frozenset({"evaluation", "experiment_evaluation", "optimisation_evaluation"})
_TYPED = frozenset({"boolean", "integer", "float", "datetime", "json", "array"})


def _text(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip().lower()


def is_result_column(source: Any) -> bool:
    return _text(source) in _RESULT_SOURCES


def stored_result(value: Any, status: Any, source: Any, data_type: Any) -> Any:
    """The value of a cell, or None in a column of results when the cell has no result.

    An evaluation that failed, was stopped or runs has a sentence there, or the result of an earlier run: only its
    status tells. One that was skipped has "N/A", which can be a choice in a column of texts.
    """
    if not is_result_column(source):
        return value
    if (_text(status) or "pass") != "pass":
        return None
    if _text(data_type) in _TYPED and isinstance(value, str) and value.strip() in ("", "error", "N/A"):
        return None
    return value
