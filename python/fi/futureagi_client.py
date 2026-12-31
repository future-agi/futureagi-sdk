"""Unified Future AGI client facade with Sandbox and platform resource access."""

from __future__ import annotations

import itertools
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlparse

import httpx

from fi.platform import APIConnectionError, APIError, Client, NotFoundError, RequestOptions
from fi.platform._errors import error_from_response
from fi.platform._transport import (
    Operation,
    _backoff,
    _can_retry,
    _decode,
    _header_token,
    _merge_headers,
    _retry_after_exceeds_budget,
    raw_operation,
)
from fi.sandbox import Sandbox, Sandboxes, SandboxError, SandboxHibernatedError, SandboxNotFoundError
from fi.utils import _http_guard as _guard
from fi.utils._timeouts import for_call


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


def _bearer_answer(op: Operation, resp: httpx.Response) -> Any:
    """The result of a sandbox answer, or the platform client's typed error. A 404 without a JSON body, which is how
    a server answers a route it does not have, names the route (``GET /path``)."""
    if resp.status_code >= 300:
        error = error_from_response(resp)
        if resp.status_code == 404 and isinstance(error.body, str):
            text = f"404 The server has no route for {op.method} {op.path}. It may be an older release than this SDK expects, or an id in the path may be malformed."
            raise NotFoundError(text, response=resp, body=error.body)
        raise error
    return _decode(op, resp)


@dataclass(frozen=True)
class _BearerConfig:
    """What a token client sends with each request, as ``fi.platform`` keeps it for API keys."""

    secret_key: str = field(repr=False)  # the token
    timeout: float
    max_retries: int
    workspace_id: Optional[str] = None
    organization_id: Optional[str] = None
    extra_headers: Mapping[str, str] = field(default_factory=dict, repr=False)

    def headers(self, options: Optional[RequestOptions]) -> Dict[str, str]:
        scope = {"x-omega-workspace": self.workspace_id, "x-omega-org": self.organization_id}
        headers = _merge_headers(
            self.extra_headers,
            {"Authorization": f"Bearer {self.secret_key}"},
            {name: value for name, value in scope.items() if value},
            options.headers if options else None,
        )
        if options and options.idempotency_key is not None:
            headers = _merge_headers(headers, {"Idempotency-Key": _header_token(options.idempotency_key, "Idempotency-Key")})
        return headers

    def timeout_for(self, options: Optional[RequestOptions]) -> Any:
        return for_call(options.timeout if options and options.timeout is not None else self.timeout, self.timeout)

    def sends_again(
        self, op: Operation, resp: Optional[httpx.Response], attempt: int, options: Optional[RequestOptions]
    ) -> bool:
        """Whether to repeat a request that got ``resp`` (None: no answer), by the rules for API keys."""
        retries = options.max_retries if options and options.max_retries is not None else self.max_retries
        status = None if resp is None else resp.status_code
        return _can_retry(op, status, attempt, retries) and not _retry_after_exceeds_budget(resp)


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
        max_retries: int = 2,
        http_client: Optional[httpx.Client] = None,
        allow_insecure_http: Optional[bool] = None,
    ) -> None:
        self._allow_insecure_http = allow_insecure_http
        self._base_url = base_url.rstrip("/")
        self._owns_client = http_client is None
        self._transport = self
        self.config = _BearerConfig(token, timeout, max_retries, workspace_id, organization_id, dict(extra_headers or {}))
        self._http = http_client or httpx.Client(timeout=self.config.timeout_for(None))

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
                resp = self._http.request(method, url, params=query, json=body, headers=headers, timeout=timeout)
            except httpx.LocalProtocolError:
                raise APIConnectionError(_BAD_HEADER) from None
            except httpx.TransportError as exc:
                if not self.config.sends_again(op, None, attempt, options):
                    raise APIConnectionError(str(exc)) from exc
            if resp is not None and not self.config.sends_again(op, resp, attempt, options):
                return _bearer_answer(op, resp)
            time.sleep(_backoff(attempt, resp))


class _ClientSandboxes:
    """Sandbox resource bound to a `FutureAGIClient` instance."""

    def __init__(self, api: Sandboxes) -> None:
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
                max_retries=max_retries,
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
