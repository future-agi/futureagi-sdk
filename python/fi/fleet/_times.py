"""Reading the times of log entries, which each server and each caller may write in another way."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from pydantic import TypeAdapter, ValidationError

_TIMES: TypeAdapter[datetime] = TypeAdapter(datetime)


def time_of(value: Any) -> Optional[datetime]:
    """``value`` as a moment; without an offset it is UTC. ``None`` when it is not a time."""
    try:
        found = _TIMES.validate_python(value)
    except ValidationError:
        return None
    return found if found.tzinfo is not None else found.replace(tzinfo=timezone.utc)
