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
    stopped_early: bool = False  # for on_stream_end: the program closed the stream before its end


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

# Body keys other than `messages` that carry user or model text.
_TEXT_KEYS = ("prompt", "input", "instructions")


def _redact_message(message: Any) -> Any:
    """One chat message with its text removed: the content, and the arguments of any tool
    call (the model writes user data into those too)."""
    if not isinstance(message, dict):
        return message
    out = dict(message)
    if out.get("content") is not None:
        out["content"] = REDACTED
    if isinstance(out.get("tool_calls"), list):
        out["tool_calls"] = [
            {**call, "function": {**call["function"], "arguments": REDACTED}}
            if isinstance(call, dict) and isinstance(call.get("function"), dict) and call["function"].get("arguments") is not None
            else call
            for call in out["tool_calls"]
        ]
    if isinstance(out.get("function_call"), dict) and out["function_call"].get("arguments") is not None:
        out["function_call"] = {**out["function_call"], "arguments": REDACTED}
    return out


def redact_body(body: Any) -> Any:
    """A copy of a request body with every message text replaced by ``[REDACTED]``: chat
    message content and tool-call arguments, and the `prompt` / `input` / `instructions`
    of the other endpoints. Each entry of a batch `requests` list is redacted the same
    way. Anything else (model, parameters, tool schemas) is kept."""
    if not isinstance(body, dict):
        return body
    out = dict(body)
    if isinstance(out.get("messages"), list):
        out["messages"] = [_redact_message(m) for m in out["messages"]]
    if isinstance(out.get("requests"), list):
        out["requests"] = [redact_body(r) for r in out["requests"]]
    for key in _TEXT_KEYS:
        if out.get(key) is not None:
            out[key] = REDACTED
    return out


def redact_callback_request(request: CallbackRequest) -> CallbackRequest:
    """Return a copy of *request* with message content replaced by ``[REDACTED]``
    (see `redact_body`). A request without a dict body is returned unchanged."""
    if not isinstance(request.body, dict):
        return request
    body = redact_body(request.body)
    if body == request.body:
        return request  # nothing to redact: the same object, as before
    return CallbackRequest(method=request.method, url=request.url, headers=request.headers, body=body)


def _redact_response_message(message: Any) -> Any:
    """Redact assistant content, refusal text, and tool/function arguments in a message or delta dict."""
    if not isinstance(message, dict):
        return message
    out = _redact_message(message)
    if out.get("refusal") is not None:
        out["refusal"] = REDACTED
    return out


def redact_response_body(body: Any) -> Any:
    """Return a copy of a gateway response dict with assistant text and tool-call arguments
    replaced by ``[REDACTED]``, while preserving status, model, usage, and structural metadata."""
    if not isinstance(body, dict):
        return body
    out = dict(body)
    if isinstance(out.get("choices"), list):
        redacted_choices = []
        for choice in out["choices"]:
            if not isinstance(choice, dict):
                redacted_choices.append(choice)
                continue
            c = dict(choice)
            if isinstance(c.get("message"), dict):
                c["message"] = _redact_response_message(c["message"])
            if isinstance(c.get("delta"), dict):
                c["delta"] = _redact_response_message(c["delta"])
            if c.get("text") is not None:
                c["text"] = REDACTED
            redacted_choices.append(c)
        out["choices"] = redacted_choices
    return out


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
        copy = type(payload).model_validate(redacted)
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
