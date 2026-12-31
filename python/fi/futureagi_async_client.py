"""Async Future AGI client facade with Sandbox and platform resource access."""

from __future__ import annotations

import asyncio
import itertools
import os
from typing import Any, Dict, Mapping, Optional

import httpx

from fi.futureagi_client import (
    _BAD_HEADER,
    _bearer_answer,
    _BearerConfig,
    _is_loopback_origin,
    _resolve_sandbox_base_url,
)
from fi.platform import APIConnectionError, APIError, AsyncClient, RequestOptions
from fi.platform._transport import _backoff, raw_operation
from fi.sandbox import (
    AsyncSandbox,
    AsyncSandboxes,
    SandboxError,
    SandboxHibernatedError,
    SandboxNotFoundError,
)
from fi.sandbox._client import _aclose_client, _AsyncSandboxCreation
from fi.utils import _http_guard as _guard


class _AsyncBearerSandboxTransportClient:
    """Minimal async transport compatible with `AsyncSandboxes` for EE Bearer tokens."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        workspace_id: Optional[str] = None,
        organization_id: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        timeout: float = 60.0,
        max_retries: int = 2,
        http_client: Optional[httpx.AsyncClient] = None,
        allow_insecure_http: Optional[bool] = None,
    ) -> None:
        self._allow_insecure_http = allow_insecure_http
        self._base_url = base_url.rstrip("/")
        self._owns_client = http_client is None
        self._transport = self
        self.config = _BearerConfig(token, timeout, max_retries, workspace_id, organization_id, dict(extra_headers or {}))
        self._http = http_client or httpx.AsyncClient(timeout=self.config.timeout_for(None))

    async def close(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    async def raw(self, *args, **kwargs):
        return await self.request(*args, **kwargs)

    async def request(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, Any]] = None,
        body: Any = None,
        unwrap: Any = None,
        decode: str = "json",
        options: Optional[RequestOptions] = None,
    ) -> Any:
        op = raw_operation(method, path, unwrap=unwrap, decode=decode)
        headers, timeout = self.config.headers(options), self.config.timeout_for(options)
        url = f"{self._base_url}/{path.lstrip('/')}"
        for attempt in itertools.count():
            _guard.judge_self_hosted_send(self._http, url, headers, self._allow_insecure_http, ValueError)
            resp = None
            try:
                resp = await self._http.request(method, url, params=query, json=body, headers=headers, timeout=timeout)
            except httpx.LocalProtocolError:
                raise APIConnectionError(_BAD_HEADER) from None
            except httpx.TransportError as exc:
                if not self.config.sends_again(op, None, attempt, options):
                    raise APIConnectionError(str(exc)) from exc
            if resp is not None and not self.config.sends_again(op, resp, attempt, options):
                return _bearer_answer(op, resp)
            await asyncio.sleep(_backoff(attempt, resp))


class _AsyncClientSandboxes:
    """Async Sandbox resource bound to an `AsyncFutureAGIClient` instance."""

    def __init__(self, api: AsyncSandboxes) -> None:
        self._api = api

    def create(
        self,
        *,
        body: Optional[Mapping[str, Any]] = None,
        template: Optional[str] = None,
        image: Optional[str] = None,
        size: Optional[str] = None,
        cpu: Optional[int] = None,
        memory_mb: Optional[int] = None,
        memory_gb: Optional[float] = None,
        name: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        auto_delete: bool = True,
        options: Optional[RequestOptions] = None,
    ) -> "_AsyncSandboxCreation[AsyncSandbox]":
        """Create a sandbox. Use as `sbx = await client.sandboxes.create(...)` or
        `async with client.sandboxes.create(...) as sbx:` (deletes on exit when `auto_delete` is true)."""
        return _AsyncSandboxCreation(
            lambda: self._create(
                body=body,
                template=template,
                image=image,
                size=size,
                cpu=cpu,
                memory_mb=memory_mb,
                memory_gb=memory_gb,
                name=name,
                env=env,
                metadata=metadata,
                auto_delete=auto_delete,
                options=options,
            )
        )

    async def _create(
        self,
        *,
        body: Optional[Mapping[str, Any]],
        template: Optional[str],
        image: Optional[str],
        size: Optional[str],
        cpu: Optional[int],
        memory_mb: Optional[int],
        memory_gb: Optional[float],
        name: Optional[str],
        env: Optional[Mapping[str, str]],
        metadata: Optional[Mapping[str, Any]],
        auto_delete: bool,
        options: Optional[RequestOptions],
    ) -> AsyncSandbox:
        try:
            record = await self._api.create(
                body=body,
                template=template,
                image=image,
                size=size,
                cpu=cpu,
                memory_mb=memory_mb,
                memory_gb=memory_gb,
                name=name,
                env=env,
                metadata=metadata,
                options=options,
            )
        except APIError as exc:
            if exc.status_code == 404:
                raise SandboxNotFoundError(str(exc)) from exc
            if exc.status_code == 409 and "hibernat" in str(exc).lower():
                raise SandboxHibernatedError(str(exc)) from exc
            raise SandboxError(str(exc)) from exc
        sb_id = str(record.get("id") or record.get("sandbox_id") or "")
        if not sb_id:
            raise SandboxError("sandbox create returned no id")
        return AsyncSandbox(sb_id, self._api, info=record, _owns_sandboxes=False, _delete_on_exit=auto_delete)

    def connect(
        self,
        sandbox_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> "_AsyncSandboxCreation[AsyncSandbox]":
        """Attach to an existing sandbox. Use as `sbx = await client.sandboxes.connect(id)` or
        `async with client.sandboxes.connect(id) as sbx:` (never deletes on exit)."""
        return _AsyncSandboxCreation(lambda: self._connect(sandbox_id, options=options))

    async def _connect(
        self,
        sandbox_id: str,
        *,
        options: Optional[RequestOptions],
    ) -> AsyncSandbox:
        try:
            record = await self._api.get(sandbox_id, options=options)
        except APIError as exc:
            if exc.status_code == 404:
                raise SandboxNotFoundError(str(exc)) from exc
            raise SandboxError(str(exc)) from exc
        return AsyncSandbox(sandbox_id, self._api, info=record, _owns_sandboxes=False, _delete_on_exit=False)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._api, name)


class AsyncFutureAGIClient:
    """Async Future AGI SDK client supporting both hosted API keys and self-hosted Bearer tokens."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        base_url: Optional[str] = None,
        platform_base_url: Optional[str] = None,
        platform_token: Optional[str] = None,
        workspace_id: Optional[str] = None,
        organization_id: Optional[str] = None,
        allow_custom_base_url: bool = False,
        allow_insecure_http: Optional[bool] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        timeout: float = 60.0,
        max_retries: int = 2,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        resolved_token = platform_token
        if resolved_token is None and api_key is None and secret_key is None:
            if not (os.getenv("FI_API_KEY") and os.getenv("FI_SECRET_KEY")):
                env_token = (os.getenv("FUTUREAGI_OMEGA_API_KEY") or "").strip()
                if env_token:
                    resolved_token = env_token

        resolved_workspace = workspace_id or (os.getenv("FI_WORKSPACE_ID") or "").strip() or None
        resolved_org = organization_id or (os.getenv("FI_ORGANIZATION_ID") or "").strip() or None
        sandbox_url = _resolve_sandbox_base_url(
            platform_base_url=platform_base_url,
            base_url=base_url,
        )

        self._platform_client: Optional[AsyncClient] = None
        self._sandbox_transport: Any = None

        if resolved_token:
            if not sandbox_url:
                raise ValueError(
                    "missing_base_url: set platform_base_url or OMEGA_BASE_URL / FI_PLATFORM_BASE_URL"
                )
            if not allow_custom_base_url and not _is_loopback_origin(sandbox_url):
                raise ValueError(
                    "allow_custom_base_url=True is required to send platform_token to a non-loopback origin"
                )
            self._sandbox_transport = _AsyncBearerSandboxTransportClient(
                base_url=sandbox_url,
                token=resolved_token,
                workspace_id=resolved_workspace,
                organization_id=resolved_org,
                extra_headers=extra_headers,
                timeout=timeout,
                max_retries=max_retries,
                http_client=http_client,
                allow_insecure_http=allow_insecure_http,
            )
            self._sandboxes = _AsyncClientSandboxes(AsyncSandboxes(self._sandbox_transport))
        else:
            headers = dict(extra_headers or {})
            if resolved_org:
                headers.setdefault("X-Organization-Id", resolved_org)
            platform_kwargs: Dict[str, Any] = {
                "api_key": api_key,
                "secret_key": secret_key,
                "base_url": base_url,
                "workspace_id": resolved_workspace,
                "timeout": timeout,
                "max_retries": max_retries,
                "default_headers": headers or None,
                "http_client": http_client,
            }
            if allow_insecure_http is not None:
                platform_kwargs["allow_insecure_http"] = allow_insecure_http
            self._platform_client = AsyncClient(**platform_kwargs)

            platform_url = self._platform_client._transport.config.base_url
            sandbox_url = sandbox_url or _resolve_sandbox_base_url(platform_base_url=None, base_url=platform_url)
            if sandbox_url != platform_url:
                sb_kwargs = dict(platform_kwargs)
                sb_kwargs["base_url"] = sandbox_url
                self._sandbox_transport = AsyncClient(**sb_kwargs)
                self._sandboxes = _AsyncClientSandboxes(AsyncSandboxes(self._sandbox_transport))
            else:
                self._sandboxes = _AsyncClientSandboxes(AsyncSandboxes(self._platform_client))

    @property
    def sandboxes(self) -> _AsyncClientSandboxes:
        return self._sandboxes

    async def close(self) -> None:
        try:
            if self._sandbox_transport is not None:
                await _aclose_client(self._sandbox_transport)
        finally:
            if self._platform_client is not None:
                await _aclose_client(self._platform_client)

    async def __aenter__(self) -> "AsyncFutureAGIClient":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def __getattr__(self, name: str) -> Any:
        if self._platform_client is not None:
            return getattr(self._platform_client, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")


__all__ = ["AsyncFutureAGIClient"]
