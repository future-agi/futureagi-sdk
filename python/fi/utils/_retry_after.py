"""The ``Retry-After`` response header, read the same way by every client."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


def retry_after_seconds(value: str | None, *, past: float | None = None, latest: float | None = None) -> float | None:
    """Seconds to wait for a ``Retry-After`` of delta-seconds or an HTTP-date, or ``None`` when it is absent or
    unreadable. A date in the past gives ``past``: it says nothing when the clock here is ahead of the server's. A
    date more than ``latest`` seconds ahead gives ``None``."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        pass
    else:
        return seconds if math.isfinite(seconds) and seconds >= 0 else None
    try:
        target = parsedate_to_datetime(raw)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        seconds = (target - datetime.now(timezone.utc)).total_seconds()
        if seconds <= 0:
            return past
        return None if latest is not None and seconds > latest else seconds
    except (TypeError, ValueError, OverflowError):
        return None
