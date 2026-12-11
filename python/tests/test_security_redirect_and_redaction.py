"""Unit tests for 0.9.0 security P3 follow-ups (OME-1132):
- Unparseable Location header origin / '(unreadable)' fallback in fi.api.auth & _http_guard
- Context credential and resolution lease redirect refusal on any 3xx in platform transport
"""

from __future__ import annotations

import httpx
import pytest
import requests

from fi.api.auth import _redirect_origin
from fi.platform import APIConnectionError, AsyncClient, Client, ContextAuth, RequestOptions
from fi.utils import _http_guard as _guard


def test_redirect_origin_strips_path_query_userinfo_and_falls_back_to_unreadable() -> None:
    assert _redirect_origin("https://user:pass@api.example.com:8443/secret?tok=1#frag") == "https://api.example.com:8443"
    assert _redirect_origin("/relative/path?x=1", "https://api.example.com") == "https://api.example.com"
    assert _redirect_origin("http://[::1/") == "(unreadable)"
    assert _redirect_origin("http://example.com:notaport/x") == "(unreadable)"
    assert _redirect_origin("   ") == "(unreadable)"
    assert _redirect_origin("https://example.com/\r\nX-Inject: 1") == "(unreadable)"
    assert _redirect_origin(None) == "(unreadable)"


def test_requests_redirect_check_refuses_unparseable_location_with_guard_code() -> None:
    resp = requests.Response()
    resp.status_code = 302
    resp.url = "https://api.example.com/v1/test"
    resp.headers["Location"] = "http://[::1/bad"
    req = requests.Request("GET", resp.url, headers={"X-Api-Key": "k", "X-Secret-Key": "s"}).prepare()
    resp.request = req

    hook = _guard.requests_redirect_check(keyed=True, allow_insecure_http=False)
    with pytest.raises(ValueError) as exc_info:
        hook(resp)

    assert getattr(exc_info.value, "code", None) == _guard.ERROR_CODE
    assert "(unreadable)" in str(exc_info.value)


def test_platform_sync_unparseable_location_reports_unreadable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://[::1/bad"}, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        with pytest.raises(APIConnectionError, match=r"\(unreadable\)"):
            client._transport.raw("GET", "/v1/ping")


def test_platform_sync_cross_origin_redirect_logs_origin_not_query() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": "https://evil.example.net/steal?secret_token=abc123"},
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        with pytest.raises(APIConnectionError) as exc_info:
            client._transport.raw("GET", "/v1/ping")

    msg = str(exc_info.value)
    assert "https://evil.example.net:443" in msg
    assert "secret_token" not in msg


@pytest.mark.parametrize("status_code,headers", [
    (302, {"Location": "/same-origin/next"}),
    (302, {}),
    (304, {}),
    (307, {"Location": "http://[::1/bad"}),
])
def test_context_auth_and_lease_refuse_all_3xx_sync(status_code: int, headers: dict[str, str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, headers=headers, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        ctx_client = Client(
            auth=ContextAuth("ctx-token-placeholder"),
            base_url="https://api.example.com",
            http_client=http,
        )
        with pytest.raises(APIConnectionError, match="Context credentials and resolution leases cannot follow redirects"):
            ctx_client._transport.raw("GET", "/v1/context")

        lease_client = Client(
            api_key="k",
            secret_key="s",
            base_url="https://api.example.com",
            http_client=http,
        )
        with pytest.raises(APIConnectionError, match="Context credentials and resolution leases cannot follow redirects"):
            lease_client._transport.raw(
                "GET",
                "/v1/context",
                options=RequestOptions(resolution_id="res-123"),
            )


@pytest.mark.asyncio
async def test_context_lease_and_unparseable_redirect_async() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ctx":
            return httpx.Response(304, request=request)
        return httpx.Response(302, headers={"Location": "http://[::1/bad"}, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = AsyncClient(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        with pytest.raises(APIConnectionError, match="Context credentials and resolution leases cannot follow redirects"):
            await client._transport.raw("GET", "/v1/ctx", options=RequestOptions(resolution_id="res-async"))
        with pytest.raises(APIConnectionError, match=r"\(unreadable\)"):
            await client._transport.raw("GET", "/v1/other")
