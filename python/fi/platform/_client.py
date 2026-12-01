"""`Client` / `AsyncClient`: one config, every resource hangs off it.

Extending the client
    - Add methods to a resource in `fi/platform/resources/<name>.py` (hand-written, never regenerated).
    - Swap or add a resource class: `class MyClient(Client): _resources = {**Client._resources, "datasets": MyDatasets}`.
    - Call an endpoint the catalog lacks: `client.request("GET", "/some/path/", query={...})`.
    - Per call: `client.datasets.get(id, options=RequestOptions(timeout=5, headers={...}))`.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Mapping

import httpx

from fi.utils.constants import API_KEY_ENVVAR_NAME, SECRET_KEY_ENVVAR_NAME, get_base_url

from ._transport import (
    ApiKeyAuth,
    AsyncTransport,
    Auth,
    Config,
    ContextAuth,
    FileInput,
    RequestOptions,
    SyncTransport,
)
from .resources import AsyncResources, Resources


def _config(
    api_key: str | None,
    secret_key: str | None,
    base_url: str | None,
    timeout: float,
    max_retries: int,
    workspace_id: str | None,
    strict_responses: bool,
    default_headers: Mapping[str, str] | None,
    auth: Auth | None,
    allow_insecure_http: bool | None = None,
) -> Config:
    if auth is not None:
        if api_key is not None or secret_key is not None:
            raise ValueError("auth cannot be combined with api_key or secret_key")
        if not isinstance(auth, (ApiKeyAuth, ContextAuth)):
            raise TypeError("auth must be ApiKeyAuth or ContextAuth")
    else:
        api_key = api_key or os.environ.get(API_KEY_ENVVAR_NAME)
        secret_key = secret_key or os.environ.get(SECRET_KEY_ENVVAR_NAME)
        if not api_key or not secret_key:
            raise ValueError(f"pass api_key= and secret_key=, or set {API_KEY_ENVVAR_NAME} and {SECRET_KEY_ENVVAR_NAME}")
    if max_retries < 0:
        raise ValueError("max_retries must be >= 0")
    return Config(
        api_key=api_key,
        secret_key=secret_key,
        base_url=(base_url or get_base_url()).rstrip("/"),
        timeout=timeout,
        max_retries=max_retries,
        workspace_id=workspace_id if isinstance(auth, ContextAuth) else workspace_id or os.environ.get("FI_WORKSPACE_ID"),
        auth=auth,
        strict_responses=strict_responses,
        default_headers=dict(default_headers) if default_headers else None,
        allow_insecure_http=allow_insecure_http,
    )


class Client(Resources):
    """Future AGI platform client.

        from fi.platform import Client
        client = Client()                      # FI_API_KEY / FI_SECRET_KEY / FI_BASE_URL
        for ds in client.datasets.list():
            print(ds.name)

    ``allow_insecure_http``: ``True`` lets the client send its key to a plain ``http://`` URL whose host is not
    loopback (``localhost``, ``127.0.0.0/8`` and ``::1`` need no opt-in). ``None`` (the default) turns the opt-in on
    when ``FI_ALLOW_INSECURE_HTTP`` is ``1``; any other argument value (such as ``False``) turns it off. Without the
    opt-in, such a request raises ``ValueError`` with ``.code`` ``"insecure_http_origin"`` before a connection is made.
    The opt-in does not unlock a host written with userinfo, non-ASCII characters, ``%``, a trailing dot, or an IPv4
    address in a short, hex or octal form. A keyed plain ``http://`` request goes through no proxy; with an
    ``http_client`` passed in, it is refused unless the transport that client selects for the URL goes through no
    proxy, and a client whose transport is ``httpx.MockTransport``, ``WSGITransport`` or ``ASGITransport`` is not
    checked.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        secret_key: str | None = None,
        auth: Auth | None = None,
        base_url: str | None = None,
        workspace_id: str | None = None,
        timeout: float = 60.0,
        max_retries: int = 2,
        strict_responses: bool = False,
        default_headers: Mapping[str, str] | None = None,
        http_client: httpx.Client | None = None,
        allow_insecure_http: bool | None = None,
    ) -> None:
        self._transport = SyncTransport(
            _config(api_key, secret_key, base_url, timeout, max_retries, workspace_id, strict_responses, default_headers, auth, allow_insecure_http), http_client
        )
        self._init_resources(self._transport)

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Dict[str, Any] | None = None,
        body: Any = None,
        files: Dict[str, FileInput | list] | None = None,
        unwrap: str | None = "result",
        multipart: bool = False,
        decode: str = "json",
        options: RequestOptions | None = None,
    ) -> Any:
        """Call any endpoint under the base URL with the client's auth, retries and errors.

        For endpoints the catalog does not describe yet. Returns the decoded JSON with the
        `unwrap` key (the backend's `{status, result}` envelope) removed when present, or the
        whole body as sent with `unwrap=None`;
        `decode="text"` returns the body as text, `"auto"` does so unless the response is JSON.
        """
        return self._transport.raw(method, path, query=query, body=body, files=files, unwrap=unwrap, multipart=multipart, decode=decode, options=options)

    def close(self) -> None:
        self._transport.close()

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class AsyncClient(AsyncResources):
    """Same API as `Client`, with `await` / `async for`.

    ``allow_insecure_http``: ``True`` lets the client send its key to a plain ``http://`` URL whose host is not
    loopback (``localhost``, ``127.0.0.0/8`` and ``::1`` need no opt-in). ``None`` (the default) turns the opt-in on
    when ``FI_ALLOW_INSECURE_HTTP`` is ``1``; any other argument value (such as ``False``) turns it off. Without the
    opt-in, such a request raises ``ValueError`` with ``.code`` ``"insecure_http_origin"`` before a connection is made.
    The opt-in does not unlock a host written with userinfo, non-ASCII characters, ``%``, a trailing dot, or an IPv4
    address in a short, hex or octal form. A keyed plain ``http://`` request goes through no proxy; with an
    ``http_client`` passed in, it is refused unless the transport that client selects for the URL goes through no
    proxy, and a client whose transport is ``httpx.MockTransport``, ``WSGITransport`` or ``ASGITransport`` is not
    checked.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        secret_key: str | None = None,
        auth: Auth | None = None,
        base_url: str | None = None,
        workspace_id: str | None = None,
        timeout: float = 60.0,
        max_retries: int = 2,
        strict_responses: bool = False,
        default_headers: Mapping[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
        allow_insecure_http: bool | None = None,
    ) -> None:
        self._transport = AsyncTransport(
            _config(api_key, secret_key, base_url, timeout, max_retries, workspace_id, strict_responses, default_headers, auth, allow_insecure_http), http_client
        )
        self._init_resources(self._transport)

    async def request(
        self,
        method: str,
        path: str,
        *,
        query: Dict[str, Any] | None = None,
        body: Any = None,
        files: Dict[str, FileInput | list] | None = None,
        unwrap: str | None = "result",
        multipart: bool = False,
        decode: str = "json",
        options: RequestOptions | None = None,
    ) -> Any:
        """See `Client.request`."""
        return await self._transport.raw(method, path, query=query, body=body, files=files, unwrap=unwrap, multipart=multipart, decode=decode, options=options)

    async def aclose(self) -> None:
        await self._transport.aclose()

    async def __aenter__(self) -> "AsyncClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()
