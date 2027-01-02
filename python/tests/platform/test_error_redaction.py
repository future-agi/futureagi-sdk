"""Platform APIError must not retain request credentials, request body, or redirect history."""

from __future__ import annotations

import asyncio
import gzip
import json
import pickle
import zlib
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from fi.platform._errors import (
    APIError,
    AuthenticationError,
    BadRequestError,
    error_from_response,
)
from fi.platform._transport import AsyncTransport, Config, Operation, SyncTransport

API_KEY = "synthetic-api-key-9876543210"
SECRET_KEY = "synthetic-secret-key-abcdef9999"
BEARER = "synthetic-bearer-token-zzzz"
REQUEST_SECRET_VALUE = "super-sensitive-request-payload-marker"


def _config() -> Config:
    return Config(
        base_url="https://api.example.invalid",
        api_key=API_KEY,
        secret_key=SECRET_KEY,
        timeout=10.0,
        max_retries=0,
    )


def _assert_no_request_leak(err: APIError) -> None:
    assert set(err.response.request.headers) <= {"host", "content-length"}
    assert err.response.request.content == b""
    assert err.response.history == []

    # Check repr and pickled bytes so logs and serialized errors cannot leak request data.
    serialized = repr(err).encode() + pickle.dumps(err)
    for marker in (API_KEY, SECRET_KEY, BEARER, REQUEST_SECRET_VALUE):
        assert marker.encode() not in serialized


def test_sync_transport_error_detaches_request_and_preserves_metadata() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == API_KEY
        assert request.headers["x-secret-key"] == SECRET_KEY
        return httpx.Response(
            401,
            headers={"x-request-id": "req-sync-401", "content-type": "application/json"},
            json={"status": False, "type": "auth_error", "code": "invalid_key", "message": "Invalid credentials"},
            request=request,
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    transport = SyncTransport(_config(), http_client=http)
    op = Operation("test.op", "POST", "/v1/items", unwrap="result", pagination=None)

    with pytest.raises(AuthenticationError) as caught:
        transport.request(op, body={"secret": REQUEST_SECRET_VALUE})

    err = caught.value
    assert err.status_code == 401
    assert err.code == "invalid_key"
    assert err.type == "auth_error"
    assert err.request_id == "req-sync-401"
    assert err.body["message"] == "Invalid credentials"
    assert err.response.status_code == 401
    assert err.response.headers["x-request-id"] == "req-sync-401"
    assert err.response.json()["code"] == "invalid_key"
    _assert_no_request_leak(err)
    http.close()


def test_async_transport_error_detaches_request_and_preserves_metadata() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == API_KEY
        assert request.headers["x-secret-key"] == SECRET_KEY
        return httpx.Response(
            400,
            headers={"x-request-id": "req-async-400", "content-type": "application/json"},
            json={"status": False, "code": "bad_input", "detail": "missing field"},
            request=request,
        )

    async def run() -> BadRequestError:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        transport = AsyncTransport(_config(), http_client=http)
        op = Operation("test.op", "POST", "/v1/items", unwrap="result", pagination=None)
        try:
            with pytest.raises(BadRequestError) as caught:
                await transport.request(op, body={"secret": REQUEST_SECRET_VALUE})
            return caught.value
        finally:
            await http.aclose()

    err = asyncio.run(run())
    assert err.status_code == 400
    assert err.code == "bad_input"
    assert err.detail == "missing field"
    assert err.request_id == "req-async-400"
    _assert_no_request_leak(err)


def test_non_json_2xx_api_error_detaches_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"x-request-id": "req-html-200", "content-type": "text/html"},
            content=b"<html>gateway error</html>",
            request=request,
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    transport = SyncTransport(_config(), http_client=http)
    op = Operation("test.op", "POST", "/v1/items", unwrap="result", pagination=None)

    with pytest.raises(APIError) as caught:
        transport.request(op, body={"secret": REQUEST_SECRET_VALUE})

    err = caught.value
    assert err.status_code == 200
    assert err.request_id == "req-html-200"
    assert "<html>gateway error</html>" in err.body
    assert err.response.text == "<html>gateway error</html>"
    _assert_no_request_leak(err)
    http.close()


