"""Real requests redirects with an offline adapter and precise cache assertions."""

import copy
import json
from collections import deque
from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from fi.api.auth import APIKeyAuth
from fi.prompt.cache import PromptCache
from fi.prompt.client import Prompt, PromptResponseHandler
from requests import ConnectionError, ConnectTimeout, HTTPError, ReadTimeout, Request, Response, Session
from requests.adapters import HTTPAdapter
from requests_futures.sessions import FuturesSession

BASE_URL = "https://prompts.example.test"
AUTH = {
    "fi_api_key": "synthetic-key",
    "fi_secret_key": "synthetic-secret",
    "fi_base_url": BASE_URL,
}
TEMPLATE_ID = "00000000-0000-0000-0000-000000000001"
NAME = "shared-prompt"

_REAL_FUTURES_REQUEST = FuturesSession.request
_REAL_REBUILD_AUTH = Session.rebuild_auth
_REAL_API_INIT = APIKeyAuth.__init__


def snapshot(text="Published prompt"):
    return {
        "id": TEMPLATE_ID,
        "name": NAME,
        "version": "v1",
        "prompt_config": [
            {
                "configuration": {"model": "test-model"},
                "messages": [{"role": "user", "content": text}],
            }
        ],
    }


@pytest.fixture
def backend(monkeypatch):
    calls, replies, clients = [], deque(), []
    cache = PromptCache(max_workers=0)
    monkeypatch.setattr("fi.prompt.client.prompt_cache", cache)

    def request(session, **kwargs):
        calls.append(copy.deepcopy(kwargs))
        assert replies, "Unexpected HTTP request"
        status, payload = replies.popleft()
        response = Response()
        response.status_code = status
        response._content = b"" if payload is None else json.dumps(payload).encode()
        response.request = Request(
            kwargs["method"], kwargs["url"], params=kwargs["params"]
        ).prepare()
        response.url = response.request.url
        future = Future()
        future.set_result(response)
        return future

    def fetch(**kwargs):
        client = Prompt.get_template_by_name(NAME, **{**AUTH, **kwargs})
        clients.append(client)
        return client

    monkeypatch.setattr(FuturesSession, "request", request)
    yield SimpleNamespace(
        calls=calls, replies=replies, cache=cache, fetch=fetch, clients=clients
    )
    for client in clients:
        client.close()


