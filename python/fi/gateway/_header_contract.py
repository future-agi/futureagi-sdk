"""The request headers the AgentCC gateway reads, and the formats it reads them in.

agentcc 1.x sent some parameters as headers the gateway never reads (so they did
nothing) and sent the cache TTL as a bare number, which the gateway ignores. Those
parameters are still accepted, so no call signature changes, but they are not sent.
The first time each one is used in a process, the ``agentcc`` logger warns once and
names it.

What the gateway reads per request: ``x-agentcc-trace-id``, ``x-agentcc-session-id``,
``x-agentcc-metadata`` (a JSON object), ``x-agentcc-request-timeout`` (integer
milliseconds), ``x-agentcc-cache-ttl`` (a duration such as ``300s`` or ``10m``),
``x-agentcc-cache-namespace``, ``x-agentcc-cache-force-refresh: true``,
``Cache-Control`` (``no-store``, ``no-cache``) and ``X-Guardrail-Policy``
(``log-only``, ``disabled`` or ``strict``). Fallback, load balancing, routing,
mirroring, gateway retries and guardrail policies are key or organisation
configuration; no header sets them.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, Iterable, Optional

logger = logging.getLogger("agentcc")

HEADER_CACHE_TTL = "x-agentcc-cache-ttl"
HEADER_CACHE_NAMESPACE = "x-agentcc-cache-namespace"
HEADER_CACHE_FORCE_REFRESH = "x-agentcc-cache-force-refresh"
HEADER_CACHE_CONTROL = "Cache-Control"
HEADER_GUARDRAIL_POLICY = "X-Guardrail-Policy"
HEADER_REQUEST_TIMEOUT = "x-agentcc-request-timeout"

GUARDRAIL_MODES = frozenset({"log-only", "disabled", "strict"})
"""The only values the gateway accepts in ``X-Guardrail-Policy``; any other value is a 400."""

_warned: set = set()
_warned_lock = threading.Lock()


def warn_once(key: str, message: str) -> None:
    """Log ``message`` on the ``agentcc`` logger the first time ``key`` is seen in this process."""
    with _warned_lock:
        if key in _warned:
            return
        _warned.add(key)
    logger.warning(message)


def reset_warnings() -> None:
    """Forget which warnings were given, so they are logged again (for tests)."""
    with _warned_lock:
        _warned.clear()


def warn_not_sent(param: str, header: str, hint: str = "") -> None:
    """Warn once that ``param`` is accepted but not sent, because the gateway does not read ``header``."""
    message = f"fi.gateway: {param} is not sent: the AgentCC gateway does not read the {header} header."
    if hint:
        message = f"{message} {hint}"
    warn_once(param, message)


def warn_unsent_request_params(
    *,
    properties: Optional[Dict[str, str]] = None,
    user_id: Optional[str] = None,
    request_id: Optional[str] = None,
) -> None:
    """The per-request parameters that have no gateway reader: accepted, not sent, warned about once."""
    if properties:
        warn_not_sent(
            "properties",
            "x-agentcc-property-*",
            "request_metadata (sent as x-agentcc-metadata) is the per-request attribution the gateway reads.",
        )
    if user_id is not None:
        warn_not_sent(
            "user_id",
            "x-agentcc-user-id",
            "The gateway takes the end user from the request body's user field.",
        )
    if request_id is not None:
        warn_not_sent(
            "request_id",
            "x-agentcc-request-id",
            "The gateway assigns its own request id and returns it in the x-agentcc-request-id response header.",
        )


def warn_ignored_config(owner: str, fields: Iterable[str]) -> None:
    """Warn once per field that a config field has no per-request effect; one message lists the new ones."""
    with _warned_lock:
        new = [f for f in fields if f"{owner}.{f}" not in _warned]
        _warned.update(f"{owner}.{f}" for f in new)
    if new:
        logger.warning(
            "fi.gateway: %s %s has no effect per request and is not sent: the AgentCC gateway reads "
            "these from the key or organisation configuration, not from request headers.",
            owner,
            ", ".join(new),
        )


def _is_plain_number(text: str) -> bool:
    return text.replace(".", "", 1).isdigit()


def cache_ttl_value(value: Any) -> str:
    """``x-agentcc-cache-ttl`` as the gateway parses it: a duration (``300s``, ``10m``, ``1h``).

    A number is seconds and gets an ``s`` (``300`` -> ``"300s"``, ``1.5`` -> ``"1.5s"``), and so does a
    string that is only a number; a bare number does not parse on the gateway and is ignored. Any
    other string (``"10m"``) is sent as given."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return f"{value}s"
    if isinstance(value, float):
        return f"{int(value)}s" if value.is_integer() else f"{value}s"
    text = str(value).strip()
    return f"{text}s" if _is_plain_number(text) else text


def request_timeout_value(value: Any) -> str:
    """``x-agentcc-request-timeout`` as the gateway parses it: whole milliseconds. A float is truncated
    (``30000.5`` -> ``"30000"``); the gateway ignores a value with a decimal point."""
    if isinstance(value, float):
        return str(int(value))
    return str(value)


def reject_per_request_guardrails(owner: str, guardrails: Any) -> None:
    """Fail closed when per-request guardrail policies/rules are passed to ``to_headers()``.

    The AgentCC gateway does not accept guardrail policy IDs or inline rules via request
    headers (they are configured on the key or organisation). Silently dropping them would
    dispatch the request under default rules instead of the requested guardrails.
    """
    if guardrails is not None:
        raise ValueError(
            f"fi.gateway: {owner}.guardrails cannot be sent per request: the AgentCC gateway "
            "configures guardrail policies on the key or organisation, not via request headers. "
            "Use guardrail_policy with one of 'disabled', 'log-only', or 'strict' for a supported "
            "mode override."
        )


def guardrail_policy_headers(value: Any, param: str) -> Dict[str, str]:
    """``X-Guardrail-Policy`` for one of the gateway's modes; reject unsupported values.

    The gateway accepts only ``log-only``, ``disabled``, or ``strict`` in ``X-Guardrail-Policy``
    (honoured only when the key allows policy overrides; otherwise the gateway answers 403).
    Policy IDs cannot be selected per request, so any other value raises ``ValueError`` before
    provider dispatch instead of silently falling back to default rules.
    """
    if isinstance(value, str) and value in GUARDRAIL_MODES:
        return {HEADER_GUARDRAIL_POLICY: value}
    modes = ", ".join(sorted(GUARDRAIL_MODES))
    raise ValueError(
        f"fi.gateway: unsupported {param}={value!r}: the AgentCC gateway accepts only a guardrail "
        f"mode per request ({modes}); per-request guardrail policy IDs are not supported and must "
        "be configured on the key or organisation."
    )
