"""Unit tests for sdkgen.local_api_key personal-key fallback on HTTP 410 (OME-1245)."""

from __future__ import annotations

import httpx
import pytest

from sdkgen.local_api_key import signup_keys


def _make_transport(keys_status: int, keys_body: dict) -> tuple[httpx.MockTransport, list[tuple[str, str]]]:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append((request.method, path))
        if request.method == "POST" and path == "/accounts/signup/":
            return httpx.Response(201, json={"status": "ok"})
        if request.method == "POST" and path == "/accounts/token/":
            return httpx.Response(200, json={"access": "tok-test-access"})
        if request.method == "GET" and path == "/accounts/user-info/":
            return httpx.Response(
                200,
                json={
                    "organization": {"id": "org-123"},
                    "default_workspace_id": "ws-456",
                },
            )
        if request.method == "GET" and path == "/accounts/keys/":
            return httpx.Response(keys_status, json=keys_body)
        if request.method == "POST" and path == "/accounts/key/generate_secret_key/":
            assert request.headers["X-Organization-Id"] == "org-123"
            assert request.headers["X-Workspace-Id"] == "ws-456"
            assert request.headers["Authorization"] == "Bearer tok-test-access"
            return httpx.Response(
                200,
                json={
                    "result": {
                        "api_key": "fi_user_key_placeholder",
                        "secret_key": "fi_user_sec_placeholder",
                    }
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    return httpx.MockTransport(handler), calls


def test_signup_keys_falls_back_to_personal_key_on_410_org_keys_retired() -> None:
    transport, calls = _make_transport(410, {"error": "org_keys_retired"})
    with httpx.Client(base_url="https://api.example.test", transport=transport) as http:
        result = signup_keys(http, "ci")

    assert ("GET", "/accounts/keys/") in calls
    assert ("POST", "/accounts/key/generate_secret_key/") in calls
    assert result["api_key"] == "fi_user_key_placeholder"
    assert result["secret_key"] == "fi_user_sec_placeholder"
    assert result["masked_api_key"] == "fi_use…"
    assert result["email"].startswith("sdk-e2e-ci-")
    assert result["email"].endswith("@futureagi.com")
    assert result["workspace_id"] == "ws-456"


def test_signup_keys_uses_org_keys_when_200() -> None:
    transport, calls = _make_transport(
        200,
        {"data": {"api_key": "fi_org_key_placeholder", "secret_key": "fi_org_sec_placeholder"}},
    )
    with httpx.Client(base_url="https://api.example.test", transport=transport) as http:
        result = signup_keys(http, "ci")

    assert ("GET", "/accounts/keys/") in calls
    assert ("POST", "/accounts/key/generate_secret_key/") not in calls
    assert result["api_key"] == "fi_org_key_placeholder"
    assert result["secret_key"] == "fi_org_sec_placeholder"
    assert result["masked_api_key"] == "fi_org…"


def test_signup_keys_raises_on_non_410_error() -> None:
    transport, calls = _make_transport(500, {"error": "internal_error"})
    with httpx.Client(base_url="https://api.example.test", transport=transport) as http:
        with pytest.raises(httpx.HTTPStatusError):
            signup_keys(http, "ci")

    assert ("POST", "/accounts/key/generate_secret_key/") not in calls