def redirect_transport(monkeypatch, replies, header="X-Workspace-Id"):
    """Run real requests preparation, futures, and redirect resolution offline.

    When a redirect reply is sent, ``active_headers`` is updated so requests'
    ``rebuild_auth`` applies the redirected identity headers to the follow-up
    hop while ``HTTPAdapter.send`` stays completely offline.
    """
    calls = []
    active_headers = {}

    def patched_init(self, *args, **kwargs):
        if active_headers:
            merged = dict(kwargs.get("default_headers") or {})
            merged.update(active_headers)
            kwargs["default_headers"] = merged
        _REAL_API_INIT(self, *args, **kwargs)

    def patched_rebuild_auth(self, prepared_request, response):
        _REAL_REBUILD_AUTH(self, prepared_request, response)
        for key, value in active_headers.items():
            prepared_request.headers[key] = value

    def send(adapter, request, **kwargs):
        calls.append(
            {
                "method": request.method,
                "url": request.url,
                "headers": dict(request.headers),
            }
        )
        assert replies, "Unexpected offline adapter request"
        kind, payload = replies.pop(0)
        if kind == "connection-error":
            raise ConnectionError("Synthetic transport failure", request=request)
        response = Response()
        response.request = request
        response.url = request.url
        if kind == "redirect":
            assert header not in request.headers
            active_headers[header] = "synthetic-workspace-b"
            response.status_code = 307
            response.headers["Location"] = (
                request.url + ("&" if "?" in request.url else "?") + "redirected=1"
            )
            response._content = b""
        else:
            response.status_code = kind
            response._content = (
                b"" if payload is None else json.dumps(payload).encode()
            )
        return response

    monkeypatch.setattr(APIKeyAuth, "__init__", patched_init)
    monkeypatch.setattr(Session, "rebuild_auth", patched_rebuild_auth)
    monkeypatch.setattr(FuturesSession, "request", _REAL_FUTURES_REQUEST)
    monkeypatch.setattr(HTTPAdapter, "send", send)
    return calls, active_headers


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize(
    "selector",
    [{"version": "v1"}, {"label": "staging"}, {}, {"fallback": True}],
)
@pytest.mark.parametrize("header", ["X-Workspace-Id", "X-Region"])
def test_redirected_fetch_scopes_by_response_request_headers(
    backend, monkeypatch, stale, selector, header
):
    replies = [(404, {})] if selector.get("fallback") else []
    if selector.get("fallback"):
        selector = {"allow_default_fallback": True}
    replies.extend(
        [("redirect", None), (200, {"result": snapshot("Workspace B published")})]
    )
    calls, active_headers = redirect_transport(monkeypatch, replies, header)

    first = backend.fetch(**selector)
    assert first.compile() == [{"role": "user", "content": "Workspace B published"}]
    assert header not in calls[-2]["headers"]
    assert calls[-1]["headers"][header] == "synthetic-workspace-b"
    calls_after_fetch = len(calls)

    keys = repr(list(backend.cache._store))
    assert all(
        value not in keys for value in (AUTH["fi_api_key"], AUTH["fi_secret_key"], "synthetic-workspace-b")
    )

    active_headers.clear()
    if stale:
        for item in backend.cache._store.values():
            item.expiry = 0
        replies.append((503, {"message": "Synthetic unavailable"}))
        with pytest.raises(HTTPError):
            backend.fetch(**selector)
    else:
        replies.append((200, {"result": snapshot("Default workspace published")}))
        found = backend.fetch(**selector)
        assert found.compile() == [
            {"role": "user", "content": "Default workspace published"}
        ], calls
    assert len(calls) == calls_after_fetch + 1

    # Redirected responses must also remain reusable under their final identity.
    active_headers[header] = "synthetic-workspace-b"
    if stale:
        replies.append((503, {"message": "Synthetic unavailable"}))
    assert backend.fetch(**selector).compile() == first.compile()
    assert len(calls) == calls_after_fetch + 1 + int(stale)


@pytest.mark.parametrize("by_name", [False, True])
def test_redirected_delete_invalidates_final_sent_identity(
    backend, monkeypatch, by_name
):
    replies = [
        (200, {"result": snapshot("Default workspace published")}),
        (200, {"result": snapshot("Workspace B published")}),
    ]
    calls, active_headers = redirect_transport(monkeypatch, replies)

    default = backend.fetch(version="v1")
    default_key = next(iter(backend.cache._store))
    active_headers["X-Workspace-Id"] = "synthetic-workspace-b"
    backend.fetch(version="v1")
    workspace_b_key = next(
        key for key in backend.cache._store if key != default_key
    )
    active_headers.clear()

    replies.extend(
        ([(200, {"result": snapshot()})] if by_name else [])
        + [("redirect", None), (204, None)]
    )
    calls_before = len(calls)
    assert (
        Prompt.delete_template_by_name(NAME, **AUTH) if by_name else default.delete()
    ) is True
    assert len(calls) - calls_before == (3 if by_name else 2)
    assert calls[-1]["method"] == "DELETE"
    assert "X-Workspace-Id" not in calls[-2]["headers"]
    assert calls[-1]["headers"]["X-Workspace-Id"] == "synthetic-workspace-b"
    assert (
        default_key in backend.cache._store
    ), "Workspace-B DELETE wrongly evicted the default workspace"
    assert (
        workspace_b_key not in backend.cache._store
    ), "Deleted workspace-B entry was not invalidated"


@pytest.mark.parametrize("cached_workspace_b", [False, True])
def test_redirected_failure_uses_only_final_identity_stale_data(
    backend, monkeypatch, cached_workspace_b
):
    backend.cache._ttl_sec = -1
    replies = [(200, {"result": snapshot("Default workspace stale")})]
    if cached_workspace_b:
        replies.append((200, {"result": snapshot("Workspace B stale")}))
    calls, active_headers = redirect_transport(monkeypatch, replies)

    backend.fetch(version="v1")
    if cached_workspace_b:
        active_headers["X-Workspace-Id"] = "synthetic-workspace-b"
        backend.fetch(version="v1")
        active_headers.clear()

    replies.extend([("redirect", None), (503, {"message": "Synthetic unavailable"})])
    calls_before = len(calls)
    if cached_workspace_b:
        assert backend.fetch(version="v1").compile() == [
            {"role": "user", "content": "Workspace B stale"},
        ]
    else:
        with pytest.raises(HTTPError):
            backend.fetch(version="v1")
    assert len(calls) - calls_before == 2
    assert calls[-1]["headers"]["X-Workspace-Id"] == "synthetic-workspace-b"


