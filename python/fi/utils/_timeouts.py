"""Time limits of the ``httpx`` clients."""

from __future__ import annotations

from typing import Any

import httpx

from fi.utils.constants import MAX_CONNECT_TIMEOUT


def limit_connect(timeout: Any, limit: float | None = MAX_CONNECT_TIMEOUT) -> Any:
    """``timeout`` in seconds as an ``httpx.Timeout`` that gives opening the connection at most ``limit`` of them.
    Any other value, such as a caller's own ``httpx.Timeout``, is kept."""
    if not isinstance(timeout, (int, float)):
        return timeout
    return httpx.Timeout(timeout, connect=timeout if limit is None else min(timeout, limit))


def seconds_and_connect_limit(timeout: Any) -> tuple[float, float | None]:
    """The seconds to wait for an answer and for the connection, from a number or a caller's ``httpx.Timeout``."""
    if not isinstance(timeout, httpx.Timeout):
        return float(timeout), MAX_CONNECT_TIMEOUT
    if timeout.read is None:
        raise ValueError("timeout needs a read limit")
    return float(timeout.read), timeout.connect
