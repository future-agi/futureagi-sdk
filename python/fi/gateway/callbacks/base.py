"""Callback handler base class and data types."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class CallbackRequest:
    """Request info passed to callbacks."""
    method: str
    url: str
    headers: dict[str, str]
    body: dict[str, Any] | None


@dataclass
class CallbackResponse:
    """Response info passed to callbacks."""
    status_code: int
    headers: dict[str, str]
    agentcc: Any = None  # AgentCCMetadata
    body: dict[str, Any] | None = None


@dataclass
class StreamInfo:
    """Stream metadata passed to stream callbacks."""
    agentcc: Any = None  # AgentCCMetadata
    chunk_count: int = 0
    usage: Any = None  # the token counts the stream reported; set for on_stream_end


class CallbackHandler:
    """Abstract base for callback handlers.

    Override any methods you need — all have no-op default implementations.
    """

    def on_request_start(self, request: CallbackRequest) -> None:
        """Called before a request is sent."""

    def on_request_end(self, request: CallbackRequest, response: CallbackResponse) -> None:
        """Called after a successful response."""

    def on_stream_start(self, request: CallbackRequest, stream: StreamInfo) -> None:
        """Called when a streaming response starts."""

    def on_stream_chunk(self, request: CallbackRequest, chunk: Any) -> None:
        """Called for each streaming chunk."""

    def on_stream_end(self, request: CallbackRequest, stream: StreamInfo, completion: Any) -> None:
        """Called when a streaming response ends."""

    def on_error(self, request: CallbackRequest, error: Exception) -> None:
        """Called when a request fails."""

    def on_retry(self, request: CallbackRequest, error: Exception, attempt: int, delay: float) -> None:
        """Called before a retry attempt."""

    def on_guardrail_warning(self, request: CallbackRequest, warning: Any) -> None:
        """Called when a guardrail warning (246) is raised."""

    def on_guardrail_block(self, request: CallbackRequest, error: Any) -> None:
        """Called when a guardrail block (446) is raised."""

    def on_cache_hit(self, request: CallbackRequest, response: CallbackResponse, cache_type: str) -> None:
        """Called when a cache hit is detected."""

    def on_cost_update(self, request: CallbackRequest, cost: float, cumulative_cost: float) -> None:
        """Called after every request when cost is tracked."""

    def on_budget_warning(self, request: CallbackRequest, current_spend: float, max_budget: float, percent_used: float) -> None:
        """Called when spend exceeds warning threshold (default 80%)."""

    def on_fallback(self, request: CallbackRequest, original_model: str, fallback_model: str, reason: str) -> None:
        """Called when a fallback provider/model is used."""

    def on_session_start(self, session: Any) -> None:
        """Called when a session context manager enters."""

    def on_session_end(self, session: Any, total_cost: float, request_count: int, total_tokens: int) -> None:
        """Called when a session context manager exits."""


REDACTED = "[REDACTED]"

# Redaction keeps what is listed here and hides the rest, so a field no list knows (a new endpoint,
# a provider's extension, `extra_body`) is hidden and not passed on.

# Kept whole: the caller's settings and labels, and measurements.
_SETTINGS = frozenset(
    "agentcc agentcc_metadata billed_units cache_control categories category_scores embedding functions include "
    "logit_bias metadata modalities properties request_metadata response_format schema stop stream_options "
    "timeout timestamp_granularities tool_choice tools usage user".split()
)
# A string is kept: identifiers, types and options.
_NAMES = frozenset(
    "background batch_id cache_namespace cache_ttl call_id code completed_at completion_window container_id "
    "created_at custom_id effort encoding_format endpoint file_id finish_reason format guardrail_policy id "
    "input_file_id item_id language model name object output_format owned_by phase previous_response_id "
    "prompt_cache_key provider purpose quality reason reasoning_effort request_id role safety_identifier "
    "service_tier session_id size status style system_fingerprint task tool_call_id trace_id truncation type "
    "user_id verbosity voice".split()
)
# Looked into: the objects and lists the endpoints answer with.
_PARTS = frozenset(
    "audio body choices content custom data delta error format function function_call incomplete_details item "
    "message messages meta output part reasoning requests response results segments summary text thinking "
    "tool_calls words".split()
)


def _redact(value: Any, key: str, parent: str) -> Any:
    """The value of the field `key` (or one entry of the list in it), without user or model text."""
    if value is None or isinstance(value, (bool, int, float)) or key in _SETTINGS:
        return value
    if isinstance(value, str):
        # `code` is an error's code, but also the program a code interpreter call runs.
        kept = key in _NAMES and (key != "code" or parent in ("", "error"))
        return value if kept else REDACTED
    if isinstance(value, (dict, list, tuple)) and not value:
        return value
    if key in _PARTS and isinstance(value, dict):
        return _redact_fields(value, key)
    if key in _PARTS and isinstance(value, (list, tuple)):
        return [
            _redact_fields(entry, key) if isinstance(entry, dict) else _redact(entry, "", key) for entry in value
        ]
    return REDACTED


def _redact_fields(fields: dict[str, Any], key: str = "") -> dict[str, Any]:
    """An object in the field `key`. The content of a chat message is hidden whole, also when it is a list of parts."""
    whole = ("content",) if key in ("messages", "message", "delta") else ()
    return {
        name: REDACTED if name in whole and value is not None else _redact(value, name, key)
        for name, value in fields.items()
    }


def redact_body(body: Any) -> Any:
    """A copy of a request body with every user and model text replaced by ``[REDACTED]``: messages
    and tool-call arguments, prompts, inputs, instructions, queries and documents, and any field
    this client does not know. The model, the parameters, the tool schemas, `metadata` and `user`
    are kept. Each entry of a batch `requests` list is redacted the same way."""
    return _redact_fields(body) if isinstance(body, dict) else body


def redact_callback_request(request: CallbackRequest) -> CallbackRequest:
    """Return a copy of *request* with message content replaced by ``[REDACTED]``
    (see `redact_body`). A request without a dict body is returned unchanged."""
    if not isinstance(request.body, dict):
        return request
    body = redact_body(request.body)
    if body == request.body:
        return request  # nothing to redact: the same object, as before
    return CallbackRequest(method=request.method, url=request.url, headers=request.headers, body=body)


def redact_response_body(body: Any) -> Any:
    """Return a copy of a gateway response dict, of any endpoint, with every text replaced by
    ``[REDACTED]``, while preserving identifiers, status, model, usage, scores and embeddings."""
    return _redact_fields(body) if isinstance(body, dict) else body


def redact_agentcc_metadata(meta: Any) -> Any:
    """Return a copy of *meta* with ``http_response`` detached so callbacks cannot inspect
    unredacted response bytes."""
    if meta is None:
        return None
    if hasattr(meta, "model_copy"):
        return meta.model_copy(update={"http_response": None})
    return meta


def redact_callback_response(response: CallbackResponse) -> CallbackResponse:
    """Return a copy of *response* with assistant text/tool arguments redacted and
    ``agentcc.http_response`` cleared. A body that is not a JSON object (raw bytes such as
    file content or audio, or a list) cannot be redacted field by field, so it is dropped."""
    return CallbackResponse(
        status_code=response.status_code,
        headers=dict(response.headers),
        agentcc=redact_agentcc_metadata(response.agentcc),
        body=redact_response_body(response.body) if isinstance(response.body, dict) else None,
    )


def redact_stream_payload(payload: Any) -> Any:
    """Return a copy of a stream chunk or assembled completion with assistant text and
    tool-call arguments redacted, leaving the caller's object untouched."""
    if payload is None:
        return None
    if isinstance(payload, dict):
        return redact_response_body(payload)
    if hasattr(payload, "model_dump") and hasattr(type(payload), "model_validate"):
        redacted = redact_response_body(payload.model_dump())
        try:
            copy = type(payload).model_validate(redacted)
        except ValueError:  # a field that must hold more than a string: the stream must not fail for it
            copy = type(payload).model_construct(**redacted)
        if hasattr(copy, "agentcc") and getattr(copy, "agentcc", None) is not None:
            copy.agentcc = redact_agentcc_metadata(copy.agentcc)
        return copy
    return payload


def redact_callback_error(error: Exception) -> Exception:
    """Return a sanitized copy of *error* for callbacks when ``redact_messages=True``.

    Retains HTTP status code and exception class while omitting unrestricted provider error
    text and raw HTTP response bodies. The original exception is still raised to callers.
    """
    from fi.gateway._exceptions import APIStatusError

    err_cls = type(error)
    redacted_msg = f"{err_cls.__name__} ({REDACTED})"
    if isinstance(error, APIStatusError):
        try:
            return err_cls(
                message=redacted_msg,
                status_code=error.status_code,
                type=error.type,
                code=error.code,
                param=None,
                response=None,
                body=None,
                request_id=error.request_id,
            )
        except TypeError:
            return APIStatusError(
                message=redacted_msg,
                status_code=error.status_code,
                type=error.type,
                code=error.code,
                param=None,
                response=None,
                body=None,
                request_id=error.request_id,
            )
    try:
        return err_cls(redacted_msg)
    except Exception:
        return Exception(redacted_msg)
