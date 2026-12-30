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
    limited = httpx.Timeout(timeout, connect=timeout if limit is None else min(timeout, limit))
    # Read by ``for_call``: what the caller gave, before the limit.
    limited.seconds, limited.connect_limit = timeout, limit  # type: ignore[attr-defined]
    return limited


def for_call(timeout: Any, client_timeout: Any) -> Any:
    """The ``timeout`` of one call of a client made with ``client_timeout``. When the call brings a number, the
    client's own connect limit, such as the one of ``httpx.Timeout(60, connect=30)``, goes on holding."""
    seconds = getattr(timeout, "seconds", timeout)
    if not isinstance(seconds, (int, float)):
        return timeout
    if isinstance(client_timeout, (int, float)):
        return limit_connect(seconds)
    return limit_connect(seconds, getattr(client_timeout, "connect_limit", getattr(client_timeout, "connect", None)))


def seconds_and_connect_limit(timeout: Any) -> tuple[float, float | None]:
    """The seconds to wait for an answer and for the connection, from a number or a caller's ``httpx.Timeout``."""
    if not isinstance(timeout, httpx.Timeout):
        return float(timeout), MAX_CONNECT_TIMEOUT
    if timeout.read is None:
        raise ValueError("timeout needs a read limit")
    return float(timeout.read), timeout.connect
