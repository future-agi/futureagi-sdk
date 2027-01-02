"""Results of a user's own code as values that JSON can hold."""

import dataclasses
import math
from typing import Any, Callable


def to_builtin(value: Any) -> Any:
    """A numpy scalar or array (or a tensor with the same methods) as Python values."""
    if hasattr(value, "ndim") and callable(getattr(value, "tolist", None)):
        return value.tolist()
    return value


def to_single(value: Any) -> Any:
    """Like ``to_builtin``, with the element of an array that has only one, as a model returns for one input."""
    is_array = bool(getattr(value, "ndim", 0))
    value = to_builtin(value)
    while is_array and isinstance(value, list) and len(value) == 1:
        value = value[0]
    return value


def refuse(value: Any) -> Any:
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _fields(value: Any) -> Any:
    """The fields of a pydantic model or a dataclass, else ``value`` itself."""
    if isinstance(value, type):
        return value
    if callable(getattr(value, "model_dump", None)):
        try:
            return value.model_dump(mode="json")
        except Exception:  # noqa: BLE001 - a field that pydantic cannot turn into JSON, or another signature
            return value.model_dump()
    if dataclasses.is_dataclass(value):
        return {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
    return value


def to_json_value(value: Any, other: Callable[[Any], Any] = str) -> Any:
    """``value`` for a JSON body or report. ``other`` gets what JSON has no type for: ``str`` or ``refuse``."""
    value = to_builtin(value)
    if isinstance(value, float) and not math.isfinite(value):
        # JSON has no NaN or Infinity: a strict parser refuses the whole document.
        return None
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if type(value).__name__ in ("NAType", "NaTType"):  # pandas.NA and pandas.NaT
        return None
    if isinstance(value, (list, tuple)):
        return [to_json_value(item, other) for item in value]
    if isinstance(value, dict):
        return {_key(key, other): to_json_value(item, other) for key, item in value.items()}
    fields = _fields(value)
    if isinstance(fields, (dict, list, tuple, bool, int, float, str)):
        return to_json_value(fields, other)
    return other(value)


def _key(key: Any, other: Callable[[Any], Any]) -> Any:
    key = to_builtin(key)
    # json.dumps writes these keys itself.
    return key if other is refuse and (key is None or isinstance(key, (str, int, float))) else other(key)
