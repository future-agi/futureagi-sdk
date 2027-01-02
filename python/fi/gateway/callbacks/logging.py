"""Built-in callback implementations."""

from __future__ import annotations

import logging
import re
import statistics
import threading
from typing import Any

from fi.gateway.callbacks.base import CallbackHandler, CallbackRequest, CallbackResponse, StreamInfo

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_CONTROL_ESCAPES = {"\r": "\\r", "\n": "\\n", "\t": "\\t"}


def _escape_control_char(match: re.Match[str]) -> str:
    ch = match.group(0)
    escaped = _CONTROL_ESCAPES.get(ch)
    if escaped is not None:
        return escaped
    code = ord(ch)
    if code <= 0xFF:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}"


def _sanitize_log_value(value: Any) -> str:
    """Escape line breaks and control characters so untrusted values stay on one line."""
    text = str(value)
    return _CONTROL_CHAR_RE.sub(_escape_control_char, text)


class LoggingCallback(CallbackHandler):
    """Logs request lifecycle events using Python's logging module."""

    def __init__(self, level: str = "INFO", logger_name: str = "agentcc") -> None:
        self._level = getattr(logging, level.upper(), logging.INFO)
        self._logger = logging.getLogger(logger_name)

    def on_request_start(self, request: CallbackRequest) -> None:
        self._logger.log(
            self._level,
            "Request: %s %s",
            _sanitize_log_value(request.method),
            _sanitize_log_value(request.url),
        )

    def on_request_end(self, request: CallbackRequest, response: CallbackResponse) -> None:
        meta = response.agentcc
        if meta:
            self._logger.log(
                self._level,
                "Response: status=%d provider=%s latency=%dms cost=%s",
                response.status_code,
                _sanitize_log_value(getattr(meta, "provider", "unknown")),
                getattr(meta, "latency_ms", 0),
                _sanitize_log_value(getattr(meta, "cost", None)),
            )
        else:
            self._logger.log(self._level, "Response: status=%d", response.status_code)

    def on_error(self, request: CallbackRequest, error: Exception) -> None:
        self._logger.log(
            logging.ERROR,
            "Error: %s %s - %s",
            _sanitize_log_value(request.method),
            _sanitize_log_value(request.url),
            _sanitize_log_value(error),
        )

    def on_retry(self, request: CallbackRequest, error: Exception, attempt: int, delay: float) -> None:
        self._logger.log(
            logging.WARNING,
            "Retry %d after %.2fs: %s %s - %s",
            attempt,
            delay,
            _sanitize_log_value(request.method),
            _sanitize_log_value(request.url),
            _sanitize_log_value(error),
        )

    def on_cache_hit(self, request: CallbackRequest, response: CallbackResponse, cache_type: str) -> None:
        self._logger.log(
            self._level,
            "Cache hit (%s): %s %s",
            _sanitize_log_value(cache_type),
            _sanitize_log_value(request.method),
            _sanitize_log_value(request.url),
        )


class MetricsCallback(CallbackHandler):
    """Collects in-memory request metrics.

    Thread-safe. Access aggregate stats via properties like
    ``avg_latency``, ``p95_latency``, ``error_rate``, etc.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._total_requests: int = 0
        self._total_errors: int = 0
        self._total_tokens: int = 0
        self._total_cost: float = 0.0
        self._latencies: list[float] = []

    def on_request_end(self, request: CallbackRequest, response: CallbackResponse) -> None:
        meta = response.agentcc
        with self._lock:
            self._total_requests += 1
            if meta:
                latency = getattr(meta, "latency_ms", 0)
                if latency:
                    self._latencies.append(float(latency))
                cost = getattr(meta, "cost", None)
                if cost is not None:
                    self._total_cost += float(cost)
            usage = response.body.get("usage") if isinstance(response.body, dict) else None
            # A GET reads a stored answer, whose tokens were counted when it was made.
            if isinstance(usage, dict) and request.method != "GET":
                self._total_tokens += usage.get("total_tokens") or 0

    def on_stream_end(self, request: CallbackRequest, stream: StreamInfo, completion: Any) -> None:
        # The on_request_end that follows a stream has no body.
        with self._lock:
            self._total_tokens += getattr(getattr(stream, "usage", None), "total_tokens", None) or 0

    def on_error(self, request: CallbackRequest, error: Exception) -> None:
        with self._lock:
            self._total_errors += 1

    @property
    def total_requests(self) -> int:
        return self._total_requests

    @property
    def total_errors(self) -> int:
        return self._total_errors

    @property
    def total_tokens(self) -> int:
        return self._total_tokens

    @property
    def total_cost(self) -> float:
        return self._total_cost

    @property
    def avg_latency(self) -> float:
        with self._lock:
            return statistics.mean(self._latencies) if self._latencies else 0.0

    @property
    def p50_latency(self) -> float:
        with self._lock:
            return statistics.median(self._latencies) if self._latencies else 0.0

    @property
    def p95_latency(self) -> float:
        with self._lock:
            if not self._latencies:
                return 0.0
            sorted_l = sorted(self._latencies)
            idx = int(len(sorted_l) * 0.95)
            return sorted_l[min(idx, len(sorted_l) - 1)]

    @property
    def p99_latency(self) -> float:
        with self._lock:
            if not self._latencies:
                return 0.0
            sorted_l = sorted(self._latencies)
            idx = int(len(sorted_l) * 0.99)
            return sorted_l[min(idx, len(sorted_l) - 1)]

    @property
    def error_rate(self) -> float:
        total = self._total_requests + self._total_errors
        return self._total_errors / total if total > 0 else 0.0

    def reset(self) -> None:
        """Clear all counters."""
        with self._lock:
            self._total_requests = 0
            self._total_errors = 0
            self._total_tokens = 0
            self._total_cost = 0.0
            self._latencies = []
