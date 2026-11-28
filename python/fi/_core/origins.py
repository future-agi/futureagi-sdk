"""Host checks for the platform origin guard."""

from __future__ import annotations

import httpx

from fi._core.loopback import is_loopback_host

FUTURE_AGI_ZONE = "futureagi.com"


def ascii_host(url: httpx.URL) -> str:
    """The host httpx connects to, lower-case ASCII (IDNA), without a trailing dot."""
    host = url.raw_host.decode("ascii", "replace").lower()
    return host[:-1] if host.endswith(".") else host


def display_host(url: httpx.URL) -> str:
    """``host[:port]`` for messages: not the path, not a credential."""
    host = ascii_host(url)
    host = f"[{host}]" if ":" in host else host
    return f"{host}:{url.port}" if url.port is not None else host


def is_loopback(host: str) -> bool:
    return is_loopback_host(host)


def in_future_agi_zone(host: str) -> bool:
    return host == FUTURE_AGI_ZONE or host.endswith("." + FUTURE_AGI_ZONE)
