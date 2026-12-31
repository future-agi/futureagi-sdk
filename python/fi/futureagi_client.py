"""Unified Future AGI client facade with Sandbox and platform resource access."""

from __future__ import annotations

import os
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlparse

import httpx

from fi.platform import APIConnectionError, APIError, Client, NotFoundError, RequestOptions
from fi.platform._errors import error_from_response
from fi.sandbox import Sandbox, Sandboxes, SandboxError, SandboxHibernatedError, SandboxNotFoundError
from fi.utils import _http_guard as _guard
from fi.utils._timeouts import limit_connect


def _is_loopback_origin(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")


def _resolve_sandbox_base_url(
    *,
    platform_base_url: Optional[str],
    base_url: Optional[str],
) -> Optional[str]:
    """The address of the sandbox API: what the caller passed, else what the environment names. A platform
    (``base_url``, ``FI_BASE_URL``) serves it under ``/omega/api``."""
    for sandbox_url, platform_url in (
        (platform_base_url, base_url),
        (os.getenv("FI_PLATFORM_BASE_URL"), None),
        (os.getenv("OMEGA_BASE_URL"), os.getenv("FI_BASE_URL")),
    ):
        if sandbox_url and sandbox_url.strip():
            return sandbox_url.strip().rstrip("/")
        if platform_url and platform_url.strip():
            cleaned = platform_url.strip().rstrip("/")
            return cleaned if cleaned.endswith("/omega/api") else f"{cleaned}/omega/api"
    return None


# Instead of the httpx error, which quotes the header value: it can be the token.
_BAD_HEADER = (
    "The request is not valid HTTP. Check the token and the headers for a line break or another character that a "
    "header cannot hold."
)


def _bearer_answer(resp: httpx.Response, route: str) -> Any:
    """The JSON of a sandbox answer, or the platform client's typed error. A 404 without a JSON body, which is how
    a server answers a route it does not have, names ``route`` (``GET /path``)."""
    if resp.status_code >= 300:
        error = error_from_response(resp)
        if resp.status_code == 404 and isinstance(error.body, str):
            text = f"404 The server has no route for {route}. It may be an older release than this SDK expects, or an id in the path may be malformed."
            raise NotFoundError(text, response=resp, body=error.body)
        raise error
    if not resp.content:
        return {}
    try:
        return resp.json()
    except ValueError:
        content_type = resp.headers.get("content-type", "unknown")
        raise APIError(
            f"{resp.status_code} non-JSON response ({content_type})", response=resp, body=resp.text
        ) from None


class _BearerSandboxTransportClient:
    """Minimal sync transport compatible with `Sandboxes` for EE Bearer tokens."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        workspace_id: Optional[str] = None,
        organization_id: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        timeout: float = 60.0,
        http_client: Optional[httpx.Client] = None,
        allow_insecure_http: Optional[bool] = None,
    ) -> None:
        self._allow_insecure_http = allow_insecure_http
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._workspace_id = workspace_id
        self._organization_id = organization_id
        self._extra_headers = dict(extra_headers or {})
        self._owns_client = http_client is None
        self._transport = self
        self.config = type("_Cfg", (), {"api_key": None, "secret_key": token})()
        self._http = http_client or httpx.Client(timeout=limit_connect(timeout))

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def raw(self, *args, **kwargs):
        return self.request(*args, **kwargs)

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, Any]] = None,
        body: Any = None,
        unwrap: Any = None,
        options: Optional[RequestOptions] = None,
    ) -> Any:
        _ = unwrap
        headers: Dict[str, str] = {
            **self._extra_headers,
            "Authorization": f"Bearer {self._token}",
        }
        if self._workspace_id:
            headers["x-omega-workspace"] = self._workspace_id
        if self._organization_id:
            headers["x-omega-org"] = self._organization_id
        if options is not None and getattr(options, "headers", None):
            headers.update(options.headers)

        url = f"{self._base_url}/{path.lstrip('/')}"
        _guard.judge_self_hosted_send(self._http, url, headers, self._allow_insecure_http, ValueError)
        try:
            resp = self._http.request(method, url, params=query, json=body, headers=headers)
        except httpx.LocalProtocolError:
            raise APIConnectionError(_BAD_HEADER) from None
        except httpx.TransportError as exc:
            raise APIConnectionError(str(exc)) from exc
        return _bearer_answer(resp, f"{method} {path}")


class _ClientSandboxes:
    """Sandbox resource bound to a `FutureAGIClient` instance."""

    def __init__(self, api: Sandboxes) -> None:
        self._api = api

    def create(
        self,
        *,
        body: Optional[Mapping[str, Any]] = None,
        template: Optional[str] = "python",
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
    ) -> Sandbox:
        try:
            record = self._api.create(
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
        return Sandbox(sb_id, self._api, info=record, _owns_sandboxes=False, _delete_on_exit=auto_delete)

    def connect(
        self,
        sandbox_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Sandbox:
        try:
            record = self._api.get(sandbox_id, options=options)
        except APIError as exc:
            if exc.status_code == 404:
                raise SandboxNotFoundError(str(exc)) from exc
            raise SandboxError(str(exc)) from exc
        return Sandbox(sandbox_id, self._api, info=record, _owns_sandboxes=False, _delete_on_exit=False)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._api, name)


class FutureAGIClient:
    """High-level Future AGI SDK client supporting both hosted API keys and self-hosted Bearer tokens."""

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
        http_client: Optional[httpx.Client] = None,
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

        self._platform_client: Optional[Client] = None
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
            self._sandbox_transport = _BearerSandboxTransportClient(
                base_url=sandbox_url,
                token=resolved_token,
                workspace_id=resolved_workspace,
                organization_id=resolved_org,
                extra_headers=extra_headers,
                timeout=timeout,
                http_client=http_client,
                allow_insecure_http=allow_insecure_http,
            )
            self._sandboxes = _ClientSandboxes(Sandboxes(self._sandbox_transport))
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
            self._platform_client = Client(**platform_kwargs)

            platform_url = self._platform_client._transport.config.base_url
            sandbox_url = sandbox_url or _resolve_sandbox_base_url(platform_base_url=None, base_url=platform_url)
            if sandbox_url != platform_url:
                sb_kwargs = dict(platform_kwargs)
                sb_kwargs["base_url"] = sandbox_url
                self._sandbox_transport = Client(**sb_kwargs)
                self._sandboxes = _ClientSandboxes(Sandboxes(self._sandbox_transport))
            else:
                self._sandboxes = _ClientSandboxes(Sandboxes(self._platform_client))

    @property
    def sandboxes(self) -> _ClientSandboxes:
        return self._sandboxes

    def close(self) -> None:
        if self._sandbox_transport is not None:
            self._sandbox_transport.close()
        if self._platform_client is not None:
            self._platform_client.close()

    def __enter__(self) -> "FutureAGIClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __getattr__(self, name: str) -> Any:
        if self._platform_client is not None:
            return getattr(self._platform_client, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")


__all__ = ["FutureAGIClient"]
