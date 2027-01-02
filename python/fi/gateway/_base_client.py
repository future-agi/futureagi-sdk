"""Base HTTP client with retry, error mapping, and callback dispatch."""

from __future__ import annotations

import contextvars
import inspect
import json
import logging
import math
import os
import random
import re
import time
from abc import ABC
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any, TypeVar

import anyio
import httpx

from fi.gateway._constants import (
    AGENTCC_PARAM_TO_HEADER,
    DEFAULT_KEEPALIVE_CONNECTIONS,
    DEFAULT_KEEPALIVE_EXPIRY,
    DEFAULT_MAX_CONNECTIONS,
    DEFAULT_MAX_RETRIES,
    HEADER_API_KEY,
    HEADER_CONTENT_TYPE,
    HEADER_INCLUDE_METADATA,
    HEADER_USER_AGENT,
    NOT_GIVEN,
    RETRYABLE_STATUS_CODES,
    __version__,
)
from fi.gateway._env import check_headers
from fi.gateway._exceptions import APIConnectionError, APIStatusError, APITimeoutError
from fi.gateway._transport_errors import no_attempt_error, not_json_error, transport_errors
from fi.gateway._utils import parse_timeout, request_for_error, serialize_agentcc_param
from fi.utils import _http_guard as _guard
from fi.utils._retry_after import retry_after_seconds
from fi.utils._timeouts import for_call

logger = logging.getLogger("agentcc")

T = TypeVar("T")


@dataclass
class Timeout:
    """Fine-grained timeout configuration.

    All values are in seconds.  Pass a single ``float`` for a uniform timeout
    or use this class for per-phase control.
    """

    connect: float | None = None
    read: float | None = None
    write: float | None = None
    pool: float | None = None


@dataclass
class RetryConfig:
    """Configuration for the retry engine."""

    max_retries: int = DEFAULT_MAX_RETRIES
    backoff_factor: float = 0.5
    backoff_max: float = 8.0
    backoff_jitter: float = 0.25
    respect_retry_after: bool = True


@dataclass
class RequestOptions:
    """Internal request descriptor built by resource methods."""

    method: str
    url: str
    body: dict[str, Any] | None = None
    headers: dict[str, str] = field(default_factory=dict)
    files: dict[str, Any] | None = None  # multipart upload; `body` then goes as form fields
    timeout: httpx.Timeout | None = None
    max_retries: int | None = None
    idempotent: bool = True  # False: resent only when the server did not act on it
    may_answer_html: bool = False  # True: a web page can be the answer itself, such as a stored file
    answers_json: bool = False  # True for a raw call whose answer, if it has one, is JSON


# A `threading.Event` that a sync batch helper gives the requests it starts, in the context each of them runs in. It is
# set when the helper returns: from then on nobody waits for their answers, and the caller may have closed the client.
helper_returned: contextvars.ContextVar[Any] = contextvars.ContextVar("helper_returned", default=None)


def _refuse_after_helper() -> None:
    returned = helper_returned.get()
    if returned is not None and returned.is_set():
        from fi.gateway._exceptions import AgentCCError

        raise AgentCCError("The request was not sent: the batch helper that started it has returned")


def _wait_to_resend(delay: float) -> bool:
    """Wait before a request is sent again. False, at once, when the batch helper that started it returns."""
    returned = helper_returned.get()
    if returned is None:
        time.sleep(delay)
        return True
    return not returned.wait(delay)


def _callback_response(
    result: Any,
    response: httpx.Response | None = None,
) -> Any:
    """What on_request_end hands to callbacks: the status, headers and metadata of the response."""
    from fi.gateway.callbacks.base import CallbackResponse
    from fi.gateway.types.agentcc_metadata import AgentCCMetadata

    meta = getattr(result, "agentcc", None)
    http = getattr(meta, "http_response", None) or response
    if meta is None and http is not None:
        meta = AgentCCMetadata.from_headers(dict(http.headers), http_response=http)
    if hasattr(result, "model_dump"):
        body: Any = result.model_dump()
    elif isinstance(result, (dict, list, bytes)):
        body = result
    else:
        body = None
    return CallbackResponse(
        status_code=getattr(http, "status_code", 200),
        headers=dict(getattr(http, "headers", None) or {}),
        agentcc=meta,
        body=body,
    )


def _session_of(base: Any) -> Any:
    """The owning client's session in the current thread or task, taken when a request starts."""
    return getattr(getattr(base, "_owner", None), "_active_session", None)


def _safe_cost(value: Any) -> float | None:
    """Return *value* as a float when finite and non-negative, else ``None``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        cost = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(cost) or cost < 0:
        return None
    return cost


def _track_session(session: Any, result: Any) -> None:
    """Add a finished request's cost and tokens to the session the request was made in (not to
    whichever session is active when it completes: another task's could be)."""
    if session is None:
        return
    meta = getattr(result, "agentcc", None)
    usage = getattr(result, "usage", None)
    cost = _safe_cost(getattr(meta, "cost", None))
    session.track_request(cost=cost if cost is not None else 0.0, tokens=getattr(usage, "total_tokens", None) or 0)


_REDACTED = "[REDACTED]"


def redact_callback_request(options: RequestOptions) -> RequestOptions:
    """A copy of the request for callbacks only, with its texts and uploaded files removed. The
    body the provider receives is untouched."""
    from fi.gateway.callbacks.base import redact_body

    files = dict.fromkeys(options.files, _REDACTED) if options.files else options.files
    return replace(options, body=redact_body(options.body), files=files)


def _stream_result(stream: Any) -> Any:
    """What a stream read to its end adds up to for session accounting: its cost header and the
    usage its last event carried (none if no event carried usage)."""
    return SimpleNamespace(agentcc=stream.agentcc, usage=stream.usage)


def _put_header(headers: dict[str, str], name: str, value: str) -> None:
    """Set ``name``, first removing any key that differs from it only in case. HTTP header names are
    case-insensitive, so ``cache-control`` from a later layer must replace ``Cache-Control`` from an
    earlier one rather than both being sent (the gateway reads the first)."""
    lowered = name.lower()
    for existing in [k for k in headers if k.lower() == lowered and k != name]:
        del headers[existing]
    headers[name] = value


def _put_headers(headers: dict[str, str], layer: Any) -> None:
    """Apply one header layer: a mapping, or (name, value) pairs, as ``dict.update`` accepts."""
    if not layer:
        return
    pairs = ((name, layer[name]) for name in layer.keys()) if hasattr(layer, "keys") else layer
    for name, value in pairs:
        _put_header(headers, name, value)


