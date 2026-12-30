"""What a caller can read from, and do with, an error of the platform client."""

from __future__ import annotations

import asyncio
import pickle
import socket
import traceback
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest
from fi.api.auth import APIKeyAuth, _parse_retry_after_seconds
from fi.api.types import HttpMethod, RequestConfig
from fi.gateway._base_client import SyncBaseClient
from fi.kb import KnowledgeBase
from fi.platform import APIConnectionError, AsyncClient, Client, NotFoundError, ResponseValidationError
from fi.platform._transport import _parse_retry_after, _retry_after_exceeds_budget
from fi.skills import StaleReleaseRevisionError
from fi.utils.errors import MissingAuthError, SDKException
from requests.exceptions import InvalidHeader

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


@pytest.fixture
def listening_url():
    """A server that accepts connections: a header value is refused only when it is about to be sent."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"


def _text_of(error: BaseException) -> str:
    return "".join(traceback.format_exception(type(error), error, None))


@pytest.mark.parametrize("field, header", [("api_key", "x-api-key"), ("secret_key", "x-secret-key")])
@pytest.mark.parametrize("bad", ["synthetic-value\n", "synthetic-value ", " synthetic-value", "synthetic-\r\nvalue", "synthetic-\x00value"])
def test_a_key_that_cannot_be_a_header_is_not_in_the_error(listening_url, field: str, header: str, bad: str) -> None:
    keys = {**KEYS, field: bad, "base_url": listening_url}
    client, async_client = Client(**keys), AsyncClient(**keys)  # creating one goes on working
    for call in (lambda: client.request("GET", "/x/"), lambda: asyncio.run(async_client.request("GET", "/x/"))):
        with pytest.raises(APIConnectionError, match=header) as caught:
            call()
        assert "synthetic" not in _text_of(caught.value)


def test_a_key_may_be_bytes() -> None:
    keys = {**KEYS, "api_key": b"synthetic-key"}
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["x-api-key"])
        return httpx.Response(200, json={})

    Client(**keys, http_client=httpx.Client(transport=httpx.MockTransport(handler))).request("GET", "/x/")
    assert seen == ["synthetic-key"]


@pytest.mark.parametrize("position, header", [(0, "X-Api-Key"), (1, "X-Secret-Key")])
@pytest.mark.parametrize("bad", ["synthetic-value\n", " synthetic-value", "synthetic-\r\nvalue"])
def test_a_key_that_requests_refuses_is_not_in_the_error(listening_url, position: int, header: str, bad: str, tmp_path) -> None:
    keys = ["synthetic-key", "synthetic-secret"]
    keys[position] = bad
    client = APIKeyAuth(*keys, listening_url)
    with pytest.raises(InvalidHeader, match=header) as caught:
        client.request(RequestConfig(method=HttpMethod.GET, url=f"{listening_url}/x/", retry_attempts=1))
    assert "synthetic" not in _text_of(caught.value)

    path = tmp_path / "a.txt"
    path.write_text("text")
    with pytest.raises(SDKException) as caught:
        KnowledgeBase(fi_api_key=keys[0], fi_secret_key=keys[1], fi_base_url=listening_url).create_kb("KB", [str(path)])
    assert header in _text_of(caught.value)
    assert "synthetic" not in _text_of(caught.value)


def test_other_header_errors_of_requests_are_unchanged(listening_url) -> None:
    client = APIKeyAuth("synthetic-key", "synthetic-secret", listening_url)
    config = RequestConfig(method=HttpMethod.GET, url=f"{listening_url}/x/", headers={"X\nY": "1"}, retry_attempts=1)
    with pytest.raises(InvalidHeader, match="header name"):
        client.request(config)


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
    assert _retry_after_exceeds_budget(_retry_after(_in(3600)))


def test_a_retry_after_date_in_the_past_leaves_the_normal_backoff() -> None:
    assert _parse_retry_after(_retry_after(_in(-3600))) is None
    client = SyncBaseClient(api_key="synthetic-key")
    assert client._calculate_delay(0, {"retry-after": _in(-3600)}) > 0
    assert _parse_retry_after_seconds(_in(-3600)) == 0.0  # the older clients go on sending at once


@pytest.mark.parametrize("value", ["", "soon", "nan", "inf", "-1"])
def test_unreadable_retry_after_is_ignored(value: str) -> None:
    assert _parse_retry_after(_retry_after(value)) is None


def test_gateway_waits_until_a_retry_after_date() -> None:
    client = SyncBaseClient(api_key="synthetic-key")
    assert client._calculate_delay(0, {"retry-after": _in(60)}) == client._retry_config.backoff_max
