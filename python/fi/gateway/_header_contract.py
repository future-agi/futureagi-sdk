"""The request headers the AgentCC gateway reads, and the formats it reads them in.

agentcc 1.x sent some parameters as headers the gateway never reads (so they did
nothing) and sent the cache TTL as a bare number, which the gateway ignores. Those
parameters are still accepted, so no call signature changes, but they are not sent.
The first time each one is used in a process, the ``agentcc`` logger warns once and
names it.

What the gateway reads per request: ``x-agentcc-trace-id``, ``x-agentcc-session-id``,
``x-agentcc-metadata`` (a JSON object), ``x-agentcc-request-timeout`` (whole
milliseconds, at least 1), ``x-agentcc-cache-ttl`` (a duration such as ``300s`` or ``10m``),
``x-agentcc-cache-namespace``, ``x-agentcc-cache-force-refresh: true``,
``Cache-Control`` (``no-store``, ``no-cache``) and ``X-Guardrail-Policy``
(``log-only``, ``disabled`` or ``strict``; a request's ``guardrail_policy`` that is not
one of these raises ValueError before anything is sent). Fallback, load balancing, routing,
mirroring, gateway retries and guardrail policies are key or organisation
configuration; no header sets them.
"""

from __future__ import annotations

import logging
import math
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
"""The only values the gateway accepts in ``X-Guardrail-Policy``. The gateway first answers 403 to a key that may
not override the guardrail policy. It evaluates the mode, and answers 400 for a value outside these, only when
guardrails apply to the request (static rules, or a key allowed to override the policy)."""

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
    (``30000.5`` -> ``"30000"``); the gateway ignores a value with a decimal point. Requests use
    ``request_timeout_headers``, which also leaves out values the gateway would ignore."""
    if isinstance(value, float):
        return str(int(value))
    return str(value)


def request_timeout_millis(value: Any) -> Optional[int]:
    """``value`` as whole milliseconds of at least 1, or None when the gateway would ignore it.

    A number, or a string holding only a number (``"30000"``), is milliseconds; a fraction is truncated
    (``30000.7`` -> ``30000``). A bool, a string with a unit (``"30s"``) or any other text, a value below 1
    and a value that is not finite give None."""
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        text = str(value).strip()
        if not _is_plain_number(text):
            return None
        value = text
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 1:
        return None
    return value if isinstance(value, int) else int(number)


def request_timeout_headers(value: Any, param: str = "request_timeout") -> Dict[str, str]:
    """``x-agentcc-request-timeout`` for a timeout in whole milliseconds; a value the gateway ignores is not
    sent, with a warning.

    The gateway reads the header as whole milliseconds of at least 1 (``30000`` is 30 seconds) and ignores
    anything else: a string with a unit such as ``"30s"``, a bool, or a value below 1 (``0.5`` truncates
    to ``0``). Such a value is not sent and the ``agentcc`` logger warns once. The request still goes
    ahead, and a timeout header from a lower layer (``default_headers`` or the ``GatewayConfig``
    timeout) still applies."""
    millis = request_timeout_millis(value)
    if millis is not None:
        return {HEADER_REQUEST_TIMEOUT: str(millis)}
    warn_once(
        f"{param}:not-milliseconds",
        f"fi.gateway: {param} is not sent: the AgentCC gateway reads x-agentcc-request-timeout as whole "
        'milliseconds of at least 1 (such as 30000) and ignores a string with a unit (such as "30s"), '
        "a bool or a value below 1.",
    )
    return {}


def guardrail_policy_headers(value: Any, param: str) -> Dict[str, str]:
    """``X-Guardrail-Policy`` for one of the gateway's modes; anything else is not sent, with a warning.

    Used by ``create_headers``, which builds a header dict and sends nothing itself. A request's own
    ``guardrail_policy`` goes through ``request_guardrail_policy_headers`` instead, which raises.

    Policy ids cannot be chosen per request (they are set on the key or organisation). The gateway
    honours a mode only for a key that allows policy overrides, and first answers 403 to a key that
    does not. It evaluates the mode, and answers 400 for a value that is not one, only when guardrails
    apply to the request (static rules, or a key allowed to override the policy)."""
    if isinstance(value, str) and value in GUARDRAIL_MODES:
        return {HEADER_GUARDRAIL_POLICY: value}
    warn_once(
        f"{param}:not-a-mode",
        f"fi.gateway: {param} is not sent: the AgentCC gateway accepts only a guardrail mode per request "
        "(X-Guardrail-Policy: log-only, disabled or strict); guardrail policies are set on the key or organisation.",
    )
    return {}


def request_guardrail_policy_headers(value: Any, param: str = "guardrail_policy") -> Dict[str, str]:
    """``X-Guardrail-Policy`` for a request's ``guardrail_policy``; a value that is not a mode raises ValueError.

    The request is refused before anything is sent. Leaving the header out instead would let an
    ``X-Guardrail-Policy`` from ``default_headers`` (such as ``disabled``) go out in its place, so the call
    would run under a policy the caller did not ask for (sent as given, the value can get a 400 from the
    gateway, see ``GUARDRAIL_MODES``). Every call raises (no once-per-process warning). The message names the modes and not the
    value given."""
    if isinstance(value, str) and value in GUARDRAIL_MODES:
        return {HEADER_GUARDRAIL_POLICY: value}
    raise ValueError(
        f"fi.gateway: {param} must be one of 'log-only', 'disabled' or 'strict' (lowercase), the guardrail modes "
        "the AgentCC gateway accepts in X-Guardrail-Policy; the value given is not one of them, so no request was "
        "sent. Guardrail policies are set on the key or organisation, not per request."
    )
