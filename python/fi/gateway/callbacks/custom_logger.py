"""Custom logger base class bridging event callbacks and a log-oriented interface."""

from __future__ import annotations

import time
from typing import Any

from fi.gateway.callbacks.base import CallbackHandler, CallbackRequest, CallbackResponse, StreamInfo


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
        return body.get("model") or "", body.get("messages") or []

    def on_request_start(self, request: CallbackRequest) -> None:
        if len(self._open_requests) >= 10_000:  # calls that were cancelled stay open: forget the oldest
            self._open_requests.pop(next(iter(self._open_requests)), None)
        self._open_requests[id(request)] = {"start": time.time()}
        self.log_pre_call(*self._model_and_messages(request), dict(request.body or {}))

    def on_stream_end(self, request: CallbackRequest, stream: StreamInfo, completion: Any) -> None:
        if id(request) in self._open_requests and hasattr(completion, "model_dump"):
            self._open_requests[id(request)]["response"] = completion.model_dump()

    def on_request_end(self, request: CallbackRequest, response: CallbackResponse) -> None:
        end = time.time()
        state = self._open_requests.pop(id(request), {})
        self.log_success(*self._model_and_messages(request), state.get("response", response.body), state.get("start", end), end)

    def on_error(self, request: CallbackRequest, error: Exception) -> None:
        end = time.time()
        state = self._open_requests.pop(id(request), {})
        self.log_failure(*self._model_and_messages(request), error, state.get("start", end), end)
