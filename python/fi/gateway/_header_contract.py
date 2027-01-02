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
the same way: it does not fail the request. The limits of a whole request are checked
last, when all its headers are known: ``leave_out_surplus_labels``.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
from collections.abc import Iterable as IterableABC
from collections.abc import Mapping
from enum import Enum
from numbers import Number
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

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


def enum_value(value: Any) -> Any:
    """The value of an Enum member, as JSON metadata holds it: ``str()`` gives its name in Python
    (``Env.PROD``). Anything else as it is."""
    if not isinstance(value, Enum):
        return value
    return str.__str__(value) if isinstance(value, str) else enum_value(value.value)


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
    not sent; it logs a warning. The same goes for a property that is a number or a boolean: the rules of a key
    may want a text under that name or a number, the gateway answers 400 to the other, and this client cannot
    see the rules."""
    headers: Dict[str, str] = {}

    def add(param: str, header: str, value: Any, limit: int) -> None:
        value = enum_value(value)
        if value is None or not str(value):
            return
        text = str(value).strip()
        if text and text.isascii() and text.isprintable() and len(text) <= limit:
            headers[header] = Label(text)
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
        labels = {str(enum_value(name)): enum_value(value) for name, value in dict(properties or {}).items()}
    except (TypeError, ValueError):
        labels = {}
        warn_once("properties", "fi.gateway: properties is not sent: it takes a dict of names and values.")
    for name, value in labels.items():
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name):
            warn_once(
                f"properties[{name!r}]",
                f"fi.gateway: properties[{name!r}] is not sent: a name is 1 to 64 letters, digits, '-', '_' or '.'.",
            )
        elif isinstance(value, Number):
            warn_once(
                f"properties[{name!r}]",
                f"fi.gateway: properties[{name!r}] is not sent: a property is text, not {type(value).__name__}. Give "
                "str(value), or give the value in request_metadata, which keeps numbers and booleans.",
            )
        else:
            add(f"properties[{name!r}]", f"x-agentcc-property-{name.lower()}", value, 1024)
    if user_id is not None:
        warn_once(
            "user_id",
            "fi.gateway: user_id is not sent. Use the user parameter: the gateway takes the end user from "
            "the request body.",
        )
    return headers


MAX_METADATA_NAMES = 64
# The gateway takes more, but a proxy in front of it may take only four headers or groups of headers of 8 KB. Metadata
# and x-agentcc-config can each fill one.
MAX_LABEL_BYTES = 12 << 10
MAX_HEADER_BYTES = 1 << 20  # The gateway's default for all headers of a request.

_PROPERTY_PREFIX = "x-agentcc-property-"
_LABELS = {
    "x-agentcc-session-name": (1, "session_name", "session name"),
    "x-agentcc-session-path": (2, "session_path", "session path"),
    "x-agentcc-request-id": (3, "client_request_id", "request_id"),
}
# Of a speech call the gateway checks the metadata of the body against the rules of a key; it does not record it.
_BODY_METADATA_PATHS = (
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/responses",
    "/v1/embeddings",
    "/v1/audio/speech",
)


class Label(str):
    """A label's header value that this client made of a parameter or a session, not one the caller wrote."""


def _lowered(header: Union[str, bytes]) -> str:
    """The name of a header in lower case. A web framework gives the names as bytes, and httpx sends them so."""
    return (header.decode("latin-1") if isinstance(header, bytes) else header).lower()


def _label(header: Union[str, bytes]) -> Optional[Tuple[int, str, str]]:
    """Of a header that holds a label: its place in the order below, the metadata name the gateway records it
    under, and what the caller knows it as. None for any other header."""
    lowered = _lowered(header)
    if lowered.startswith(_PROPERTY_PREFIX):
        name = lowered[len(_PROPERTY_PREFIX) :]
        return 0, name, f"properties[{name!r}]"
    return _LABELS.get(lowered)


