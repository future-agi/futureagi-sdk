"""Custom logger base class bridging event callbacks and a log-oriented interface."""

from __future__ import annotations

import copy
import time
from typing import Any

from fi.gateway.callbacks.base import CallbackHandler, CallbackRequest, CallbackResponse, StreamInfo


def _copied(value: Any) -> Any:
    """A copy of ``value`` down to its innermost lists and dicts. An object that cannot be copied stays as it is."""
    if isinstance(value, (str, int, float, type(None))):
        return value
    if type(value) not in (dict, list, tuple):
        try:
            return copy.deepcopy(value)
        except Exception:  # noqa: BLE001 - an object may raise anything here, and the log call still has to be made
            pass
    if isinstance(value, dict):
        return {key: _copied(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        items = [_copied(item) for item in value]
        return tuple(items) if isinstance(value, tuple) else items
    return value


class AgentCCLogger(CallbackHandler):
    """Abstract base for custom loggers with pre/post hooks.

    This bridges the gap between the event-based :class:`CallbackHandler` and a
    simpler log-oriented interface.  Subclass this and override the ``log_*``
    methods to plug in custom logging backends.

    The sync and async clients both call ``log_pre_call`` once per request and then
    ``log_success`` or ``log_failure``; a call that is cancelled gets neither. ``response`` is
    the parsed answer as a dict (for a chat stream, the completion its chunks add up to; for
    another stream, ``None``), and the times are ``time.time()``. No client calls the ``async_``
    methods.

    The messages, ``kwargs`` and the answer are copies, so a logger may change them, for example
    to mask text, without changing the request, the caller's messages or the answer.
    """

    def log_pre_call(self, model: str, messages: list, kwargs: dict) -> None:
        """Override: called before API request."""

    def log_success(self, model: str, messages: list, response: Any, start_time: float, end_time: float) -> None:
        """Override: called on successful response."""

    def log_failure(self, model: str, messages: list, error: Exception, start_time: float, end_time: float) -> None:
        """Override: called on failed response."""

    async def async_log_success(self, model: str, messages: list, response: Any, start_time: float, end_time: float) -> None:
        """``log_success`` for code that awaits its logger; the clients call ``log_success``."""
        self.log_success(model, messages, response, start_time, end_time)

    async def async_log_failure(self, model: str, messages: list, error: Exception, start_time: float, end_time: float) -> None:
        """``log_failure`` for code that awaits its logger; the clients call ``log_failure``."""
        self.log_failure(model, messages, error, start_time, end_time)

    # A subclass may not call ``super().__init__()``, so the open requests are created on first use.
    # Every event of a request gets the same ``CallbackRequest`` object, which identifies it.
    @property
    def _open_requests(self) -> dict[int, dict[str, Any]]:
        return self.__dict__.setdefault("_agentcc_open_requests", {})

    @staticmethod
    def _model_and_messages(request: CallbackRequest) -> tuple[str, list]:
        body = request.body or {}
        return body.get("model") or "", _copied(body.get("messages") or [])

    def on_request_start(self, request: CallbackRequest) -> None:
        if len(self._open_requests) >= 10_000:  # calls that were cancelled stay open: forget the oldest
            self._open_requests.pop(next(iter(self._open_requests)), None)
        self._open_requests[id(request)] = {"start": time.time()}
        kwargs = _copied(request.body or {})
        self.log_pre_call(kwargs.get("model") or "", kwargs.get("messages") or [], kwargs)

    def on_stream_end(self, request: CallbackRequest, stream: StreamInfo, completion: Any) -> None:
        if id(request) in self._open_requests and hasattr(completion, "model_dump"):
            self._open_requests[id(request)]["response"] = completion.model_dump()

    def on_request_end(self, request: CallbackRequest, response: CallbackResponse) -> None:
        end = time.time()
        state = self._open_requests.pop(id(request), {})
        answer = _copied(state.get("response", response.body))
        self.log_success(*self._model_and_messages(request), answer, state.get("start", end), end)

    def on_error(self, request: CallbackRequest, error: Exception) -> None:
        end = time.time()
        state = self._open_requests.pop(id(request), {})
        self.log_failure(*self._model_and_messages(request), error, state.get("start", end), end)