def test_redirect_scope_does_not_reread_headers_after_response(backend, monkeypatch):
    original_parse = PromptResponseHandler._parse_success
    replies = [("redirect", None), (200, {"result": snapshot("Workspace B published")})]
    calls, active_headers = redirect_transport(monkeypatch, replies)

    def parse(cls, response):
        assert response.request.headers["X-Workspace-Id"] == "synthetic-workspace-b"
        active_headers.clear()
        return original_parse(response)

    monkeypatch.setattr(PromptResponseHandler, "_parse_success", classmethod(parse))
    first = backend.fetch(version="v1")
    active_headers["X-Workspace-Id"] = "synthetic-workspace-b"
    assert backend.fetch(version="v1").compile() == first.compile()
    assert len(calls) == 2


def test_redirected_transport_failure_does_not_use_unconfirmed_stale_scope(
    backend, monkeypatch
):
    backend.cache._ttl_sec = -1
    replies = [(200, {"result": snapshot("Default workspace stale")})]
    calls, _ = redirect_transport(monkeypatch, replies)
    backend.fetch(version="v1")

    replies.extend([("redirect", None), ("connection-error", None)] * 3)
    calls_before = len(calls)
    with pytest.raises(ConnectionError, match="Synthetic transport failure"):
        backend.fetch(version="v1")
    assert len(calls) - calls_before == 6
    assert calls[-1]["headers"]["X-Workspace-Id"] == "synthetic-workspace-b"


def test_redirected_transport_failure_uses_the_copy_of_the_final_identity(
    backend, monkeypatch
):
    backend.cache._ttl_sec = -1
    replies = [
        (200, {"result": snapshot("Default workspace stale")}),
        (200, {"result": snapshot("Workspace B stale")}),
    ]
    _, active_headers = redirect_transport(monkeypatch, replies)
    backend.fetch(version="v1")
    active_headers["X-Workspace-Id"] = "synthetic-workspace-b"
    backend.fetch(version="v1")
    active_headers.clear()

    replies.extend([("redirect", None), ("connection-error", None)] * 3)
    assert backend.fetch(version="v1").compile() == [
        {"role": "user", "content": "Workspace B stale"}
    ]


@pytest.mark.parametrize("redirected", [False, True])
@pytest.mark.parametrize("error", [ConnectionError, ConnectTimeout, ReadTimeout])
def test_an_unreachable_server_is_covered_by_the_cached_copy_however_old(
    backend, monkeypatch, redirected, error
):
    down = []

    def send(adapter, request, **kwargs):
        response = Response()
        response.request = request
        response.url = request.url
        if redirected and "redirected=1" not in request.url:
            response.status_code = 307
            response.headers["Location"] = request.url + "&redirected=1"
            response._content = b""
            return response
        if down:
            raise error("Synthetic transport failure", request=request)
        response.status_code = 200
        response._content = json.dumps({"result": snapshot("Saved prompt")}).encode()
        return response

    monkeypatch.setattr(FuturesSession, "request", _REAL_FUTURES_REQUEST)
    monkeypatch.setattr(HTTPAdapter, "send", send)
    monkeypatch.setattr("fi.api.auth.time.sleep", lambda seconds: None)
    said = []
    monkeypatch.setattr(
        "fi.prompt.client.logger.warning", lambda message, *args: said.append(message % args)
    )
    first = backend.fetch(label="production")
    for item in backend.cache._store.values():
        item.expiry = 0  # years ago
    down.append(True)

    for calls in (1, 2):
        assert backend.fetch(label="production").compile() == first.compile()
        assert len(said) == calls and "stale cached template" in said[-1]
    with pytest.raises(error):  # another caller has no copy to use
        backend.fetch(label="production", fi_api_key="another-key")


