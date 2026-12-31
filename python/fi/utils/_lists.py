"""List arguments of the hand-written clients."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, List, Optional

from pydantic import BaseModel


def as_list(value: Any) -> List[Any]:
    """The items of a list argument. A value given on its own is a list of one: ``list()`` would split a text into
    its letters and an object (a mapping or a pydantic model) into its fields. A pydantic model with an ``__iter__`` of
    its own holds a list."""
    if value is None:
        raise TypeError("A list is needed, not None.")
    if isinstance(value, (str, bytes, Mapping)):
        return [value]
    if isinstance(value, BaseModel) and type(value).__iter__ is BaseModel.__iter__:
        return [value]
    try:
        items = iter(value)
    except TypeError:
        return [value]
    return list(items)


def one_list(**given: Any) -> Optional[List[Any]]:
    """The list given under one of several names. Two at once raise, because only one of them could be sent."""
    names = [name for name, value in given.items() if value is not None]
    if len(names) > 1:
        raise ValueError(f"Give only one of {' and '.join(names)}.")
    return as_list(given[names[0]]) if names else None