def _payload(options: RequestOptions) -> dict[str, Any]:
    """JSON body, or multipart form fields plus files for uploads."""
    if not options.files:
        return {"json": options.body}
    data: dict[str, Any] = {
        k: v if isinstance(v, str) else json.dumps(v) if isinstance(v, (list, dict)) else str(v)
        for k, v in (options.body or {}).items()
    }
    for k, v in (options.body or {}).items():
        if k.endswith("[]") and isinstance(v, (list, tuple)):
            data[k] = [str(item) for item in v]  # one form field per value
    return {"data": data, "files": options.files}


def _is_transcript_text(options: RequestOptions, response: httpx.Response) -> bool:
    """Whether the caller asked for a transcript as text, srt or vtt and the answer is one. Its content type does not
    say so: it is the provider's own, and the gateway labels an answer without one as JSON."""
    if (options.body or {}).get("response_format") not in ("text", "srt", "vtt"):
        return False
    content_type = response.headers.get("content-type", "").lower()
    if "html" in content_type or "event-stream" in content_type:
        return False
    try:
        return not isinstance(response.json(), dict)
    except ValueError:
        return True


def _file_marks(options: RequestOptions) -> list[tuple[Any, int]] | None:
    """Each upload's file object and the position it is read from, so a resend can send the same
    bytes; None when one of them cannot be rewound (a pipe, a socket)."""
    marks: list[tuple[Any, int]] = []
    for part in (options.files or {}).values():
        content = part[1] if isinstance(part, tuple) else part
        if isinstance(content, (bytes, str)):
            continue
        try:
            position = content.tell()
            if hasattr(content, "seekable"):
                if not content.seekable():
                    return None
            else:  # no seekable() (SpooledTemporaryFile before 3.11): try seeking in place
                content.seek(position)
            marks.append((content, position))
        except (AttributeError, OSError, ValueError):
            return None
    return marks


_DISPATCHED_TRACE_PREFIXES = (
    "http11.send_request",
    "http2.send_request",
    "http11.receive_response",
    "http2.receive_response",
)


def _attach_dispatch_tracker(
    request: httpx.Request, *, is_async: bool = False
) -> Callable[[], bool]:
    """Attach an httpcore trace hook to ``request`` that records whether any
    request bytes were dispatched or response headers were received.

    ``httpcore`` awaits the trace hook on async transports, so ``is_async=True``
    attaches an ``async def`` callback that also awaits any prior awaitable hook.
    """
    state = {"dispatched": False}
    prev_trace = request.extensions.get("trace")

    if is_async:
        async def _atrace(event_name: str, info: dict[str, Any]) -> None:
            if event_name.startswith(_DISPATCHED_TRACE_PREFIXES):
                state["dispatched"] = True
            if prev_trace is not None:
                res = prev_trace(event_name, info)
                if inspect.isawaitable(res):
                    await res

        request.extensions["trace"] = _atrace
    else:
        def _trace(event_name: str, info: dict[str, Any]) -> None:
            if event_name.startswith(_DISPATCHED_TRACE_PREFIXES):
                state["dispatched"] = True
            if prev_trace is not None:
                prev_trace(event_name, info)

        request.extensions["trace"] = _trace
    return lambda: state["dispatched"]


def _raised_in_transport(exc: BaseException) -> bool:
    """Return True when ``exc`` originated inside httpx's transport send path
    rather than in a post-response event hook."""
    tb = exc.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_name in (
            "_send_single_request",
            "handle_request",
            "handle_async_request",
        ):
            return True
        tb = tb.tb_next
    return False


def _is_pre_dispatch_error(
    exc: httpx.HTTPError, *, dispatched: bool, client: Any
) -> bool:
    """Return True only when ``exc`` is a known pre-dispatch transport failure
    (before any request bytes could reach the gateway)."""
    if dispatched:
        return False
    if isinstance(exc, (httpx.PoolTimeout, httpx.ConnectTimeout)):
        return True
    if isinstance(exc, httpx.ConnectError):
        has_response_hooks = bool(getattr(client, "event_hooks", {}).get("response"))
        return not (has_response_hooks and not _raised_in_transport(exc))
    return False


# A body that starts with "<", after white space, in UTF-8 or in UTF-16 of either byte order, with or without a mark.
_WEB_PAGE = re.compile(rb"(?:\xef\xbb\xbf)?\s*<|(?:\xff\xfe)?(?:\s\x00)*<\x00|(?:\xfe\xff)?(?:\x00\s)*\x00<")


def _is_json(content: bytes) -> bool:
    try:
        json.loads(content)
    except ValueError:
        return False
    return True


def _refuse_web_page(response: httpx.Response, options: RequestOptions) -> None:
    """Raise when the answer to a call for raw bytes is a web page, such as a proxy's sign-in page. Sound that only
    has that label is returned. A call that is answered with JSON or nothing also raises for any other text with
    that label."""
    content_type = response.headers.get("content-type", "")
    if options.may_answer_html or not content_type.lower().startswith("text/html"):
        return
    content = response.content
    if _WEB_PAGE.match(content):
        found = "is a web page"
    elif options.answers_json and content.strip() and not _is_json(content):
        found = "is not JSON"
    else:
        return
    raise APIStatusError(
        f"The answer {found} ({content_type}). Check that base_url is the address of the gateway.",
        status_code=response.status_code,
        response=response,
        request_id=response.headers.get("x-agentcc-request-id"),
    )


def _try_rewind(marks: list[tuple[Any, int]]) -> bool:
    try:
        for content, position in marks:
            content.seek(position)
    except Exception:
        # A reader can pass the initial seek check but refuse to go back after it was read.
        return False
    return True


