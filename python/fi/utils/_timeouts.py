"""Time limits of the ``httpx`` clients."""

from __future__ import annotations

from typing import Any

import httpx

from fi.utils.constants import MAX_CONNECT_TIMEOUT


def limit_connect(timeout: Any) -> Any:
    """``timeout`` in seconds as an ``httpx.Timeout`` that gives opening the connection at most
    ``MAX_CONNECT_TIMEOUT`` of them. Any other value, such as a caller's own ``httpx.Timeout``, is kept."""
    if not isinstance(timeout, (int, float)):
        return timeout
    return httpx.Timeout(timeout, connect=min(timeout, MAX_CONNECT_TIMEOUT))
