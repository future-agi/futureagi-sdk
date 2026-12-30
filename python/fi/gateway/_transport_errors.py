"""Errors of a request that got no usable answer. Each is an error of this package and also the ``httpx`` or ``json``
error that earlier releases let through, so code that catches either one works.

Apart from ``_exceptions`` because they need ``httpx``, which ``import fi.gateway`` does not load. The classes are
defined one by one, so that they can be pickled."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any

import httpx

from fi.gateway._exceptions import AgentCCError, APIConnectionError, APIStatusError, APITimeoutError, StreamError
from fi.gateway._utils import request_for_error, response_for_error


class ConnectionLostError(AgentCCError, httpx.TransportError):
    """The connection failed after the request may have gone out, so the gateway may have run it, and charged for
    it. It is not an ``APIConnectionError``: code that treats that one as "not sent" must not treat this one so.
    What is raised is also the ``httpx`` error of the failure, such as ``httpx.ReadError``."""


class ConnectionLostNetworkError(ConnectionLostError, httpx.NetworkError):
    pass


class ConnectionLostConnectError(ConnectionLostError, httpx.ConnectError):
    pass


class ConnectionLostReadError(ConnectionLostError, httpx.ReadError):
    pass


class ConnectionLostWriteError(ConnectionLostError, httpx.WriteError):
    pass


class ConnectionLostCloseError(ConnectionLostError, httpx.CloseError):
    pass


class ConnectionLostProtocolError(ConnectionLostError, httpx.ProtocolError):
    pass


class ConnectionLostRemoteProtocolError(ConnectionLostError, httpx.RemoteProtocolError):
    pass


class RequestTimeoutError(APITimeoutError, httpx.TimeoutException):
    pass


class RequestConnectTimeoutError(APITimeoutError, httpx.ConnectTimeout):
    pass


class RequestReadTimeoutError(APITimeoutError, httpx.ReadTimeout):
    pass


class RequestWriteTimeoutError(APITimeoutError, httpx.WriteTimeout):
    pass


class RequestPoolTimeoutError(APITimeoutError, httpx.PoolTimeout):
    pass


class ProxyConnectionError(APIConnectionError, httpx.ProxyError):
    pass


class URLSchemeError(APIConnectionError, httpx.UnsupportedProtocol):
    pass


class InvalidURLError(APIConnectionError, httpx.InvalidURL):
    pass


class InvalidRequestError(AgentCCError, httpx.LocalProtocolError):
    pass


class AnswerDecodingError(AgentCCError, httpx.DecodingError):
    pass


_LOST = "Connection lost"
_TIMEOUT = "Request timed out"
_NOT_SENT = "Connection error"
# For each error: the class to raise and the start of its text. A subclass that is not listed is raised as the first
# of its parents that is.
_RAISED_AS: dict[type[Exception], tuple[type[AgentCCError], str]] = {
    httpx.TransportError: (ConnectionLostError, _LOST),
    httpx.NetworkError: (ConnectionLostNetworkError, _LOST),
    httpx.ConnectError: (ConnectionLostConnectError, _LOST),
    httpx.ReadError: (ConnectionLostReadError, _LOST),
    httpx.WriteError: (ConnectionLostWriteError, _LOST),
    httpx.CloseError: (ConnectionLostCloseError, _LOST),
    httpx.ProtocolError: (ConnectionLostProtocolError, _LOST),
    httpx.RemoteProtocolError: (ConnectionLostRemoteProtocolError, _LOST),
    httpx.TimeoutException: (RequestTimeoutError, _TIMEOUT),
    httpx.ConnectTimeout: (RequestConnectTimeoutError, _TIMEOUT),
    httpx.ReadTimeout: (RequestReadTimeoutError, _TIMEOUT),
    httpx.WriteTimeout: (RequestWriteTimeoutError, _TIMEOUT),
    httpx.PoolTimeout: (RequestPoolTimeoutError, _TIMEOUT),
    httpx.ProxyError: (ProxyConnectionError, _NOT_SENT),
    httpx.UnsupportedProtocol: (URLSchemeError, _NOT_SENT),
    httpx.InvalidURL: (InvalidURLError, _NOT_SENT),
    httpx.LocalProtocolError: (InvalidRequestError, "The request is not valid HTTP"),
    httpx.DecodingError: (AnswerDecodingError, "The answer cannot be decoded"),
}


@contextmanager
def transport_errors() -> Iterator[None]:
    """Raise the httpx failures the retry loops do not handle as errors of this package. It wraps the loops, so such
    a request is not sent again: the gateway may have run it. Only a request that did not reach the gateway, or that
    ran into a time limit, is an ``APIConnectionError``."""
    try:
        yield
    except (httpx.TransportError, httpx.DecodingError, httpx.InvalidURL) as exc:
        raised, text = next(_RAISED_AS[cls] for cls in type(exc).__mro__ if cls in _RAISED_AS)
        quotes_a_header = isinstance(exc, httpx.LocalProtocolError) and "header" in str(exc).lower()
        if quotes_a_header:
            # The httpx error shows the header value, which can be the API key.
            error = raised(
                f"{text}. Check the API key and the headers for a line break or another character that a header "
                "cannot hold."
            )
        else:
            error = raised(f"{text}: {str(exc) or type(exc).__name__}")
        if isinstance(error, httpx.RequestError):
            with suppress(RuntimeError):  # raised without a request
                error.request = request_for_error(exc.request)  # type: ignore[union-attr]
        raise error from (None if quotes_a_header else exc)


class _JSONDecodeError(json.JSONDecodeError):
    """``json.JSONDecodeError``, made from a text alone."""

    def __init__(self, message: str) -> None:
        ValueError.__init__(self, message)
        self.msg, self.doc, self.pos, self.lineno, self.colno = message, "", 0, 1, 1


class AnswerNotJSONError(APIStatusError, _JSONDecodeError):
    pass


def not_json_error(response: httpx.Response, content: bytes | None = None) -> AnswerNotJSONError:
    """A success status whose body did not come from the gateway, such as a proxy's sign-in page. ``content`` is the
    body when it was read as a stream."""
    content_type = response.headers.get("content-type", "no content type")
    return AnswerNotJSONError(
        f"The answer is not JSON ({content_type}). Check that base_url is the address of the gateway.",
        status_code=response.status_code,
        response=response if content is None else response_for_error(response, content),
        request_id=response.headers.get("x-agentcc-request-id"),
    )


# Of these, the errors for JSON of another shape are a ValueError, as pydantic's ValidationError is: that class
# cannot have subclasses.


class UnexpectedAnswerError(APIStatusError, ValueError):
    pass


class StreamNotJSONError(StreamError, _JSONDecodeError):
    pass


class UnexpectedStreamAnswerError(StreamError, ValueError):
    pass


class EmptyStreamError(StreamError, IndexError):
    pass


def _shape_problem(exc: Exception) -> str:
    """The first field a pydantic ``ValidationError`` is about, and what is wrong with it. The answer's own text is
    not repeated."""
    errors = exc.errors() if hasattr(exc, "errors") else []
    if not errors:
        return "it has another structure"
    field = ".".join(str(part) for part in errors[0]["loc"])
    return f"{field}: {errors[0]['msg']}" if field else str(errors[0]["msg"])


def unexpected_answer_error(response: httpx.Response, exc: Exception) -> UnexpectedAnswerError:
    """A success status with JSON that the endpoint does not answer. ``exc`` says what is wrong with it."""
    return UnexpectedAnswerError(
        f"The answer is not as expected ({_shape_problem(exc)}). Check that base_url is the address of the gateway.",
        status_code=response.status_code,
        response=response,
        request_id=response.headers.get("x-agentcc-request-id"),
    )


def unexpected_stream_answer_error(exc: Exception) -> StreamError:
    """The JSON answer to a stream request that cannot be read, or is not what the endpoint answers."""
    if isinstance(exc, json.JSONDecodeError):
        return StreamNotJSONError(f"The answer is not valid JSON: {exc}")
    return UnexpectedStreamAnswerError(f"The answer is not as expected ({_shape_problem(exc)}).")
