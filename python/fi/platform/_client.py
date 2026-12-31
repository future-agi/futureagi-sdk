"""`Client` / `AsyncClient`: one config, every resource hangs off it.

Extending the client
    - Add methods to a resource in `fi/platform/resources/<name>.py` (hand-written, never regenerated).
    - Swap or add a resource class: `class MyClient(Client): _resources = {**Client._resources, "datasets": MyDatasets}`.
    - Call an endpoint the catalog lacks: `client.request("GET", "/some/path/", query={...})`.
    - Per call: `client.datasets.get(id, options=RequestOptions(timeout=5, headers={...}))`.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, Dict, Mapping

from fi.utils._default_property import default_property
from fi.utils.constants import API_KEY_ENVVAR_NAME, SECRET_KEY_ENVVAR_NAME, get_base_url

from ._resource import ResourceSet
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

if TYPE_CHECKING:
    import httpx

    from .resources import AsyncResources, Resources
    from .resources.insights import AsyncInsights, Insights

    class _SyncClientBase(Resources):
        pass

    class _AsyncClientBase(AsyncResources):
        pass
else:

    class _LoadedAtFirstUse:
        """The ``_resources`` of this package, before `fi.platform.resources` is imported."""

        def __get__(self, client: Any, cls: type) -> Dict[str, type]:
            from . import resources  # noqa: F401  # its `load_into` puts the resources in the place of this object

            return cls._resources

    # The resources of version 0.9.0. One that came later gives way to a class that has used its name before.
    _FIRST_RESOURCES = frozenset(
        "account agents alerts annotation_queues annotations context_credentials contexts dashboards datasets "
        "error_clusters evals experiments file_knowledge_bases gateway knowledge_bases models optimizations projects "
        "prompts provider_keys scores sessions simulation skill_consumption skills spans sql traces usage workspaces".split()
    )

    class _LazyResourceSet(ResourceSet):
        def _init_resources(self, transport: Any) -> None:
            self._transport = transport
            mine = type(self)
            for base in mine.__mro__:
                if base in (_SyncClientBase, _AsyncClientBase):
                    break
                if "_resources" in base.__dict__:
                    for name, cls in base._resources.items():
                        setattr(self, name, cls(transport))
                    return

            # The resources of this package are made at their first use, by `__getattr__`. Python does not get there for
            # a name that the class of a program has too, nor when that class looks names up or sets them in its own way.
            def taken(name: str) -> bool:
                return name in self.__dict__ or any(name in base.__dict__ for base in mine.__mro__)

            own_way = any(
                getattr(mine, hook) is not getattr(_LazyResourceSet, hook)
                for hook in ("__getattr__", "__getattribute__", "__setattr__")
            )
            if own_way:
                now = [name for name in mine._resources if name in _FIRST_RESOURCES or not taken(name)]
            else:
                now = [name for name in _FIRST_RESOURCES if taken(name)]
            for name in now:
                if getattr(getattr(mine, name, None), "fset", True) is not None:  # not a property that cannot be set
                    setattr(self, name, mine._resources[name](transport))

        def __getattr__(self, name: str) -> Any:
            cls = None if name.startswith("_") else type(self)._resources.get(name)
            if cls is not None:
                instance = cls(self._transport)
                setattr(self, name, instance)
                return instance
            following = getattr(super(), "__getattr__", None)  # of a class that stands behind the client
            if following is not None:
                return following(name)
            raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

        def __dir__(self) -> list[str]:
            return sorted(set(super().__dir__()) | set(type(self)._resources))

    class _SyncClientBase(_LazyResourceSet):
        _resources = _LoadedAtFirstUse()

    class _AsyncClientBase(_LazyResourceSet):
        _resources = _LoadedAtFirstUse()

    def load_into(base: type, given: type) -> type:
        """Make ``base``, which the clients inherit from, the class ``given`` that names all resources.

        So a client is a real subclass of `Resources`, and `Resources` need not be loaded before its first use."""
        for name in ("__module__", "__name__", "__qualname__", "__doc__", "__annotations__", "_resources"):
            setattr(base, name, getattr(given, name))
        return base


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


class Client(_SyncClientBase):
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
        self._fleet_client: Any = None
        self._insights_resource: Any = None
        self._init_resources(self._transport)

    @default_property
    def insights(self) -> Insights:
        """Read-only Insights resource (`fi.platform.resources.insights.Insights`)."""
        if self._insights_resource is None:
            from .resources.insights import Insights

            self._insights_resource = Insights(self._transport)
        return self._insights_resource

    @default_property
    def fleet(self) -> Any:
        """Lazy Fleet client (`fi.fleet.FleetClient`) bound to Omega Console / Agent Server."""
        if self._fleet_client is None:
            from fi.fleet import FleetClient

            cfg = self._transport.config
            cfg_key = cfg.api_key or (cfg.auth.api_key if isinstance(cfg.auth, ApiKeyAuth) else None)
            fleet_url = os.environ.get("OMEGA_CONSOLE_URL") or os.environ.get("OMEGA_SERVER_URL") or cfg.base_url
            fleet_key = os.environ.get("OMEGA_API_KEY") or cfg_key
            self._fleet_client = FleetClient(
                url=fleet_url,
                api_key=fleet_key,
                timeout=cfg.timeout,
                max_retries=cfg.max_retries,
                workspace_id=cfg.workspace_id,
            )
        return self._fleet_client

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
        if self._fleet_client is not None:
            self._fleet_client.close()
            self._fleet_client = None
        self._transport.close()

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class AsyncClient(_AsyncClientBase):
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
        self._fleet_client: Any = None
        self._insights_resource: Any = None
        self._init_resources(self._transport)

    @default_property
    def insights(self) -> AsyncInsights:
        """Read-only async Insights resource (`fi.platform.resources.insights.AsyncInsights`)."""
        if self._insights_resource is None:
            from .resources.insights import AsyncInsights

            self._insights_resource = AsyncInsights(self._transport)
        return self._insights_resource

    @default_property
    def fleet(self) -> Any:
        """Lazy async Fleet client (`fi.fleet.AsyncFleetClient`) bound to Omega Console / Agent Server."""
        if self._fleet_client is None:
            from fi.fleet import AsyncFleetClient

            cfg = self._transport.config
            cfg_key = cfg.api_key or (cfg.auth.api_key if isinstance(cfg.auth, ApiKeyAuth) else None)
            fleet_url = os.environ.get("OMEGA_CONSOLE_URL") or os.environ.get("OMEGA_SERVER_URL") or cfg.base_url
            fleet_key = os.environ.get("OMEGA_API_KEY") or cfg_key
            self._fleet_client = AsyncFleetClient(
                url=fleet_url,
                api_key=fleet_key,
                timeout=cfg.timeout,
                max_retries=cfg.max_retries,
                workspace_id=cfg.workspace_id,
            )
        return self._fleet_client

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
        if self._fleet_client is not None:
            await self._fleet_client.aclose()
            self._fleet_client = None
        await self._transport.aclose()

    async def __aenter__(self) -> "AsyncClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()