@pytest.mark.parametrize("by_name", [False, True])
def test_redirected_failed_delete_preserves_both_identities(
    backend, monkeypatch, by_name
):
    replies = [
        (200, {"result": snapshot("Default workspace published")}),
        (200, {"result": snapshot("Workspace B published")}),
    ]
    calls, active_headers = redirect_transport(monkeypatch, replies)

    default = backend.fetch(version="v1")
    active_headers["X-Workspace-Id"] = "synthetic-workspace-b"
    backend.fetch(version="v1")
    keys = set(backend.cache._store)
    active_headers.clear()

    replies.extend(
        ([(200, {"result": snapshot()})] if by_name else [])
        + [("redirect", None), (503, {"message": "Synthetic unavailable"})]
    )
    calls_before = len(calls)
    with pytest.raises(HTTPError):
        Prompt.delete_template_by_name(NAME, **AUTH) if by_name else default.delete()
    assert set(backend.cache._store) == keys
    assert default.template is not None
    assert len(calls) - calls_before == (3 if by_name else 2)
    assert calls[-1]["headers"]["X-Workspace-Id"] == "synthetic-workspace-b"


def test_multiple_redirects_use_all_final_identity_headers(backend, monkeypatch):
    calls = []
    active_headers = {}

    def patched_init(self, *args, **kwargs):
        if active_headers:
            merged = dict(kwargs.get("default_headers") or {})
            merged.update(active_headers)
            kwargs["default_headers"] = merged
        _REAL_API_INIT(self, *args, **kwargs)

    def patched_rebuild_auth(self, prepared_request, response):
        _REAL_REBUILD_AUTH(self, prepared_request, response)
        for key, value in active_headers.items():
            prepared_request.headers[key] = value

    def send(adapter, request, **kwargs):
        calls.append(request)
        response = Response()
        response.request = request
        response.url = request.url
        if len(calls) <= 2:
            active_headers["X-Workspace-Id"] = "synthetic-workspace-b"
            if len(calls) == 2:
                active_headers["X-Region"] = "synthetic-region"
            response.status_code = 307
            response.headers["Location"] = request.url + "&redirected=1"
            response._content = b""
        else:
            response.status_code = 200
            response._content = json.dumps(
                {"result": snapshot("Final workspace")}
            ).encode()
        return response

    monkeypatch.setattr(APIKeyAuth, "__init__", patched_init)
    monkeypatch.setattr(Session, "rebuild_auth", patched_rebuild_auth)
    monkeypatch.setattr(FuturesSession, "request", _REAL_FUTURES_REQUEST)
    monkeypatch.setattr(HTTPAdapter, "send", send)

    first = backend.fetch(version="v1")
    assert len(calls) == 3
    assert "X-Workspace-Id" not in calls[0].headers
    assert "X-Region" not in calls[1].headers
    assert calls[2].headers["X-Region"] == "synthetic-region"
    assert backend.fetch(version="v1").compile() == first.compile()
    assert len(calls) == 3
    keys = repr(list(backend.cache._store))
    assert "synthetic-workspace-b" not in keys
    assert "synthetic-region" not in keys


@pytest.mark.parametrize("status", [302, 307])
def test_redirect_without_header_change_preserves_cache_hits(
    backend, monkeypatch, status
):
    calls = []

    def send(adapter, request, **kwargs):
        calls.append(request)
        response = Response()
        response.request = request
        response.url = request.url
        if len(calls) == 1:
            response.status_code = status
            response.headers["Location"] = request.url + "&redirected=1"
            response._content = b""
        else:
            response.status_code = 200
            response._content = json.dumps(
                {"result": snapshot("Default workspace published")}
            ).encode()
        return response

    monkeypatch.setattr(FuturesSession, "request", _REAL_FUTURES_REQUEST)
    monkeypatch.setattr(HTTPAdapter, "send", send)
    first = backend.fetch(version="v1")
    again = backend.fetch(version="v1")
    assert (
        again.compile()
        == first.compile()
        == [{"role": "user", "content": "Default workspace published"}]
    )
    assert len(calls) == 2
