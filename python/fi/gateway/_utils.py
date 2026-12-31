"""Internal utility functions for the AgentCC SDK."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from contextlib import suppress
from typing import Any
from urllib.parse import quote, unquote

import httpx

from fi.gateway._constants import DEFAULT_TIMEOUT
from fi.utils._timeouts import limit_connect


def parse_timeout(timeout: float | Any | None) -> httpx.Timeout:
    """Convert a user-supplied timeout value to an httpx.Timeout.

    Args:
        timeout: A float (opening the connection gets at most ``MAX_CONNECT_TIMEOUT`` of it),
            a Timeout dataclass, or None for default.
    """
    if timeout is None:
        return limit_connect(DEFAULT_TIMEOUT)
    if isinstance(timeout, (int, float)):
        return limit_connect(timeout)
    if isinstance(timeout, httpx.Timeout):
        return timeout
    # Timeout dataclass from _base_client
    if hasattr(timeout, "connect"):
        return httpx.Timeout(
            connect=timeout.connect,
            read=timeout.read,
            write=timeout.write,
            pool=timeout.pool,
        )
    return limit_connect(DEFAULT_TIMEOUT)


def path_segment(value: Any, name: str, *, safe: str = "") -> str:
    """``value`` quoted for use inside a URL path, so that it cannot reach another route.
    ``safe`` holds the characters kept as they are (model ids contain ``/``). An id that is already quoted
    (``a%2Fb``) is kept as well."""
    text = str(value if value is not None else "")
    if any(unquote(part).strip() in ("", ".", "..") for part in (text.split("/") if "/" in safe else [text])):
        raise ValueError(f"{name} is empty or not an id: {text!r}")
    return re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", quote(text, safe=safe + "%"))


def request_for_error(request: httpx.Request) -> httpx.Request:
    """The method and URL of ``request`` for an error to keep: its headers hold the API key."""
    return httpx.Request(request.method, request.url.copy_with(userinfo=b""))


def response_for_error(response: Any, content: bytes | None = None) -> Any:
    """A copy of an ``httpx.Response`` for an error to keep. Its request has the method and the URL only: the
    headers of the one that was sent hold the API key. ``content`` is the body when it was read as a stream."""
    if not isinstance(response, httpx.Response):
        return response
    headers = httpx.Headers(response.headers)
    # The content is already decoded; with these headers httpx would decode it again.
    for name in ("content-encoding", "content-length"):
        headers.pop(name, None)
    if content is None:
        content = b""
        with suppress(httpx.ResponseNotRead):
            content = response.content
    extensions = {"reason_phrase": response.reason_phrase.encode("ascii", "ignore")}
    kept = httpx.Response(response.status_code, headers=headers, content=content, extensions=extensions)
    with suppress(RuntimeError):  # a response made by hand has neither
        kept.request = request_for_error(response.request)
        kept.elapsed = response.elapsed
    return kept


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of *headers* with the Authorization value redacted."""
    result: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() == "authorization":
            # Show "Bearer sk-...XXXX" pattern
            if len(value) > 14:
                result[key] = value[:10] + "..." + value[-4:]
            else:
                result[key] = "***"
        else:
            result[key] = value
    return result


def serialize_agentcc_param(key: str, value: Any) -> str:
    """Serialize a AgentCC parameter value to a header string, in the format the gateway parses.

    ``cache_ttl``: a number is seconds and is sent as a duration (``300`` -> ``"300s"``); a string
    such as ``"10m"`` is sent as given. ``request_timeout``: milliseconds, sent as a whole number
    (requests check it first with ``_header_contract.request_timeout_headers``, which leaves out a
    string with a unit, a bool or a value below 1).
    """
    from fi.gateway._header_contract import cache_ttl_value, request_timeout_value

    if key == "request_metadata" and isinstance(value, dict):
        return json.dumps(value, separators=(",", ":"))
    if key == "cache_force_refresh" and isinstance(value, bool):
        return "true" if value else "false"
    if key == "cache_ttl":
        return cache_ttl_value(value)
    if key == "request_timeout":
        return request_timeout_value(value)
    return str(value)