def test_error_from_response_detaches_authorization_and_redirect_history() -> None:
    prior_request = httpx.Request(
        "POST",
        "https://api.example.invalid/v1/old",
        headers={"Authorization": f"Bearer {BEARER}"},
        json={"secret": REQUEST_SECRET_VALUE},
    )
    prior_response = httpx.Response(307, headers={"location": "/v1/new"}, request=prior_request)
    final_request = httpx.Request(
        "POST",
        "https://api.example.invalid/v1/new",
        headers={"X-Api-Key": API_KEY, "X-Secret-Key": SECRET_KEY},
        json={"secret": REQUEST_SECRET_VALUE},
    )
    final_response = httpx.Response(
        500,
        headers={"x-request-id": "req-500"},
        json={"message": "server failure"},
        request=final_request,
        history=[prior_response],
    )

    err = error_from_response(final_response)
    assert err.status_code == 500
    assert err.request_id == "req-500"
    assert err.body == {"message": "server failure"}
    _assert_no_request_leak(err)


def test_an_error_tells_the_address_the_method_and_the_time() -> None:
    query = {"search": REQUEST_SECRET_VALUE}
    # A stream, as from a network: httpx measures the time until it is read.
    transport = httpx.MockTransport(lambda request: httpx.Response(404, stream=httpx.ByteStream(b'{"message": "gone"}')))
    config = replace(_config(), base_url=f"https://user:{REQUEST_SECRET_VALUE}@api.example.invalid")
    op = Operation("test.op", "PATCH", "/v1/items/7", unwrap="result", pagination=None)

    async def async_error() -> APIError:
        async with httpx.AsyncClient(transport=transport) as http:
            with pytest.raises(APIError) as caught:
                await AsyncTransport(config, http_client=http).request(op, query=query, body={"secret": REQUEST_SECRET_VALUE})
            return caught.value

    with httpx.Client(transport=transport) as http, pytest.raises(APIError) as caught:
        SyncTransport(config, http_client=http).request(op, query=query, body={"secret": REQUEST_SECRET_VALUE})

    for err in (caught.value, asyncio.run(async_error())):
        for response in (err.response, pickle.loads(pickle.dumps(err)).response):
            assert str(response.request.url) == str(response.url) == "https://api.example.invalid/v1/items/7"
            assert response.request.method == "PATCH"
            assert response.elapsed >= timedelta(0)
        _assert_no_request_leak(err)


def test_an_error_from_a_response_without_a_request_has_no_address() -> None:
    err = error_from_response(httpx.Response(404, json={"message": "gone"}))
    with pytest.raises(RuntimeError):
        _ = err.response.request
    assert err.response.json() == {"message": "gone"}


@pytest.mark.parametrize("encoding, compress", [("gzip", gzip.compress), ("deflate", zlib.compress)])
def test_compressed_error_answers_give_the_typed_error(encoding, compress) -> None:
    payload = json.dumps({"message": "name is too long " + "x" * 300}).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            headers={"content-type": "application/json", "content-encoding": encoding, "x-request-id": "req-400"},
            content=compress(payload),
        )

    op = Operation("test.op", "GET", "/v1/items", unwrap="result", pagination=None)

    async def async_error() -> APIError:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            with pytest.raises(BadRequestError) as caught:
                await AsyncTransport(_config(), http_client=http).request(op)
            return caught.value

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(BadRequestError) as caught:
            SyncTransport(_config(), http_client=http).request(op)

    for err in (caught.value, asyncio.run(async_error())):
        assert str(err).startswith("400 name is too long")
        assert err.request_id == "req-400"
        assert err.response.content == payload
        _assert_no_request_leak(err)