class BaseClient(ABC):
    """Shared logic for sync and async clients."""

    _api_key: str
    _base_url: str
    _timeout: httpx.Timeout
    _max_retries: int
    _retry_config: RetryConfig
    _default_headers: dict[str, str]
    _default_query: dict[str, str]
    _session_id: str | None
    _metadata: dict[str, Any] | None
    _config: Any  # GatewayConfig | None — typed in Step 10
    _callbacks: list[Any]
    _retry_policy: Any  # RetryPolicy | None

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://gateway.futureagi.com",
        timeout: float | Timeout | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_config: RetryConfig | None = None,
        default_headers: dict[str, str] | None = None,
        default_query: dict[str, str] | None = None,
        session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        config: Any = None,
        callbacks: list[Any] | None = None,
        http_client: Any = None,
        retry_policy: Any = None,
        allow_insecure_http: bool | None = None,
    ) -> None:
        self._allow_insecure_http = allow_insecure_http
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = parse_timeout(timeout)
        self._max_retries = max_retries
        self._retry_config = retry_config or RetryConfig(max_retries=max_retries)
        self._default_headers = default_headers or {}
        self._default_query = default_query or {}
        self._session_id = session_id
        self._metadata = metadata
        self._config = config
        self._callbacks = callbacks or []
        self._custom_http_client = http_client
        self._retry_policy = retry_policy

    def _build_headers(
        self, options: RequestOptions, agentcc_params: dict[str, Any] | None = None, *, stream: bool = False
    ) -> dict[str, str]:
        """Build the full header dict using the 7-level priority merge.

        A later level replaces an earlier one whatever the case of the header name
        (``extra_headers={"cache-control": ...}`` replaces the config's ``Cache-Control``), so
        each header is sent once."""
        headers: dict[str, str] = {}

        # 1. SDK auto-headers
        # (no x-agentcc-sdk-version: the gateway does not read it; the version is in User-Agent)
        headers[HEADER_USER_AGENT] = f"agentcc-python/{__version__}"
        if stream:
            headers[HEADER_INCLUDE_METADATA] = "true"
        if not options.files:  # httpx sets the multipart boundary itself
            headers[HEADER_CONTENT_TYPE] = "application/json"

        # 2. Auth
        headers[HEADER_API_KEY] = f"Bearer {self._api_key}"

        # 3. Client-level default_headers
        _put_headers(headers, self._default_headers)

        # 4. Client-level defaults (session_id, metadata)
        if self._session_id is not None:
            _put_header(headers, AGENTCC_PARAM_TO_HEADER["session_id"], self._session_id)
        if self._metadata is not None:
            _put_header(
                headers,
                AGENTCC_PARAM_TO_HEADER["request_metadata"],
                serialize_agentcc_param("request_metadata", self._metadata),
            )

        # 5. Config headers (GatewayConfig.to_headers() — Step 10)
        if self._config is not None and hasattr(self._config, "to_headers"):
            from ._header_contract import headers_for_request

            _put_headers(headers, headers_for_request(self._config.to_headers(), options.method, options.url, stream))

        # 6. Per-request AgentCC params
        if agentcc_params:
            from ._header_contract import guardrail_policy_headers

            for key, value in agentcc_params.items():
                if value is NOT_GIVEN or value is None:
                    continue
                if key == "guardrail_policy":
                    _put_headers(headers, guardrail_policy_headers(value, "guardrail_policy"))
                    continue
                header_name = AGENTCC_PARAM_TO_HEADER.get(key)
                if header_name:
                    _put_header(headers, header_name, serialize_agentcc_param(key, value))

        # 7. Per-request extra_headers (from options)
        _put_headers(headers, options.headers)
        from ._header_contract import leave_out_surplus_labels
        leave_out_surplus_labels(headers, options.url, options.body)

        try:
            check_headers(headers, self._api_key)
        except httpx.LocalProtocolError as error:
            url = self._build_url(options.url)
            error.request = request_for_error(httpx.Request(options.method, url, params=self._query(url)))
            raise
        return headers

    def _folds_final_chunk(
        self, options: RequestOptions, agentcc_params: dict[str, Any] | None, chunk_cls: type[Any]
    ) -> bool:
        """Whether a stream hides the gateway's final chunk, which has no choices: yes, unless the caller asked for
        it with ``stream_options.include_usage`` or an ``x-agentcc-include-metadata`` header."""
        if "choices" not in getattr(chunk_cls, "model_fields", {}):
            return False
        stream_options = (options.body or {}).get("stream_options")
        if isinstance(stream_options, dict) and stream_options.get("include_usage"):
            return False
        return all(name.lower() != HEADER_INCLUDE_METADATA for name in self._build_headers(options, agentcc_params))

    @staticmethod
    def _limits() -> httpx.Limits:
        return httpx.Limits(
            max_connections=DEFAULT_MAX_CONNECTIONS,
            max_keepalive_connections=DEFAULT_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY,
        )

    def _guard_send(self, url: str, headers: Any, client: Any) -> None:
        """Refuse a request that carries a key over plain http unless it is to loopback or opted in; a client the
        caller supplied must not be able to route it through a proxy. A caller's client that answers in the process
        (such as ``httpx.MockTransport``) makes no connection and is not judged.

        Each request is judged twice: as written, before httpx rewrites the host (IDNA, IPv4 forms), and as the
        client built it, with its URL merged onto the client's ``base_url`` and its headers holding the client's
        defaults. The proxy is the one the client picks for that URL (its environment proxies, ``NO_PROXY`` and
        ``trust_env``)."""
        from fi.gateway._exceptions import AgentCCError

        if not self._owns_client and _guard.in_process_transport(client, url):
            return
        keyed = _guard.carries_key(headers)
        if _guard.requires_direct(url, keyed, self._allow_insecure_http, AgentCCError) and not self._owns_client:
            _guard.refuse_proxied_client(client, url, AgentCCError)
        if not keyed:
            _guard.warn_other_token(url, headers, self._allow_insecure_http)

    def _build_url(self, path: str) -> str:
        """Join base_url and path, handling slashes correctly."""
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return self._base_url + "/" + path.lstrip("/")

    def _query(self, url: str) -> httpx.QueryParams | None:
        """The client's ``default_query`` with the query of ``url``, whose values win. ``None`` keeps ``url`` as it is."""
        if not self._default_query:
            return None
        return httpx.QueryParams(self._default_query).merge(httpx.URL(url).params)

    def _should_retry(self, status_code: int, attempt: int, max_retries: int) -> bool:
        # When a retry_policy is set, use per-status-code retry limits
        if self._retry_policy is not None:
            policy_max = self._retry_policy.get_retries_for_status(status_code)
            if policy_max <= 0:
                return False
            return attempt < policy_max
        if attempt >= max_retries:
            return False
        return status_code in RETRYABLE_STATUS_CODES

    @staticmethod
    def _prepare_resend(options: RequestOptions, exc: Exception, marks: list[tuple[Any, int]] | None) -> bool:
        """Rewind the upload only if the request is safe to send again."""
        if not options.idempotent:
            # After other failures the server may already have acted on the request.
            rate_limited = isinstance(exc, APIStatusError) and exc.status_code == 429
            pre_dispatch = bool(getattr(exc, "_pre_dispatch", False))
            if not (rate_limited or pre_dispatch):
                return False
        return marks is not None and _try_rewind(marks)

    def _calculate_delay(self, attempt: int, response_headers: dict[str, str] | None = None) -> float:
        rc = self._retry_config

        # Check Retry-After header
        if rc.respect_retry_after and response_headers:
            retry_after = retry_after_seconds(response_headers.get("retry-after") or response_headers.get("Retry-After"))
            if retry_after is not None:
                return min(retry_after, rc.backoff_max)

        # Exponential backoff with jitter
        delay = rc.backoff_factor * (2**attempt)
        jitter = delay * rc.backoff_jitter
        delay += random.uniform(-jitter, jitter)
        return min(delay, rc.backoff_max)

    def _redacts_messages(self) -> bool:
        return bool(getattr(getattr(self, "_owner", None), "redact_messages", False))

    def _for_callbacks(self, options: RequestOptions) -> RequestOptions:
        """What callbacks see: the request as sent, or with message content redacted when the
        owning client was created with `redact_messages=True`."""
        if self._redacts_messages():
            return redact_callback_request(options)
        return options

    def _for_callback_response(self, response: Any) -> Any:
        if self._redacts_messages():
            from fi.gateway.callbacks.base import redact_callback_response

            return redact_callback_response(response)
        return response

    def _for_callback_stream_info(self, info: Any) -> Any:
        if self._redacts_messages():
            from fi.gateway.callbacks.base import redact_agentcc_metadata

            return replace(info, agentcc=redact_agentcc_metadata(info.agentcc))
        return info

    def _for_callback_stream_payload(self, payload: Any) -> Any:
        if self._redacts_messages():
            from fi.gateway.callbacks.base import redact_stream_payload

            return redact_stream_payload(payload)
        return payload

    def _for_callback_error(self, error: Exception) -> Exception:
        if self._redacts_messages():
            from fi.gateway.callbacks.base import redact_callback_error

            return redact_callback_error(error)
        return error

    def _record_cost(self, cb: RequestOptions, result: Any) -> None:
        """Credit the owning client's cumulative cost and fire ``on_cost_update`` when it changes."""
        meta = getattr(result, "agentcc", None)
        cost = _safe_cost(getattr(meta, "cost", None))
        if cost is None:
            return
        owner = getattr(self, "_owner", None)
        if owner is None or not hasattr(owner, "_track_cost"):
            return
        cumulative = owner._track_cost(cost)
        if cumulative is not None and cost > 0:
            self._dispatch_callback("on_cost_update", cb, cost, cumulative)

    def _record_raw_cost(self, options: RequestOptions, response: httpx.Response) -> None:
        """Credit the owning client's cumulative cost from a raw response's headers."""
        from fi.gateway.types.agentcc_metadata import AgentCCMetadata

        meta = AgentCCMetadata.from_headers(response.headers)
        cost = _safe_cost(getattr(meta, "cost", None))
        if cost is None:
            return
        owner = getattr(self, "_owner", None)
        if owner is None or not hasattr(owner, "_track_cost"):
            return
        cumulative = owner._track_cost(cost)
        if cumulative is not None and cost > 0:
            self._dispatch_callback("on_cost_update", self._for_callbacks(options), cost, cumulative)

    def _dispatch_callback(self, method_name: str, *args: Any) -> None:
        """Call a method on all registered callbacks, swallowing exceptions, then the methods of the more
        specific events it means (a cache hit, a fallback, a guardrail result)."""
        from fi.gateway.callbacks.base import events_after

        for callback in self._callbacks:
            fn = getattr(callback, method_name, None)
            if fn is not None:
                try:
                    fn(*args)
                except Exception:
                    logger.debug(
                        "Callback %s.%s raised an exception", type(callback).__name__, method_name, exc_info=True
                    )
        for event in events_after(method_name, args) if self._callbacks else ():
            self._dispatch_callback(*event)

    @contextmanager
    def _request_callbacks(self, request: RequestOptions) -> Iterator[None]:
        """Report one start and only errors that escape the entire retry loop."""
        self._dispatch_callback("on_request_start", request)
        try:
            with transport_errors():
                yield
        except Exception as exc:
            self._dispatch_callback("on_error", request, self._for_callback_error(exc))
            raise

    def _transcript_from_text(self, response: httpx.Response, response_cls: Any) -> Any:
        from fi.gateway.types.agentcc_metadata import AgentCCMetadata

        result = response_cls(text=response.text)
        metadata = AgentCCMetadata.from_headers(dict(response.headers), http_response=response)
        object.__setattr__(result, "agentcc", metadata)
        return result

    def _process_response_body(self, response: httpx.Response, response_cls: type[T], options: RequestOptions) -> T:
        """Parse response JSON into a Pydantic model and attach AgentCCMetadata."""
        from fi.gateway.types.audio import Transcription, Translation

        if response_cls in (Transcription, Translation) and _is_transcript_text(options, response):
            return self._transcript_from_text(response, response_cls)

        from fi.gateway.types.agentcc_metadata import AgentCCMetadata

        try:
            body = response.json()
        except ValueError as exc:
            raise not_json_error(response, cause=exc) from None

        # Plain dict/list responses (control-plane resources) — return as-is
        if response_cls is dict or response_cls is list:
            return body  # type: ignore[return-value]

        result = response_cls.model_validate(body)  # type: ignore[union-attr]

        # Attach AgentCCMetadata
        metadata = AgentCCMetadata.from_headers(dict(response.headers), http_response=response)
        object.__setattr__(result, "agentcc", metadata)

        return result

    def _process_error(self, response: httpx.Response) -> None:
        """Raise the appropriate exception for an error response."""
        exc = APIStatusError.from_response(response)
        raise exc

    def _process_guardrail_warning(self, response: httpx.Response) -> None:
        """Raise a GuardrailWarning with the completion body attached."""
        exc = APIStatusError.from_response(response)
        raise exc


