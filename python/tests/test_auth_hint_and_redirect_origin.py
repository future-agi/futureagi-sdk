"""A 401/403 answer to a keyed call names the settings to check; a refused redirect names its target origin."""

from __future__ import annotations

import secrets

import httpx
import pytest
from requests import Response

from fi._core.errors import api_error
from fi._keyed_errors import KeyedRedirectRefusedError, redirect_origin
from fi.api.auth import refuse_redirect
from fi.datasets.dataset import DatasetResponseHandler
from fi.gateway._redirect_error import GatewayRedirectRefusedError
from fi.gateway._transport._response import redirect_refusal
from fi.platform import Client
from fi.platform import _transport
from fi.utils.errors import InvalidAuthError

API_KEY = "marker-api-" + secrets.token_hex(12)
SECRET_KEY = "marker-secret-" + secrets.token_hex(12)
SDK_HINT = ("FI_API_KEY", "FI_SECRET_KEY", "fi_api_key", "fi_secret_key")


def _no_key_material(text: str) -> None:
    for key in (API_KEY, SECRET_KEY):
        assert key not in text
        random_part = key.rsplit("-", 1)[1]
        assert not any(random_part[i : i + 6] in text for i in range(len(random_part) - 5))


def _requests_response(status: int, body: bytes = b'{"message": "bad credentials"}') -> Response:
    response = Response()
    response.status_code = status
    response._content = body
    response.url = "https://api.futureagi.com/model-hub/develops/"
    return response


@pytest.mark.parametrize("status", [401, 403])
def test_core_error_adds_the_settings_hint(status):
    text = str(api_error(status, {"message": "bad credentials"}))
    assert text.startswith("Future AGI API request failed")
    assert all(name in text for name in SDK_HINT)
    _no_key_material(text)


def test_wrong_region_answer_has_no_key_hint():
    text = str(api_error(403, {"error": "wrong_region"}))
    assert "FI_API_KEY" not in text


@pytest.mark.parametrize("status", [401, 403])
def test_dataset_error_adds_the_settings_hint(status):
    with pytest.raises(Exception) as caught:
        DatasetResponseHandler._handle_error(_requests_response(status))
    text = str(caught.value)
    assert all(name in text for name in SDK_HINT)
    _no_key_material(text)


@pytest.mark.parametrize("status", [401, 403])
def test_dataset_error_with_a_non_text_detail_adds_the_settings_hint(status):
    with pytest.raises(Exception) as caught:
        DatasetResponseHandler._handle_error(_requests_response(status, b'{"detail": 7}'))
    assert not isinstance(caught.value, TypeError)
    text = str(caught.value)
    assert text.startswith("7 ") and all(name in text for name in SDK_HINT)


def test_invalid_auth_error_names_the_settings():
    text = str(InvalidAuthError())
    assert all(name in text for name in SDK_HINT)
    assert text.count("FI_API_KEY") == 1


@pytest.mark.parametrize("status", [401, 403])
def test_platform_client_names_its_settings(status):
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json={"detail": "bad credentials"}))
    client = Client(api_key=API_KEY, secret_key=SECRET_KEY, base_url="https://api.futureagi.com",
                    http_client=httpx.Client(transport=transport))
    with pytest.raises(Exception) as caught:
        client.request("GET", "/model-hub/develops/")
    text = str(caught.value)
    assert all(name in text for name in ("FI_API_KEY", "FI_SECRET_KEY", "api_key", "secret_key", "fi.platform.Client"))
    _no_key_material(text)


TARGET = "https://User:pw@Other.Example:8443/secret/path?token=abc#frag"


def _assert_origin_only(error: KeyedRedirectRefusedError) -> None:
    text = str(error)
    assert "https://other.example:8443" in text
    assert "Call the final URL directly." in text and "not followed" in text
    for part in ("/secret/path", "token=abc", "frag", "User", "pw@"):
        assert part not in text


def test_platform_redirect_refusal_names_the_origin():
    response = httpx.Response(302, headers={"location": TARGET}, request=httpx.Request("GET", "https://api.futureagi.com/x"))
    with pytest.raises(KeyedRedirectRefusedError) as caught:
        _transport._refuse_redirect(response)
    assert caught.value.target_origin == "https://other.example:8443"
    _assert_origin_only(caught.value)


def test_api_redirect_refusal_names_the_origin():
    response = _requests_response(302, b"")
    response.headers["Location"] = TARGET
    with pytest.raises(KeyedRedirectRefusedError) as caught:
        refuse_redirect(response)
    _assert_origin_only(caught.value)


def test_relative_and_unreadable_locations():
    assert redirect_origin("/next?q=1", "http://127.0.0.1:8000/a") == "http://127.0.0.1:8000"
    assert redirect_origin("https://[::1]/x") == "https://[::1]:443"
    assert redirect_origin("") is None and redirect_origin("ftp://files.example/x") is None
    response = httpx.Response(302, request=httpx.Request("GET", "https://api.futureagi.com/x"))
    with pytest.raises(KeyedRedirectRefusedError) as caught:
        _transport._refuse_redirect(response)
    assert caught.value.target_origin is None
    assert "Location is missing or cannot be read" in str(caught.value)
    assert "Call the final URL directly." in str(KeyedRedirectRefusedError())


def test_gateway_redirect_refusal_names_the_origin():
    request = httpx.Request("POST", "https://gateway.example/v1/chat/completions")
    error = redirect_refusal(httpx.Response(307, headers={"location": TARGET}, request=request))
    assert isinstance(error, GatewayRedirectRefusedError) and isinstance(error, KeyedRedirectRefusedError)
    assert error.target_origin == "https://other.example:8443"
    _assert_origin_only(error)


def test_gateway_redirect_refusal_without_a_readable_location():
    error = redirect_refusal(httpx.Response(302, request=httpx.Request("GET", "https://gateway.example/v1/models")))
    assert isinstance(error, KeyedRedirectRefusedError)
    assert error.target_origin is None
    assert "Call the final URL directly" in str(error) and "not followed" in str(error)
    assert redirect_refusal(httpx.Response(200, request=httpx.Request("GET", "https://gateway.example/v1/models"))) is None
