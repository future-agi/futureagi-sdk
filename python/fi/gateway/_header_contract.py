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
(``log-only``, ``disabled`` or ``strict``). From v1.68.0 it also reads
``x-agentcc-request-id``, ``x-agentcc-session-name``, ``x-agentcc-session-path``
and ``x-agentcc-property-<name>``, which it records in the request's metadata, and
the ``fallback``, ``retry`` and ``mirror`` sections of ``x-agentcc-config`` (JSON),
which it applies to chat completions only. An older gateway ignores these. Load
balancing, conditional routing and guardrail policies are key or organisation
configuration; no header sets them.

The gateway answers 400 to a value outside its limits, so such a value is brought to
the limit or left out here, with one warning. A value of the wrong type is left out
the same way: it does not fail the request.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
from collections.abc import Iterable as IterableABC
from collections.abc import Mapping
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("agentcc")

HEADER_CACHE_TTL = "x-agentcc-cache-ttl"
HEADER_CACHE_NAMESPACE = "x-agentcc-cache-namespace"
HEADER_CACHE_FORCE_REFRESH = "x-agentcc-cache-force-refresh"
HEADER_CACHE_CONTROL = "Cache-Control"
HEADER_GUARDRAIL_POLICY = "X-Guardrail-Policy"
HEADER_REQUEST_TIMEOUT = "x-agentcc-request-timeout"
HEADER_CONFIG = "x-agentcc-config"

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


def tracking_headers(
    *,
    request_id: Optional[str] = None,
    session_name: Optional[str] = None,
    session_path: Optional[str] = None,
    properties: Optional[Dict[str, str]] = None,
    user_id: Optional[str] = None,
) -> Dict[str, str]:
    """The headers of the parameters the gateway records in the request's metadata, without the spaces
    around a value, which a header cannot hold. None and ``""`` are not sent. ``user_id`` is accepted and
    not sent; it logs a warning."""
    headers: Dict[str, str] = {}

    def add(param: str, header: str, value: Any, limit: int) -> None:
        if value is None or not str(value):
            return
        text = str(value).strip()
        if text and text.isascii() and text.isprintable() and len(text) <= limit:
            headers[header] = text
        else:
            warn_once(
                param,
                f"fi.gateway: {param} is not sent: the gateway takes 1 to {limit} printable ASCII "
                "characters. request_metadata takes any text.",
            )

    add("request_id", "x-agentcc-request-id", request_id, 255)
    add("session name", "x-agentcc-session-name", session_name, 255)
    add("session path", "x-agentcc-session-path", session_path, 1024)
    try:
        labels = {str(name): value for name, value in dict(properties or {}).items()}
    except (TypeError, ValueError):
        labels = {}
        warn_once("properties", "fi.gateway: properties is not sent: it takes a dict of names and values.")
    for name, value in labels.items():
        if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name):
            add(f"properties[{name!r}]", f"x-agentcc-property-{name.lower()}", value, 1024)
        else:
            warn_once(
                f"properties[{name!r}]",
                f"fi.gateway: properties[{name!r}] is not sent: a name is 1 to 64 letters, digits, '-', '_' or '.'.",
            )
    if user_id is not None:
        warn_once(
            "user_id",
            "fi.gateway: user_id is not sent. Use the user parameter: the gateway takes the end user from "
            "the request body.",
        )
    return headers


MAX_RETRIES = 4
MAX_RETRY_DELAY_SECONDS = 60.0
MAX_FALLBACK_TARGETS = 15


def _at_most(owner: str, field: str, value: float, limit: float) -> float:
    if value <= limit:
        return value
    warn_once(f"{owner}.{field}>", f"fi.gateway: {owner}.{field}={value} is sent as {limit}, the most the gateway takes.")
    return limit


def _is_number(value: Any, low: float, high: float) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high


def _target(model: Any, provider: Any) -> Optional[Dict[str, str]]:
    """One model and provider as the gateway takes them, or None when it would refuse them."""
    for text, limit in ((model, 256), (provider, 128)):
        if text is not None and not (isinstance(text, str) and text.strip() and text.isprintable() and len(text.encode()) <= limit):
            return None
    if "/" in (provider or "") or not (model or provider):
        return None
    return {key: text for key, text in (("model", model), ("provider", provider)) if text}


def as_list(value: Any) -> List[Any]:
    """``value`` as a list: nothing for None, and a single model name, dict or number as the only entry."""
    if value is None:
        return []
    return [value] if isinstance(value, (str, Mapping)) or not isinstance(value, IterableABC) else list(value)


def _status_codes(owner: str, field: str, codes: Any) -> Dict[str, Any]:
    if codes is None:
        return {}
    listed = as_list(codes)
    if len(listed) <= 32 and all(isinstance(code, int) and 400 <= code <= 599 for code in listed):
        return {"on_status_codes": listed}
    warn_once(
        f"{owner}.{field}", f"fi.gateway: {owner}.{field} is not sent: the gateway takes up to 32 codes from 400 to 599."
    )
    return {}


def fallback_section(
    owner: str, targets: Iterable[Tuple[Optional[str], Optional[str]]], status_codes: Optional[Iterable[int]]
) -> Dict[str, Any]:
    """``fallback`` of ``x-agentcc-config`` from (model, provider) pairs; empty when there is no target.
    ``status_codes`` is None when the caller chose none: the gateway's or organisation's list then applies."""
    entries = [_target(model, provider) for model, provider in targets]
    usable = [entry for entry in entries if entry]
    if len(usable) < len(entries):
        warn_once(
            f"{owner}.fallback.targets",
            f"fi.gateway: a target of {owner}.fallback is not sent: it needs a model of up to 256 characters or a "
            "provider without '/' of up to 128.",
        )
    if not usable:
        return {}
    kept = usable[: int(_at_most(owner, "number of fallback targets", len(usable), MAX_FALLBACK_TARGETS))]
    return {"targets": kept, **_status_codes(owner, "fallback.on_status_codes", status_codes)}


