"""Results of a user's own code as values that JSON can hold."""

import math
from typing import Any


def to_builtin(value: Any) -> Any:
    """A numpy scalar or array (or a tensor with the same methods) as Python values."""
    if hasattr(value, "ndim") and callable(getattr(value, "tolist", None)):
        return value.tolist()
    return value


def to_json_value(value: Any) -> Any:
    """``value`` for a JSON body or report. What JSON has no type for becomes text."""
    value = to_builtin(value)
    if isinstance(value, float) and not math.isfinite(value):
        # JSON has no NaN or Infinity: a strict parser refuses the whole document.
        return None
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [to_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): to_json_value(v) for k, v in value.items()}
    return str(value)
