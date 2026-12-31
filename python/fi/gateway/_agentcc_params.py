"""Shared AgentCC-specific parameter handling for all API resources.

Extracts AgentCC gateway params (session_id, trace_id, cache_ttl, etc.)
from method kwargs and converts them to HTTP headers, keeping them
out of the JSON request body.
"""

from __future__ import annotations

from typing import Any

from fi.gateway._constants import NOT_GIVEN


# AgentCC-specific param keys that map to headers (not sent in the body)
AGENTCC_PARAM_KEYS = frozenset({
    "session_id",
    "trace_id",
    "request_metadata",
    "request_timeout",
    "cache_ttl",
    "cache_namespace",
    "cache_force_refresh",
    "cache_control",
    "guardrail_policy",
})


def collect_agentcc_params(
    *,
    session_id: Any = NOT_GIVEN,
    trace_id: Any = NOT_GIVEN,
    request_metadata: Any = NOT_GIVEN,
    request_timeout: Any = NOT_GIVEN,
    cache_ttl: Any = NOT_GIVEN,
    cache_namespace: Any = NOT_GIVEN,
    cache_force_refresh: Any = NOT_GIVEN,
    cache_control: Any = NOT_GIVEN,
    guardrail_policy: Any = NOT_GIVEN,
) -> dict[str, Any]:
    """Collect AgentCC params into a dict (only those that are provided)."""
    agentcc_params: dict[str, Any] = {}
    _locals = {
        "session_id": session_id,
        "trace_id": trace_id,
        "request_metadata": request_metadata,
        "request_timeout": request_timeout,
        "cache_ttl": cache_ttl,
        "cache_namespace": cache_namespace,
        "cache_force_refresh": cache_force_refresh,
        "cache_control": cache_control,
        "guardrail_policy": guardrail_policy,
    }
    for key, val in _locals.items():
        if val is not NOT_GIVEN:
            agentcc_params[key] = val
    return agentcc_params


def build_extra_headers(
    *,
    extra_headers: dict[str, str] | None = None,
    properties: dict[str, str] | None = None,
    user_id: str | None = None,
    request_id: str | None = None,
) -> dict[str, str]:
    """Build extra headers from AgentCC-specific request params.

    ``properties`` and ``request_id`` are recorded in the request's metadata by the gateway (v1.68.0 or
    later); the request id comes back in the ``x-agentcc-client-request-id`` response header, because
    ``x-agentcc-request-id`` is the gateway's own. ``user_id`` is accepted but not sent: use ``user``.
    ``extra_headers`` are sent as given and win over these.

    A request takes 64 metadata names in all. What ``request_metadata`` and the ``metadata`` of the body
    leave goes to ``properties`` (each one name), the session's name and path, and ``request_id``, in this
    order, up to 12 KB of them. The client leaves out the rest with one warning, and also a name that the
    metadata has itself: that value is kept.

    A property is text. A number or a boolean is left out with a warning; ``request_metadata`` takes them.
    A proxy may drop a header whose name has ``_`` or ``.``, as nginx does by default, so ``-`` is the safe
    character in the name of a property. Rules and routes of the gateway on metadata apply to these too.
    """
    from fi.gateway._base_client import _put_headers
    from fi.gateway._header_contract import tracking_headers

    hdrs = tracking_headers(properties=properties, user_id=user_id, request_id=request_id)
    _put_headers(hdrs, extra_headers)
    return hdrs


def merge_session_headers(
    client: Any, headers: dict[str, str], agentcc_params: dict[str, Any] | None = None
) -> dict[str, str]:
    """Merge active session headers into the extra headers dict.

    Session headers are added first so that explicit per-request headers
    take precedence (they overwrite session values). A request with its own
    ``session_id`` in ``agentcc_params`` gets no header of the active session.
    """
    active_session = getattr(client, "_active_session", None)
    if active_session is None or (agentcc_params or {}).get("session_id"):
        return headers
    session_hdrs = active_session.to_headers()
    merged = dict(session_hdrs)
    merged.update(headers)
    return merged