def retry_section(
    owner: str,
    max_retries: Any,
    status_codes: Optional[Iterable[int]],
    delays: Optional[Tuple[float, float]],
) -> Dict[str, Any]:
    """``retry`` of ``x-agentcc-config``. ``delays`` is (backoff_factor, backoff_max) in seconds with the
    meaning they have in this client: the first delay, doubled on each retry, up to the second. None
    leaves the delays to the gateway."""
    if not _is_number(max_retries, 0, math.inf):
        warn_once(
            f"{owner}.retry.max_retries",
            f"fi.gateway: {owner}.retry is not sent: max_retries={max_retries!r} is not a number from 0.",
        )
        return {}
    section = _status_codes(owner, "retry.on_status_codes", status_codes)
    section["max_retries"] = int(_at_most(owner, "retry.max_retries", max_retries, MAX_RETRIES))
    if delays is not None and not all(_is_number(delay, 0, math.inf) for delay in delays):
        warn_once(
            f"{owner}.retry.backoff",
            f"fi.gateway: {owner}.retry.backoff_factor and backoff_max are not sent: {delays!r} are not both numbers from 0.",
        )
    elif delays is not None:
        first, longest = (
            _at_most(owner, f"retry.{name}", delay, MAX_RETRY_DELAY_SECONDS)
            for name, delay in zip(("backoff_factor", "backoff_max"), delays)
        )
        section.update(backoff="exponential", multiplier=2, initial_delay=first, max_delay=longest)
    return section


def mirror_section(owner: str, enabled: bool, model: Any, provider: Any, sample_rate: Any) -> Dict[str, Any]:
    """``mirror`` of ``x-agentcc-config``; empty when there is nothing the gateway can mirror to."""
    if not enabled:
        return {"enabled": False}
    target = _target(model, provider)
    if target is None or not _is_number(sample_rate, 0, 1):
        warn_once(
            f"{owner}.mirror",
            f"fi.gateway: {owner}.mirror is not sent: it needs a target_model of up to 256 characters or a "
            "target_provider without '/' of up to 128, and a sample_rate from 0 to 1.",
        )
        return {}
    return {"enabled": True, "sample_rate": sample_rate, **{f"target_{key}": text for key, text in target.items()}}


def config_headers(**sections: Dict[str, Any]) -> Dict[str, str]:
    """``x-agentcc-config`` with the sections that hold something; no header when none does."""
    held = {name: section for name, section in sections.items() if section}
    return {HEADER_CONFIG: json.dumps(held, separators=(",", ":"))} if held else {}


def headers_for_request(headers: Dict[str, str], method: str, path: str, stream: bool) -> Dict[str, str]:
    """The headers of a client's config for one request: without the sections of ``x-agentcc-config`` the
    gateway does not apply to it, each with one warning. It applies them to chat completions only, and it
    mirrors no streamed answer."""
    is_chat = path.endswith("/chat/completions")
    idle = ("mirror",) if is_chat and stream else () if is_chat else ("fallback", "retry", "mirror")
    try:
        sections = dict(json.loads(headers.get(HEADER_CONFIG, "{}")))
    except (AttributeError, TypeError, ValueError):  # a config class of the caller's own: sent as given
        return headers
    dropped = {name: sections.pop(name) for name in idle if name in sections}
    if not dropped:
        return headers
    reason = "with stream=True: the gateway does not mirror a streamed answer"
    if not is_chat:
        reason = f"with {path}: the gateway applies it to chat completions only"
    for name, section in dropped.items():
        # A GET calls no model, and nothing is lost of a mirror that is switched off.
        if method == "POST" and section != {"enabled": False}:
            warn_once(f"config.{name} {is_chat}", f"fi.gateway: {name} of the client's config is not sent {reason}.")
    others = {name: value for name, value in headers.items() if name != HEADER_CONFIG}
    return {**others, **config_headers(**sections)}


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
    other string (``"10m"``) is sent as given. A text that is no duration logs a warning."""
    if isinstance(value, bool):
        text = str(value)
    elif isinstance(value, int):
        text = f"{value}s"
    elif isinstance(value, float):
        text = f"{int(value)}s" if value.is_integer() else f"{value}s"
    else:
        text = str(value).strip()
        text = f"{text}s" if _is_plain_number(text) else text
    if not re.fullmatch(r"([0-9]+(\.[0-9]+)?(ns|us|µs|ms|s|m|h))+", text):
        warn_once("cache_ttl", f"fi.gateway: the gateway ignores cache_ttl={value!r}. Give seconds (300) or a duration (\"10m\").")
    return text


def request_timeout_value(value: Any) -> str:
    """``x-agentcc-request-timeout`` as the gateway parses it: whole milliseconds. A float is truncated
    (``30000.5`` -> ``"30000"``); the gateway ignores a value with a decimal point. A value that is not
    a whole number from 1 logs a warning."""
    text = str(int(value)) if isinstance(value, float) and math.isfinite(value) else str(value)
    if not re.fullmatch(r"0*[1-9][0-9]*", text):
        warn_once(
            "request_timeout", f"fi.gateway: the gateway ignores request_timeout={value!r}. Give whole milliseconds, at least 1."
        )
    return text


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
