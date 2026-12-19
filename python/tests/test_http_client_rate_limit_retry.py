"""Tests for HttpClient 429 Retry-After and exponential backoff retry handling."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch

from fi.api.auth import HttpClient
from fi.api.types import HttpMethod, RequestConfig
from requests import Response


def _make_response(status: int, headers: dict | None = None) -> Response:
    resp = Response()
    resp.status_code = status
    if headers:
        resp.headers.update(headers)
    resp._content = b'{"ok": true}'
    return resp


def test_http_client_honors_numeric_retry_after_on_429_and_retries_post():
    client = HttpClient(base_url="https://api.example.com")
    responses = [
        _make_response(429, {"Retry-After": "2"}),
        _make_response(200),
    ]
    sleeps: list[float] = []

    with (
        patch.object(client, "_send", side_effect=responses) as send_mock,
        patch("fi.api.auth.time.sleep", side_effect=sleeps.append),
    ):
        resp = client.request(
            RequestConfig(
                method=HttpMethod.POST,
                url="https://api.example.com/sdk/api/v1/new-eval/",
                json={"eval": "test"},
                retry_attempts=3,
                retry_delay=0.5,
            )
        )

    assert resp.status_code == 200
    assert send_mock.call_count == 2
    assert sleeps == [2.0]


def test_http_client_honors_http_date_retry_after_and_caps_at_max():
    client = HttpClient(base_url="https://api.example.com")
    future_dt = datetime.now(timezone.utc) + timedelta(seconds=300)
    responses = [
        _make_response(429, {"Retry-After": format_datetime(future_dt, usegmt=True)}),
        _make_response(200),
    ]
    sleeps: list[float] = []

    with (
        patch.object(client, "_send", side_effect=responses),
        patch("fi.api.auth.time.sleep", side_effect=sleeps.append),
    ):
        resp = client.request(
            RequestConfig(
                method=HttpMethod.GET,
                url="https://api.example.com/sdk/api/v1/eval/",
                retry_attempts=2,
            )
        )

    assert resp.status_code == 200
    assert len(sleeps) == 1
    assert sleeps[0] == 60.0


def test_http_client_uses_exponential_backoff_without_retry_after_and_stops_at_cap():
    client = HttpClient(base_url="https://api.example.com")
    responses = [_make_response(429) for _ in range(3)]
    sleeps: list[float] = []

    with (
        patch.object(client, "_send", side_effect=responses) as send_mock,
        patch("fi.api.auth.time.sleep", side_effect=sleeps.append),
        patch("fi.api.auth.random.uniform", return_value=0.05),
    ):
        resp = client.request(
            RequestConfig(
                method=HttpMethod.POST,
                url="https://api.example.com/sdk/api/v1/new-eval/",
                retry_attempts=3,
                retry_delay=1.0,
            )
        )

    assert resp.status_code == 429
    assert send_mock.call_count == 3
    assert sleeps == [1.05, 2.05]


def test_http_client_does_not_retry_non_429_http_errors():
    client = HttpClient(base_url="https://api.example.com")
    sleeps: list[float] = []

    with (
        patch.object(client, "_send", return_value=_make_response(400)) as send_mock,
        patch("fi.api.auth.time.sleep", side_effect=sleeps.append),
    ):
        resp = client.request(
            RequestConfig(
                method=HttpMethod.POST,
                url="https://api.example.com/sdk/api/v1/new-eval/",
                retry_attempts=3,
            )
        )

    assert resp.status_code == 400
    assert send_mock.call_count == 1
    assert sleeps == []


def test_retry_after_ignores_nan_and_inf():
    from fi.api.auth import _parse_retry_after_seconds

    assert _parse_retry_after_seconds("nan") is None
    assert _parse_retry_after_seconds("NaN") is None
    assert _parse_retry_after_seconds("inf") is None
    assert _parse_retry_after_seconds("-inf") is None
