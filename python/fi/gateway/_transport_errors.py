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


class _UnicodeEncodeError(UnicodeEncodeError):
    """``UnicodeEncodeError``, made from a text alone."""

    def __init__(self, message: str) -> None:
        UnicodeEncodeError.__init__(self, "ascii", "", 0, 1, "ordinal not in range(128)")
        self.args = (message,)


class NotASCIIError(AgentCCError, _UnicodeEncodeError):
    """A header with a character that is not ASCII. ``object`` is not the header, which can be a key: every character
    up to the place ``end`` is a ``?``."""

    def __reduce__(self) -> Any:
        make, args, state = super().__reduce__()
        return make, args, {**state, **{name: getattr(self, name) for name in ("encoding", "object", "start", "end", "reason")}}


def not_ascii_error(problem: str, position: int) -> NotASCIIError:
    """``position`` counts from 1."""
    error = NotASCIIError(f"{problem}: character {position} is a character that is not ASCII.")
    error.object, error.start, error.end = "?" * position, position - 1, position
    return error


class NoAttemptError(AgentCCError, RuntimeError):
    pass


def no_attempt_error(retries: int, retry_policy: Any) -> NoAttemptError:
    """For a request that was not sent because its number of retries is below 0."""
    name = "max_retries" if retry_policy is None else "The highest number of retries in retry_policy"
    return NoAttemptError(f"{name} must be 0 or more, got {retries}")


_LOST = "Connection lost"
_TIMEOUT = "Request timed out"
_NOT_SENT = "Connection error"
# For each error httpx itself raises: the class to raise and the start of its text.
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
        if type(exc) not in _RAISED_AS:
            raise  # a class of the caller's own transport, which the caller handles by that class
        raised, text = _RAISED_AS[type(exc)]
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


class _UnicodeDecodeError(UnicodeDecodeError):
    """``UnicodeDecodeError``, made from a text alone."""

    def __init__(self, message: str) -> None:
        UnicodeDecodeError.__init__(self, "utf-8", b"", 0, 1, message)
        self.args = (message,)


class AnswerNotTextError(APIStatusError, _UnicodeDecodeError):
    """The body is not JSON and not UTF-8 either."""

    def __reduce__(self) -> Any:
        make, args, state = super().__reduce__()
        return make, args, {**state, **{name: getattr(self, name) for name in _DETAILS[UnicodeDecodeError]}}


# What the errors of ``response.json()`` hold besides their text.
_DETAILS = {
    json.JSONDecodeError: ("msg", "doc", "pos", "lineno", "colno"),
    UnicodeDecodeError: ("encoding", "object", "start", "end", "reason"),
}


def not_json_error(
    response: httpx.Response, content: bytes | None = None, cause: ValueError | None = None
) -> AnswerNotJSONError | AnswerNotTextError:
    """A success status whose body did not come from the gateway, such as a proxy's sign-in page. ``content`` is the
    body when it was read as a stream, ``cause`` the error of ``response.json()``."""
    content_type = response.headers.get("content-type", "no content type")
    error = (AnswerNotTextError if isinstance(cause, UnicodeDecodeError) else AnswerNotJSONError)(
        f"The answer is not JSON ({content_type}). Check that base_url is the address of the gateway.",
        status_code=response.status_code,
        response=response if content is None else response_for_error(response, content),
        request_id=response.headers.get("x-agentcc-request-id"),
    )
    for name in _DETAILS.get(type(cause), ()):  # type: ignore[call-overload]
        setattr(error, name, getattr(cause, name))
    return error


class StreamNotJSONError(StreamError, _JSONDecodeError):
    pass


class StreamNotTextError(StreamError, _UnicodeDecodeError):
    """The answer is not JSON and not UTF-8 either."""

    def __reduce__(self) -> Any:
        make, args, state = super().__reduce__()
        return make, args, {**state, **{name: getattr(self, name) for name in _DETAILS[UnicodeDecodeError]}}


class EmptyStreamError(StreamError, IndexError):
    pass


def stream_not_json_error(cause: ValueError) -> StreamNotJSONError | StreamNotTextError:
    """For a stream request that was answered with JSON, as from the gateway's cache, that cannot be read. ``cause`` is
    the error of ``json.loads``."""
    make = StreamNotTextError if isinstance(cause, UnicodeDecodeError) else StreamNotJSONError
    error = make(f"The answer is not valid JSON: {cause}")
    for name in _DETAILS.get(type(cause), ()):  # type: ignore[call-overload]
        setattr(error, name, getattr(cause, name))
    return error