class SyncBaseClient(BaseClient):
    """Synchronous HTTP transport with retry."""

    _client: httpx.Client | None
    _owns_client: bool
    # The base client whose pool this one uses, for a client made by ``with_options()``.
    _shared_from: SyncBaseClient | None = None

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._pid = os.getpid()
        self._client = None
        self._owns_client = True
        if self._custom_http_client is not None:
            self._client = self._custom_http_client
            self._owns_client = False

    def _ensure_client(self) -> httpx.Client:
        # The connections of a client made before a fork are the parent's, and both would read from them.
        # The pid is set last: until then every other thread makes a client too, and none uses the parent's.
        if self._client is None or (self._owns_client and self._pid != os.getpid()):
            self._client = httpx.Client(
                mounts=_guard.direct_mounts(self._limits()),
                timeout=self._timeout,
                limits=self._limits(),
            )
            self._owns_client = True
            self._pid = os.getpid()
        elif self._shared_from is not None and self._pid != os.getpid():
            self._client = self._shared_from._ensure_client()
            self._pid = os.getpid()
        return self._client

    def _request_with_response(
        self,
        options: RequestOptions,
        response_cls: type[T],
        agentcc_params: dict[str, Any] | None = None,
    ) -> tuple[T, httpx.Response]:
        """Execute a single HTTP request and return ``(parsed_response, http_response)``."""
        _refuse_after_helper()  # before the client: one that was closed makes new connections
        url = self._build_url(options.url)
        headers = self._build_headers(options, agentcc_params)
        timeout = for_call(options.timeout, self._timeout) or self._timeout
        client = self._ensure_client()
        _refuse_after_helper()
        self._guard_send(url, headers, client)
        request = client.build_request(
            method=options.method,
            url=url,
            params=self._query(url),
            headers=headers,
            timeout=timeout,
            **_payload(options),
        )
        self._guard_send(str(request.url), request.headers, client)

        dispatched = _attach_dispatch_tracker(request)
        try:
            response = client.send(request, follow_redirects=False)
        except httpx.TimeoutException as e:
            pre_dispatch = _is_pre_dispatch_error(e, dispatched=dispatched(), client=client)
            err = APITimeoutError(f"Request timed out: {e}", request_not_sent=pre_dispatch)
            err._pre_dispatch = pre_dispatch  # type: ignore[attr-defined]
            raise err from e
        except httpx.ConnectError as e:
            pre_dispatch = _is_pre_dispatch_error(e, dispatched=dispatched(), client=client)
            err = APIConnectionError(f"Connection error: {e}", request_not_sent=pre_dispatch)
            err._pre_dispatch = pre_dispatch  # type: ignore[attr-defined]
            raise err from e

        # 246 is a guardrail warning — request succeeded but with a warning
        if response.status_code == 246:
            self._process_guardrail_warning(response)

        if response.status_code >= 300:
            self._process_error(response)

        return self._process_response_body(response, response_cls, options), response

    def _request(
        self,
        options: RequestOptions,
        response_cls: type[T],
        agentcc_params: dict[str, Any] | None = None,
    ) -> T:
        """Execute a single HTTP request and return the parsed response."""
        return self._request_with_response(options, response_cls, agentcc_params)[0]

    def _request_with_retry(
        self,
        options: RequestOptions,
        response_cls: type[T],
        agentcc_params: dict[str, Any] | None = None,
    ) -> T:
        """Execute a request with retry logic."""
        max_retries = options.max_retries if options.max_retries is not None else self._max_retries

        # When retry_policy is set, use the highest per-type limit as the loop bound
        if self._retry_policy is not None:
            loop_max = max(
                self._retry_policy.get_retries_for_timeout(),
                self._retry_policy.get_retries_for_connection_error(),
                self._retry_policy.RateLimitErrorRetries,
                self._retry_policy.InternalServerErrorRetries,
                self._retry_policy.BadGatewayRetries,
                self._retry_policy.ServiceUnavailableRetries,
                self._retry_policy.GatewayTimeoutRetries,
            )
        else:
            loop_max = max_retries

        last_exc: Exception | None = None

        cb = self._for_callbacks(options)
        session = _session_of(self)
        marks = _file_marks(options)
        with self._request_callbacks(cb):
            for attempt in range(loop_max + 1):
                try:
                    result, http_response = self._request_with_response(options, response_cls, agentcc_params)
                    self._record_cost(cb, result)
                    if self._callbacks:
                        self._dispatch_callback(
                            "on_request_end",
                            cb,
                            self._for_callback_response(_callback_response(result, response=http_response)),
                        )
                    _track_session(session, result)
                    return result
                except APIStatusError as exc:
                    last_exc = exc
                    if self._should_retry(exc.status_code, attempt, max_retries) and self._prepare_resend(
                        options, exc, marks
                    ):
                        resp_headers = (
                            dict(exc.response.headers) if exc.response and hasattr(exc.response, "headers") else None
                        )
                        delay = self._calculate_delay(attempt, resp_headers)
                        self._dispatch_callback("on_retry", cb, self._for_callback_error(exc), attempt + 1, delay)
                        if _wait_to_resend(delay):
                            continue
                    raise
                except APITimeoutError as exc:
                    last_exc = exc
                    effective_max = (
                        self._retry_policy.get_retries_for_timeout() if self._retry_policy is not None else max_retries
                    )
                    if attempt < effective_max and self._prepare_resend(options, exc, marks):
                        delay = self._calculate_delay(attempt)
                        self._dispatch_callback("on_retry", cb, self._for_callback_error(exc), attempt + 1, delay)
                        if _wait_to_resend(delay):
                            continue
                    raise
                except APIConnectionError as exc:
                    last_exc = exc
                    effective_max = (
                        self._retry_policy.get_retries_for_connection_error()
                        if self._retry_policy is not None
                        else max_retries
                    )
                    if attempt < effective_max and self._prepare_resend(options, exc, marks):
                        delay = self._calculate_delay(attempt)
                        self._dispatch_callback("on_retry", cb, self._for_callback_error(exc), attempt + 1, delay)
                        if _wait_to_resend(delay):
                            continue
                    raise

            if last_exc is not None:
                raise last_exc
            raise no_attempt_error(loop_max, self._retry_policy)

    def _request_raw_with_response(
        self,
        options: RequestOptions,
        agentcc_params: dict[str, Any] | None = None,
    ) -> tuple[bytes, httpx.Response]:
        """Execute a single HTTP request and return ``(raw_bytes, http_response)``."""
        url = self._build_url(options.url)
        headers = self._build_headers(options, agentcc_params)
        timeout = for_call(options.timeout, self._timeout) or self._timeout
        client = self._ensure_client()
        self._guard_send(url, headers, client)
        request = client.build_request(
            method=options.method,
            url=url,
            params=self._query(url),
            headers=headers,
            timeout=timeout,
            **_payload(options),
        )
        self._guard_send(str(request.url), request.headers, client)

        dispatched = _attach_dispatch_tracker(request)
        try:
            response = client.send(request, follow_redirects=False)
        except httpx.TimeoutException as e:
            pre_dispatch = _is_pre_dispatch_error(e, dispatched=dispatched(), client=client)
            err = APITimeoutError(f"Request timed out: {e}", request_not_sent=pre_dispatch)
            err._pre_dispatch = pre_dispatch  # type: ignore[attr-defined]
            raise err from e
        except httpx.ConnectError as e:
            pre_dispatch = _is_pre_dispatch_error(e, dispatched=dispatched(), client=client)
            err = APIConnectionError(f"Connection error: {e}", request_not_sent=pre_dispatch)
            err._pre_dispatch = pre_dispatch  # type: ignore[attr-defined]
            raise err from e

        if response.status_code == 246:
            self._process_guardrail_warning(response)

        if response.status_code < 300:
            _refuse_web_page(response, options)

        if response.status_code >= 300:
            self._process_error(response)

        self._record_raw_cost(options, response)
        return response.content, response

    def _request_raw(
        self,
        options: RequestOptions,
        agentcc_params: dict[str, Any] | None = None,
    ) -> bytes:
        """Execute a single HTTP request and return the raw response bytes."""
        return self._request_raw_with_response(options, agentcc_params)[0]

    def _request_raw_with_retry(
        self,
        options: RequestOptions,
        agentcc_params: dict[str, Any] | None = None,
    ) -> bytes:
        """Execute a raw-bytes request with retry logic."""
        max_retries = options.max_retries if options.max_retries is not None else self._max_retries

        if self._retry_policy is not None:
            loop_max = max(
                self._retry_policy.get_retries_for_timeout(),
                self._retry_policy.get_retries_for_connection_error(),
                self._retry_policy.RateLimitErrorRetries,
                self._retry_policy.InternalServerErrorRetries,
                self._retry_policy.BadGatewayRetries,
                self._retry_policy.ServiceUnavailableRetries,
                self._retry_policy.GatewayTimeoutRetries,
            )
        else:
            loop_max = max_retries

        last_exc: Exception | None = None

        cb = self._for_callbacks(options)
        session = _session_of(self)
        with self._request_callbacks(cb):
            for attempt in range(loop_max + 1):
                try:
                    result, http_response = self._request_raw_with_response(options, agentcc_params)
                    if self._callbacks:
                        self._dispatch_callback(
                            "on_request_end",
                            cb,
                            self._for_callback_response(_callback_response(result, response=http_response)),
                        )
                    _track_session(session, _callback_response(result, response=http_response))
                    return result
                except APIStatusError as exc:
                    last_exc = exc
                    if self._should_retry(exc.status_code, attempt, max_retries):
                        resp_headers = (
                            dict(exc.response.headers) if exc.response and hasattr(exc.response, "headers") else None
                        )
                        delay = self._calculate_delay(attempt, resp_headers)
                        self._dispatch_callback("on_retry", cb, self._for_callback_error(exc), attempt + 1, delay)
                        time.sleep(delay)
                        continue
                    raise
                except APITimeoutError as exc:
                    last_exc = exc
                    effective_max = (
                        self._retry_policy.get_retries_for_timeout() if self._retry_policy is not None else max_retries
                    )
                    if attempt < effective_max:
                        delay = self._calculate_delay(attempt)
                        self._dispatch_callback("on_retry", cb, self._for_callback_error(exc), attempt + 1, delay)
                        time.sleep(delay)
                        continue
                    raise
                except APIConnectionError as exc:
                    last_exc = exc
                    effective_max = (
                        self._retry_policy.get_retries_for_connection_error()
                        if self._retry_policy is not None
                        else max_retries
                    )
                    if attempt < effective_max:
                        delay = self._calculate_delay(attempt)
                        self._dispatch_callback("on_retry", cb, self._for_callback_error(exc), attempt + 1, delay)
                        time.sleep(delay)
                        continue
                    raise

            if last_exc is not None:
                raise last_exc
            raise no_attempt_error(loop_max, self._retry_policy)

    def _stream_request(
        self,
        options: RequestOptions,
        agentcc_params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """Execute a streaming request and return the raw response."""
        _refuse_after_helper()
        url = self._build_url(options.url)
        headers = self._build_headers(options, agentcc_params, stream=True)
        timeout = for_call(options.timeout, self._timeout) or self._timeout
        client = self._ensure_client()
        _refuse_after_helper()
        self._guard_send(url, headers, client)
        request = client.build_request(
            method=options.method,
            url=url,
            params=self._query(url),
            json=options.body,
            headers=headers,
            timeout=timeout,
        )
        self._guard_send(str(request.url), request.headers, client)

        dispatched = _attach_dispatch_tracker(request)
        try:
            response = client.send(request, follow_redirects=False, stream=True)
        except httpx.TimeoutException as e:
            pre_dispatch = _is_pre_dispatch_error(e, dispatched=dispatched(), client=client)
            err = APITimeoutError(f"Request timed out: {e}", request_not_sent=pre_dispatch)
            err._pre_dispatch = pre_dispatch  # type: ignore[attr-defined]
            raise err from e
        except httpx.ConnectError as e:
            pre_dispatch = _is_pre_dispatch_error(e, dispatched=dispatched(), client=client)
            err = APIConnectionError(f"Connection error: {e}", request_not_sent=pre_dispatch)
            err._pre_dispatch = pre_dispatch  # type: ignore[attr-defined]
            raise err from e

        if response.status_code >= 300 or response.status_code == 246:
            try:
                response.read()
                if response.status_code == 246:
                    self._process_guardrail_warning(response)
                self._process_error(response)
            finally:
                response.close()

        return response

    def _open_stream(self, options: RequestOptions, agentcc_params: dict[str, Any] | None, chunk_cls: type[Any]) -> Any:
        """A `Stream` over a streaming request, with the same callbacks and session accounting as
        a plain request: `on_request_start` now, `on_stream_start` once the response is in,
        `on_stream_chunk` per event, and when the stream closes `on_stream_end`, `on_request_end`
        and the session's counters (`on_error` instead if it failed, and then nothing is added to
        the session). A stream that the program stops before its end did not fail: its
        `StreamInfo` says `stopped_early`. The session is the one active when the request starts,
        as for a plain request."""
        from fi.gateway._streaming import Stream
        from fi.gateway.callbacks.base import CallbackResponse, StreamInfo

        cb = self._for_callbacks(options)
        session = _session_of(self)
        self._dispatch_callback("on_request_start", cb)
        try:
            with transport_errors():
                response = self._stream_request(options, agentcc_params)
        except Exception as exc:
            self._dispatch_callback("on_error", cb, self._for_callback_error(exc))
            raise

        def on_finish(stream: Any, error: Exception | None) -> None:
            if error is not None:
                self._dispatch_callback("on_error", cb, self._for_callback_error(error))
                return
            stream_result = _stream_result(stream)
            self._record_cost(cb, stream_result)
            info = self._for_callback_stream_info(
                StreamInfo(
                    agentcc=stream.agentcc, chunk_count=stream.chunk_count, usage=stream.usage, stopped_early=stream.stopped_early
                )
            )
            self._dispatch_callback("on_stream_end", cb, info, self._for_callback_stream_payload(stream.completion))
            if self._callbacks:
                self._dispatch_callback(
                    "on_request_end",
                    cb,
                    self._for_callback_response(
                        CallbackResponse(
                            status_code=response.status_code,
                            headers=dict(response.headers),
                            agentcc=stream.agentcc,
                            body=None,
                        )
                    ),
                )
            _track_session(session, stream_result)

        stream = Stream(
            response,
            chunk_cls,
            on_chunk=lambda chunk: self._dispatch_callback("on_stream_chunk", cb, self._for_callback_stream_payload(chunk)),
            on_finish=on_finish,
            fold_final_chunk=self._folds_final_chunk(options, agentcc_params, chunk_cls),
        )
        self._dispatch_callback("on_stream_start", cb, self._for_callback_stream_info(StreamInfo(agentcc=stream.agentcc)))
        return stream

    def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._client is not None and self._owns_client:
            self._client.close()
            self._client = None


class AsyncBaseClient(BaseClient):
    """Asynchronous HTTP transport with retry."""

    _client: httpx.AsyncClient | None
    _owns_client: bool

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._client = None
        self._owns_client = True
        if self._custom_http_client is not None:
            self._client = self._custom_http_client
            self._owns_client = False

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                mounts=_guard.direct_async_mounts(self._limits()),
                timeout=self._timeout,
                limits=self._limits(),
            )
            self._owns_client = True
        return self._client

    async def _request_with_response(
        self,
        options: RequestOptions,
        response_cls: type[T],
        agentcc_params: dict[str, Any] | None = None,
    ) -> tuple[T, httpx.Response]:
        url = self._build_url(options.url)
        headers = self._build_headers(options, agentcc_params)
        timeout = for_call(options.timeout, self._timeout) or self._timeout
        client = self._ensure_client()
        self._guard_send(url, headers, client)
        request = client.build_request(
            method=options.method,
            url=url,
            params=self._query(url),
            headers=headers,
            timeout=timeout,
            **_payload(options),
        )
        self._guard_send(str(request.url), request.headers, client)

        dispatched = _attach_dispatch_tracker(request, is_async=True)
        try:
            response = await client.send(request, follow_redirects=False)
        except httpx.TimeoutException as e:
            pre_dispatch = _is_pre_dispatch_error(e, dispatched=dispatched(), client=client)
            err = APITimeoutError(f"Request timed out: {e}", request_not_sent=pre_dispatch)
            err._pre_dispatch = pre_dispatch  # type: ignore[attr-defined]
            raise err from e
        except httpx.ConnectError as e:
            pre_dispatch = _is_pre_dispatch_error(e, dispatched=dispatched(), client=client)
            err = APIConnectionError(f"Connection error: {e}", request_not_sent=pre_dispatch)
            err._pre_dispatch = pre_dispatch  # type: ignore[attr-defined]
            raise err from e

        if response.status_code == 246:
            self._process_guardrail_warning(response)

        if response.status_code >= 300:
            self._process_error(response)

        return self._process_response_body(response, response_cls, options), response

    async def _request(
        self,
        options: RequestOptions,
        response_cls: type[T],
        agentcc_params: dict[str, Any] | None = None,
    ) -> T:
        result, _ = await self._request_with_response(options, response_cls, agentcc_params)
        return result

    async def _request_with_retry(
        self,
        options: RequestOptions,
        response_cls: type[T],
        agentcc_params: dict[str, Any] | None = None,
    ) -> T:
        max_retries = options.max_retries if options.max_retries is not None else self._max_retries

        # When retry_policy is set, use the highest per-type limit as the loop bound
        if self._retry_policy is not None:
            loop_max = max(
                self._retry_policy.get_retries_for_timeout(),
                self._retry_policy.get_retries_for_connection_error(),
                self._retry_policy.RateLimitErrorRetries,
                self._retry_policy.InternalServerErrorRetries,
                self._retry_policy.BadGatewayRetries,
                self._retry_policy.ServiceUnavailableRetries,
                self._retry_policy.GatewayTimeoutRetries,
            )
        else:
            loop_max = max_retries

        last_exc: Exception | None = None

        cb = self._for_callbacks(options)
        session = _session_of(self)
        marks = _file_marks(options)
        with self._request_callbacks(cb):
            for attempt in range(loop_max + 1):
                try:
                    result, http_response = await self._request_with_response(options, response_cls, agentcc_params)
                    self._record_cost(cb, result)
                    if self._callbacks:
                        self._dispatch_callback(
                            "on_request_end",
                            cb,
                            self._for_callback_response(_callback_response(result, response=http_response)),
                        )
                    _track_session(session, result)
                    return result
                except APIStatusError as exc:
                    last_exc = exc
                    if self._should_retry(exc.status_code, attempt, max_retries) and self._prepare_resend(
                        options, exc, marks
                    ):
                        resp_headers = (
                            dict(exc.response.headers) if exc.response and hasattr(exc.response, "headers") else None
                        )
                        delay = self._calculate_delay(attempt, resp_headers)
                        self._dispatch_callback("on_retry", cb, self._for_callback_error(exc), attempt + 1, delay)
                        await anyio.sleep(delay)
                        continue
                    raise
                except APITimeoutError as exc:
                    last_exc = exc
                    effective_max = (
                        self._retry_policy.get_retries_for_timeout() if self._retry_policy is not None else max_retries
                    )
                    if attempt < effective_max and self._prepare_resend(options, exc, marks):
                        delay = self._calculate_delay(attempt)
                        self._dispatch_callback("on_retry", cb, self._for_callback_error(exc), attempt + 1, delay)
                        await anyio.sleep(delay)
                        continue
                    raise
                except APIConnectionError as exc:
                    last_exc = exc
                    effective_max = (
                        self._retry_policy.get_retries_for_connection_error()
                        if self._retry_policy is not None
                        else max_retries
                    )
                    if attempt < effective_max and self._prepare_resend(options, exc, marks):
                        delay = self._calculate_delay(attempt)
                        self._dispatch_callback("on_retry", cb, self._for_callback_error(exc), attempt + 1, delay)
                        await anyio.sleep(delay)
                        continue
                    raise

            if last_exc is not None:
                raise last_exc
            raise no_attempt_error(loop_max, self._retry_policy)

    async def _request_raw_with_response(
        self,
        options: RequestOptions,
        agentcc_params: dict[str, Any] | None = None,
    ) -> tuple[bytes, httpx.Response]:
        """Execute a single HTTP request and return ``(raw_bytes, http_response)``."""
        url = self._build_url(options.url)
        headers = self._build_headers(options, agentcc_params)
        timeout = for_call(options.timeout, self._timeout) or self._timeout
        client = self._ensure_client()
        self._guard_send(url, headers, client)
        request = client.build_request(
            method=options.method,
            url=url,
            params=self._query(url),
            headers=headers,
            timeout=timeout,
            **_payload(options),
        )
        self._guard_send(str(request.url), request.headers, client)

        dispatched = _attach_dispatch_tracker(request, is_async=True)
        try:
            response = await client.send(request, follow_redirects=False)
        except httpx.TimeoutException as e:
            pre_dispatch = _is_pre_dispatch_error(e, dispatched=dispatched(), client=client)
            err = APITimeoutError(f"Request timed out: {e}", request_not_sent=pre_dispatch)
            err._pre_dispatch = pre_dispatch  # type: ignore[attr-defined]
            raise err from e
        except httpx.ConnectError as e:
            pre_dispatch = _is_pre_dispatch_error(e, dispatched=dispatched(), client=client)
            err = APIConnectionError(f"Connection error: {e}", request_not_sent=pre_dispatch)
            err._pre_dispatch = pre_dispatch  # type: ignore[attr-defined]
            raise err from e

        if response.status_code == 246:
            self._process_guardrail_warning(response)

        if response.status_code < 300:
            _refuse_web_page(response, options)

        if response.status_code >= 300:
            self._process_error(response)

        self._record_raw_cost(options, response)
        return response.content, response

    async def _request_raw(
        self,
        options: RequestOptions,
        agentcc_params: dict[str, Any] | None = None,
    ) -> bytes:
        """Execute a single HTTP request and return the raw response bytes."""
        result, _ = await self._request_raw_with_response(options, agentcc_params)
        return result

    async def _request_raw_with_retry(
        self,
        options: RequestOptions,
        agentcc_params: dict[str, Any] | None = None,
    ) -> bytes:
        """Execute a raw-bytes request with retry logic."""
        max_retries = options.max_retries if options.max_retries is not None else self._max_retries

        if self._retry_policy is not None:
            loop_max = max(
                self._retry_policy.get_retries_for_timeout(),
                self._retry_policy.get_retries_for_connection_error(),
                self._retry_policy.RateLimitErrorRetries,
                self._retry_policy.InternalServerErrorRetries,
                self._retry_policy.BadGatewayRetries,
                self._retry_policy.ServiceUnavailableRetries,
                self._retry_policy.GatewayTimeoutRetries,
            )
        else:
            loop_max = max_retries

        last_exc: Exception | None = None

        cb = self._for_callbacks(options)
        session = _session_of(self)
        with self._request_callbacks(cb):
            for attempt in range(loop_max + 1):
                try:
                    result, http_response = await self._request_raw_with_response(options, agentcc_params)
                    if self._callbacks:
                        self._dispatch_callback(
                            "on_request_end",
                            cb,
                            self._for_callback_response(_callback_response(result, response=http_response)),
                        )
                    _track_session(session, _callback_response(result, response=http_response))
                    return result
                except APIStatusError as exc:
                    last_exc = exc
                    if self._should_retry(exc.status_code, attempt, max_retries):
                        resp_headers = (
                            dict(exc.response.headers) if exc.response and hasattr(exc.response, "headers") else None
                        )
                        delay = self._calculate_delay(attempt, resp_headers)
                        self._dispatch_callback("on_retry", cb, self._for_callback_error(exc), attempt + 1, delay)
                        await anyio.sleep(delay)
                        continue
                    raise
                except APITimeoutError as exc:
                    last_exc = exc
                    effective_max = (
                        self._retry_policy.get_retries_for_timeout() if self._retry_policy is not None else max_retries
                    )
                    if attempt < effective_max:
                        delay = self._calculate_delay(attempt)
                        self._dispatch_callback("on_retry", cb, self._for_callback_error(exc), attempt + 1, delay)
                        await anyio.sleep(delay)
                        continue
                    raise
                except APIConnectionError as exc:
                    last_exc = exc
                    effective_max = (
                        self._retry_policy.get_retries_for_connection_error()
                        if self._retry_policy is not None
                        else max_retries
                    )
                    if attempt < effective_max:
                        delay = self._calculate_delay(attempt)
                        self._dispatch_callback("on_retry", cb, self._for_callback_error(exc), attempt + 1, delay)
                        await anyio.sleep(delay)
                        continue
                    raise

            if last_exc is not None:
                raise last_exc
            raise no_attempt_error(loop_max, self._retry_policy)

    async def _stream_request(
        self,
        options: RequestOptions,
        agentcc_params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url = self._build_url(options.url)
        headers = self._build_headers(options, agentcc_params, stream=True)
        timeout = for_call(options.timeout, self._timeout) or self._timeout
        client = self._ensure_client()
        self._guard_send(url, headers, client)
        request = client.build_request(
            method=options.method,
            url=url,
            params=self._query(url),
            json=options.body,
            headers=headers,
            timeout=timeout,
        )
        self._guard_send(str(request.url), request.headers, client)

        dispatched = _attach_dispatch_tracker(request, is_async=True)
        try:
            response = await client.send(request, follow_redirects=False, stream=True)
        except httpx.TimeoutException as e:
            pre_dispatch = _is_pre_dispatch_error(e, dispatched=dispatched(), client=client)
            err = APITimeoutError(f"Request timed out: {e}", request_not_sent=pre_dispatch)
            err._pre_dispatch = pre_dispatch  # type: ignore[attr-defined]
            raise err from e
        except httpx.ConnectError as e:
            pre_dispatch = _is_pre_dispatch_error(e, dispatched=dispatched(), client=client)
            err = APIConnectionError(f"Connection error: {e}", request_not_sent=pre_dispatch)
            err._pre_dispatch = pre_dispatch  # type: ignore[attr-defined]
            raise err from e

        if response.status_code >= 300 or response.status_code == 246:
            try:
                await response.aread()
                if response.status_code == 246:
                    self._process_guardrail_warning(response)
                self._process_error(response)
            finally:
                await response.aclose()

        return response

    async def _open_stream(self, options: RequestOptions, agentcc_params: dict[str, Any] | None, chunk_cls: type[Any]) -> Any:
        """See `SyncBaseClient._open_stream`; returns an `AsyncStream`."""
        from fi.gateway._streaming import AsyncStream
        from fi.gateway.callbacks.base import CallbackResponse, StreamInfo

        cb = self._for_callbacks(options)
        session = _session_of(self)
        self._dispatch_callback("on_request_start", cb)
        try:
            with transport_errors():
                response = await self._stream_request(options, agentcc_params)
        except Exception as exc:
            self._dispatch_callback("on_error", cb, self._for_callback_error(exc))
            raise

        def on_finish(stream: Any, error: Exception | None) -> None:
            if error is not None:
                self._dispatch_callback("on_error", cb, self._for_callback_error(error))
                return
            stream_result = _stream_result(stream)
            self._record_cost(cb, stream_result)
            info = self._for_callback_stream_info(
                StreamInfo(
                    agentcc=stream.agentcc, chunk_count=stream.chunk_count, usage=stream.usage, stopped_early=stream.stopped_early
                )
            )
            self._dispatch_callback("on_stream_end", cb, info, self._for_callback_stream_payload(stream.completion))
            if self._callbacks:
                self._dispatch_callback(
                    "on_request_end",
                    cb,
                    self._for_callback_response(
                        CallbackResponse(
                            status_code=response.status_code,
                            headers=dict(response.headers),
                            agentcc=stream.agentcc,
                            body=None,
                        )
                    ),
                )
            _track_session(session, stream_result)

        stream = AsyncStream(
            response,
            chunk_cls,
            on_chunk=lambda chunk: self._dispatch_callback("on_stream_chunk", cb, self._for_callback_stream_payload(chunk)),
            on_finish=on_finish,
            fold_final_chunk=self._folds_final_chunk(options, agentcc_params, chunk_cls),
        )
        self._dispatch_callback("on_stream_start", cb, self._for_callback_stream_info(StreamInfo(agentcc=stream.agentcc)))
        return stream

    async def aclose(self) -> None:
        """Close the underlying async HTTP client."""
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None