def _json_object(value: Any) -> Dict[str, Any]:
    try:
        parsed = json.loads(value) if isinstance(value, (str, bytes)) else value
    except (ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _warn_left_out(reason: str, labels: List[str], message: str) -> None:
    """Warn once per label that it is not sent; one message lists the new ones."""
    with _warned_lock:
        new = [label for label in labels if f"{reason} {label}" not in _warned]
        _warned.update(f"{reason} {label}" for label in new)
    if new:
        logger.warning("fi.gateway: not sent: %s. %s", ", ".join(new), message)


def leave_out_surplus_labels(headers: Dict[str, str], path: str = "", body: Any = None) -> None:
    """Remove the labels one request has no room for from ``headers``, with one warning that names them.

    The gateway answers 400 to more than 64 metadata names. It counts those of ``x-agentcc-metadata`` and of the
    ``metadata`` in the body of a model call, which stay as they are, and the labels. The labels get the room that
    is left in this order: headers the caller wrote, ``properties``, session name, session path, ``request_id``.

    A label of a parameter or a session whose name the metadata has too, or a label the caller wrote that is still
    in ``headers``, is removed the same way. The gateway would record it in place of the caller's value, and a
    header is always text: a key whose rules name a number or a boolean would refuse the request. The layers of
    the headers are merged before: a parameter has replaced a default header of the client by then."""
    labels = {header: label for header in headers if (label := _label(header))}
    if not labels:
        return
    # Of a name given both as text and as bytes the gateway reads the first header.
    others = {_lowered(header): value for header, value in reversed(list(headers.items())) if header not in labels}
    # x-agentcc-config can hold other x-agentcc- headers too; a header that is sent itself wins.
    config = {f"x-agentcc-{key}": value for key, value in _json_object(others.get(HEADER_CONFIG)).items()}
    names = {label[1] for label in map(_label, config) if label}
    names.update(_json_object(others.get("x-agentcc-metadata", config.get("x-agentcc-metadata"))))
    if path.endswith(_BODY_METADATA_PATHS):
        names.update(str(enum_value(name)) for name in _json_object((body or {}).get("metadata")))

    size = sum(len(header) + len(str(value)) + 4 for header, value in others.items())
    added = 0
    given = set(names)
    doubled = []
    left_out = []
    for header in sorted(labels, key=lambda header: (isinstance(headers[header], Label), labels[header][0])):
        _, name, known_as = labels[header]
        length = len(header) + len(str(headers[header])) + 4
        own = length if isinstance(headers[header], Label) else 0
        if own and name in given:
            del headers[header]
            doubled.append(known_as)
        elif len(names | {name}) > MAX_METADATA_NAMES or size + length > MAX_HEADER_BYTES or added + own > MAX_LABEL_BYTES:
            del headers[header]
            left_out.append(known_as)
        else:
            names.add(name)
            size += length
            added += own
            if not own:
                given.add(name)
    _warn_left_out("given", doubled, "The metadata or a header of the request has the same name, and that value is kept.")
    _warn_left_out(
        "surplus",
        left_out,
        f"A request has room for {MAX_METADATA_NAMES} metadata names, and for {MAX_LABEL_BYTES >> 10} KB of properties, "
        "session and request_id. request_metadata and the metadata of the body come first, then properties, session "
        "name, session path and request_id.",
    )


MAX_RETRIES = 4
MAX_RETRY_DELAY_SECONDS = 60.0
MAX_FALLBACK_TARGETS = 15
MAX_CONFIG_LENGTH = 8000  # The gateway takes 16 KiB, but a proxy in front of it may take only 8 KB for one header.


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
    """``x-agentcc-config`` with the sections that hold something; no header when none does, or when it is too
    long, which takes many targets with long names that are not ASCII (each such character is six or more)."""
    held = {name: section for name, section in sections.items() if section}
    text = json.dumps(held, separators=(",", ":"))
    if len(text) > MAX_CONFIG_LENGTH:
        warn_once(
            "config length",
            f"fi.gateway: {', '.join(held)} of the config not sent: {len(text)} characters as a header, and the most "
            f"is {MAX_CONFIG_LENGTH}. Give fewer targets.",
        )
        return {}
    return {HEADER_CONFIG: text} if held else {}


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
    kept = {name: value for name, value in headers.items() if name != HEADER_CONFIG}
    if sections:
        kept[HEADER_CONFIG] = json.dumps(sections, separators=(",", ":"))
    return kept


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
