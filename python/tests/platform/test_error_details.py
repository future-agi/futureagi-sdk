"""What a caller can read from, and do with, an error of the platform client."""

from __future__ import annotations

import asyncio
import pickle
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest
from fi.gateway._base_client import SyncBaseClient
from fi.platform import AsyncClient, Client, NotFoundError, ResponseValidationError
from fi.platform._transport import _parse_retry_after, _retry_after_exceeds_budget
from fi.skills import StaleReleaseRevisionError
from fi.utils.errors import MissingAuthError

KEYS = {"api_key": "synthetic-key", "secret_key": "synthetic-secret", "base_url": "https://api.futureagi.test"}


def _no_route(_: httpx.Request) -> httpx.Response:
    return httpx.Response(404, html="<!doctype html><title>Not Found</title>")


def _no_skill(_: httpx.Request) -> httpx.Response:
    return httpx.Response(404, json={"message": "Skill not found."})


def _sync_error(handler) -> NotFoundError:
    client = Client(**KEYS, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(NotFoundError) as caught:
        client.skills.resolve(name="refunds")
    return caught.value


def _async_error(handler) -> NotFoundError:
    async def call() -> NotFoundError:
        client = AsyncClient(**KEYS, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        with pytest.raises(NotFoundError) as caught:
            await client.skills.resolve(name="refunds")
        return caught.value

    return asyncio.run(call())


@pytest.mark.parametrize("error_for", [_sync_error, _async_error])
def test_a_route_the_server_lacks_is_named(error_for) -> None:
    message = str(error_for(_no_route))
    assert "GET /model-hub/skills/resolve/" in message
    assert "older release" in message


@pytest.mark.parametrize("error_for", [_sync_error, _async_error])
def test_a_missing_object_keeps_the_server_message(error_for) -> None:
    assert str(error_for(_no_skill)) == "404 Skill not found."


@pytest.mark.parametrize("field", ["api_key", "secret_key"])
@pytest.mark.parametrize(
    "bad",
    ["synthetic-value\n", "synthetic-value ", " synthetic-value", "synthetic-\r\nvalue", "synthetic-välue", "synthetic-\x00value"],
)
def test_a_key_that_cannot_be_a_header_is_refused_without_quoting_it(field: str, bad: str) -> None:
    with pytest.raises(ValueError) as caught:
        Client(**{**KEYS, field: bad})
    assert field in str(caught.value)
    assert "synthetic" not in str(caught.value)


def test_api_errors_survive_pickling() -> None:
    error = pickle.loads(pickle.dumps(_sync_error(_no_skill)))
    assert (type(error), str(error), error.status_code, error.body) == (
        NotFoundError, "404 Skill not found.", 404, {"message": "Skill not found."},
    )


def test_other_sdk_errors_survive_pickling() -> None:
    invalid = pickle.loads(pickle.dumps(ResponseValidationError("skills.list", ValueError("no results"), {"a": 1})))
    assert (invalid.op_id, invalid.data) == ("skills.list", {"a": 1})
    stale = pickle.loads(pickle.dumps(StaleReleaseRevisionError(expected=1, current=4)))
    assert (stale.expected, stale.current) == (1, 4)
    assert "not the expected 1" in str(stale)
    assert pickle.loads(pickle.dumps(MissingAuthError(None, "synthetic-secret"))).missing_api_key is True


def _in(seconds: float) -> str:
    return format_datetime(datetime.now(timezone.utc) + timedelta(seconds=seconds), usegmt=True)


def _retry_after(value: str) -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": value})


def test_platform_reads_retry_after_dates() -> None:
    assert 50 <= (_parse_retry_after(_retry_after(_in(60))) or 0) <= 60
    assert _parse_retry_after(_retry_after(_in(-3600))) == 0.0
    assert _retry_after_exceeds_budget(_retry_after(_in(3600)))


@pytest.mark.parametrize("value", ["", "soon", "nan", "inf", "-1"])
def test_unreadable_retry_after_is_ignored(value: str) -> None:
    assert _parse_retry_after(_retry_after(value)) is None


def test_gateway_waits_until_a_retry_after_date() -> None:
    client = SyncBaseClient(api_key="synthetic-key")
    assert client._calculate_delay(0, {"retry-after": _in(60)}) == client._retry_config.backoff_max
