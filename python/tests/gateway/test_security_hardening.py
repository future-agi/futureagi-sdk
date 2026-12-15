"""Security hardening tests for gateway repr redaction, log sanitization, and Retry-After bounds."""

from __future__ import annotations

import logging
import math
from types import SimpleNamespace

import pytest

from fi.gateway._base_client import BaseClient, RetryConfig
from fi.gateway._client import AgentCC, AsyncAgentCC
from fi.gateway.callbacks.base import CallbackRequest, CallbackResponse
from fi.gateway.callbacks.logging import LoggingCallback


class _DummyBaseClient(BaseClient):
    def __init__(self, retry_config: RetryConfig) -> None:
        self._retry_config = retry_config


def test_agentcc_and_async_agentcc_repr_never_leak_api_key_substrings() -> None:
    secret = "sk-agentcc-prefix1234567890-suffix9876"
    sync_client = AgentCC(api_key=secret, base_url="http://localhost:8080")
    async_client = AsyncAgentCC(api_key=secret, base_url="http://localhost:8080")

    sync_repr = repr(sync_client)
    async_repr = repr(async_client)

    assert sync_repr == "AgentCC(base_url='http://localhost:8080', api_key='***')"
    assert async_repr == "AsyncAgentCC(base_url='http://localhost:8080', api_key='***')"
    for snippet in ("sk-agentcc", "prefix1234", "suffix9876", "9876"):
        assert snippet not in sync_repr
        assert snippet not in async_repr


def test_logging_callback_escapes_control_chars_to_prevent_log_injection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    callback = LoggingCallback(level="INFO", logger_name="agentcc.test.sanitization")
    req = CallbackRequest(
        method="POST\r\nFAKE",
        url="https://gateway.example.invalid/v1\nINFO injected\x00tail",
        headers={},
        body=None,
    )
    resp = CallbackResponse(
        status_code=200,
        headers={},
        agentcc=SimpleNamespace(provider="openai\r\nforged", latency_ms=12, cost="0.01\nforged"),
    )
    err = RuntimeError("upstream failed\r\nERROR forged log entry\x1b[31m")

    with caplog.at_level(logging.INFO, logger="agentcc.test.sanitization"):
        callback.on_request_start(req)
        callback.on_request_end(req, resp)
        callback.on_error(req, err)
        callback.on_retry(req, err, attempt=1, delay=0.5)
        callback.on_cache_hit(req, resp, cache_type="exact\nforged")

    assert len(caplog.records) == 5
    for record in caplog.records:
        msg = record.getMessage()
        assert "\n" not in msg
        assert "\r" not in msg
        assert "\x00" not in msg
        assert "\x1b" not in msg
    assert "\\r\\n" in caplog.records[2].getMessage()
    assert "\\x1b" in caplog.records[2].getMessage()


@pytest.mark.parametrize("header_value", ["-5", "-0.001", "nan", "inf", "-inf", "not-a-number"])
def test_gateway_retry_after_rejects_negative_and_non_finite_values(header_value: str) -> None:
    client = _DummyBaseClient(RetryConfig(backoff_factor=0.5, backoff_max=8.0, backoff_jitter=0.0))
    delay = client._calculate_delay(attempt=0, response_headers={"Retry-After": header_value})
    assert math.isfinite(delay)
    assert delay >= 0.0
    assert delay <= 8.0