def return_raw_request(
    *,
    model: str,
    messages: list[dict[str, Any]],
    base_url: str = "https://gateway.futureagi.com",
    **kwargs: Any,
) -> dict[str, Any]:
    """Return the raw HTTP request that would be sent, without sending it.

    Useful for debugging and inspecting what the SDK will send.

    Returns:
        Dict with ``method``, ``url``, ``headers`` (redacted), and ``body``.
    """
    from fi.gateway._constants import NOT_GIVEN, __version__
    from fi.gateway._env import clean_base_url

    body: dict[str, Any] = {"model": model, "messages": messages}
    body.update({k: v for k, v in kwargs.items() if v is not NOT_GIVEN})

    return {
        "method": "POST",
        "url": f"{clean_base_url(base_url)}/v1/chat/completions",
        "headers": {
            "Content-Type": "application/json",
            "User-Agent": f"agentcc-python/{__version__}",
            "Authorization": "Bearer [REDACTED]",
        },
        "body": body,
    }


def _direct_kwargs(url: str, headers: Mapping[str, str]) -> dict[str, Any]:
    """Extra ``httpx`` arguments for a request to ``url``: none, or the one that sends a keyed plain-http request
    without a proxy. Raises when a keyed request to ``url`` is refused."""
    from fi.gateway._exceptions import AgentCCError
    from fi.utils._http_guard import carries_key, requires_direct

    return {"trust_env": False} if requires_direct(url, carries_key(headers), None, AgentCCError) else {}


def health_check(
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Quick validation that the gateway/model endpoint is reachable.

    Args:
        model: If provided, send a minimal completion request to verify the model works.
        api_key: API key. Falls back to ``FI_GATEWAY_API_KEY``, then ``AGENTCC_API_KEY``.
        base_url: Base URL. Falls back to ``FI_GATEWAY_URL``, then ``AGENTCC_BASE_URL``. A trailing
            ``/v1`` is removed, as for the clients.
        timeout: Request timeout in seconds (default 10).

    Without ``model`` it calls the gateway's ``/healthz``; with one, ``/v1/chat/completions``.

    Returns:
        Dict with ``status`` ('ok' or 'error'), ``latency_ms``, and optionally ``error``.

    Raises:
        AgentCCError: code ``insecure_http_origin``, when the key may not be sent to ``base_url`` over plain http;
            ``FI_ALLOW_INSECURE_HTTP=1`` allows it.
    """
    from fi.gateway._env import check_headers, clean_api_key, clean_base_url, env_api_key, env_base_url

    resolved_key = clean_api_key(api_key or env_api_key())
    resolved_url = clean_base_url(base_url or env_base_url())
    if not resolved_url:
        return {"status": "error", "error": "base_url is required"}

    headers: dict[str, str] = {}
    if resolved_key:
        headers["Authorization"] = f"Bearer {resolved_key}"

    direct = _direct_kwargs(resolved_url, headers)
    try:
        check_headers(headers, resolved_key)
        start = time.monotonic()
        if model is None:
            # The gateway's liveness route (it has no /health)
            response = httpx.get(
                f"{resolved_url}/healthz",
                headers=headers,
                timeout=timeout,
                **direct,
            )
        else:
            # Send a minimal completion request
            response = httpx.post(
                f"{resolved_url}/v1/chat/completions",
                headers={**headers, "Content-Type": "application/json"},
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 1,
                },
                timeout=timeout,
                **direct,
            )
        elapsed_ms = (time.monotonic() - start) * 1000

        if response.status_code < 400:
            return {"status": "ok", "latency_ms": round(elapsed_ms, 1)}
        else:
            return {
                "status": "error",
                "error": f"HTTP {response.status_code}",
                "latency_ms": round(elapsed_ms, 1),
            }
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def check_valid_key(api_key: str, base_url: str) -> bool:
    """Check if an API key is valid by hitting the gateway models endpoint.

    Returns ``True`` if the key authenticates successfully, ``False`` otherwise. Raises ``AgentCCError`` (code
    ``insecure_http_origin``) when the key may not be sent to ``base_url`` over plain http; ``FI_ALLOW_INSECURE_HTTP=1``
    allows it. A trailing ``/v1`` on ``base_url`` is removed, as for the clients.
    """
    from fi.gateway._env import check_headers, clean_api_key, clean_base_url

    base_url = clean_base_url(base_url)
    api_key = clean_api_key(api_key)
    headers = {"Authorization": f"Bearer {api_key}"}
    direct = _direct_kwargs(base_url, headers)
    try:
        check_headers(headers, api_key)
        response = httpx.get(
            f"{base_url}/v1/models",
            headers=headers,
            timeout=10.0,
            **direct,
        )
        return response.status_code == 200
    except Exception:
        return False
