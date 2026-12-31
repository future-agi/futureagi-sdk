"""Hand-written additions to `client.gateway`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
regeneration. The generated methods live in `fi.platform.resources.base`.

Exposes full Gateway management CRUD families backed by `/agentcc/`:
- `client.gateway.providers` (`/agentcc/provider-credentials/`)
- `client.gateway.api_keys` / `client.gateway.keys` (`/agentcc/api-keys/`)
- `client.gateway.mcp` / `client.gateway.mcp_registry` (`/agentcc/mcp-registry/`, `/agentcc/mcp/`)
- `client.gateway.connectors` (`/agentcc/connectors/`)
- `client.gateway.account_pools` (`/agentcc/account-pools/`)
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Sequence
from urllib.parse import quote

from fi.utils._default_property import default_property

from ...utils._lists import as_list
from .._resource import Resource
from .._transport import AsyncTransport, RequestOptions, SyncTransport
from .base import AsyncGatewayResource, GatewayResource

_UNSET: Any = object()


def _seg(value: str | int, label: str) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError(f"{label} is required")
    return quote(text, safe="")


def _compact(values: Mapping[str, Any], extra: Mapping[str, Any] | None = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {k: v for k, v in values.items() if v is not None and v is not _UNSET}
    if extra:
        out.update(extra)
    return out


def _clean_query(values: Mapping[str, Any], extra: Mapping[str, Any] | None = None) -> Dict[str, Any] | None:
    out = _compact(values, extra)
    return out or None


def _bool_query(value: bool | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def _provider_create_body(
    *,
    provider_name: str,
    credentials: Mapping[str, str],
    display_name: str | None = None,
    base_url: str | None = None,
    api_format: str | None = None,
    models_list: Sequence[str] | None = None,
    default_timeout_seconds: int | None = None,
    max_concurrent: int | None = None,
    conn_pool_size: int | None = None,
    extra_config: Mapping[str, Any] | None = None,
    extra_body: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    return _compact(
        {
            "provider_name": provider_name,
            "credentials": dict(credentials),
            "display_name": display_name,
            "base_url": base_url,
            "api_format": api_format,
            "models_list": as_list(models_list) if models_list is not None else None,
            "default_timeout_seconds": default_timeout_seconds,
            "max_concurrent": max_concurrent,
            "conn_pool_size": conn_pool_size,
            "extra_config": dict(extra_config) if extra_config is not None else None,
        },
        extra_body,
    )


def _provider_update_body(
    *,
    display_name: str | None = None,
    credentials: Mapping[str, str] | None = None,
    base_url: str | None = None,
    api_format: str | None = None,
    models_list: Sequence[str] | None = None,
    default_timeout_seconds: int | None = None,
    max_concurrent: int | None = None,
    conn_pool_size: int | None = None,
    extra_config: Mapping[str, Any] | None = None,
    is_active: bool | None = None,
    extra_body: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    return _compact(
        {
            "display_name": display_name,
            "credentials": dict(credentials) if credentials is not None else None,
            "base_url": base_url,
            "api_format": api_format,
            "models_list": as_list(models_list) if models_list is not None else None,
            "default_timeout_seconds": default_timeout_seconds,
            "max_concurrent": max_concurrent,
            "conn_pool_size": conn_pool_size,
            "extra_config": dict(extra_config) if extra_config is not None else None,
            "is_active": is_active,
        },
        extra_body,
    )


def _api_key_create_body(
    *,
    name: str,
    owner: str | None = None,
    project_id: str | None = None,
    allowed_models: Sequence[str] | None = None,
    allowed_providers: Sequence[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
    expires_at: str | None = None,
    log_content: str | None = None,
    rotates_key_id: str | None = None,
    revoke_rotated_key: bool | None = None,
    extra_body: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    return _compact(
        {
            "name": name,
            "owner": owner,
            "project_id": project_id,
            "allowed_models": as_list(allowed_models) if allowed_models is not None else None,
            "allowed_providers": as_list(allowed_providers) if allowed_providers is not None else None,
            "metadata": dict(metadata) if metadata is not None else None,
            "expires_at": expires_at,
            "log_content": log_content,
            "rotates_key_id": rotates_key_id,
            "revoke_rotated_key": revoke_rotated_key,
        },
        extra_body,
    )


def _api_key_update_body(
    *,
    name: str | None = None,
    owner: str | None = None,
    allowed_models: Sequence[str] | None = None,
    allowed_providers: Sequence[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
    expires_at: Any = _UNSET,
    log_content: str | None = None,
    extra_body: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    body = _compact(
        {
            "name": name,
            "owner": owner,
            "allowed_models": as_list(allowed_models) if allowed_models is not None else None,
            "allowed_providers": as_list(allowed_providers) if allowed_providers is not None else None,
            "metadata": dict(metadata) if metadata is not None else None,
            "log_content": log_content,
        },
        extra_body,
    )
    if expires_at is not _UNSET:
        body["expires_at"] = expires_at
    return body


def _mcp_registry_body(
    *,
    name: str | None = None,
    version: str | None = None,
    description: str | None = None,
    remote_url: str | None = None,
    transport: str | None = None,
    review_status: str | None = None,
    extra_body: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    return _compact(
        {
            "name": name,
            "version": version,
            "description": description,
            "remote_url": remote_url,
            "transport": transport,
            "review_status": review_status,
        },
        extra_body,
    )


def _mcp_credential_body(
    *,
    server_id: str | None = None,
    kind: str | None = None,
    value: str | None = None,
    header_name: str | None = None,
    placement: str | None = None,
    name: str | None = None,
    extra_body: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    return _compact(
        {
            "server_id": server_id,
            "kind": kind,
            "value": value,
            "header_name": header_name,
            "in": placement,
            "name": name,
        },
        extra_body,
    )


def _connector_add_body(
    *,
    provider: str | None = None,
    mode: str | None = None,
    url_variables: Mapping[str, str] | None = None,
    part_values: Mapping[str, str] | None = None,
    credential: Mapping[str, Any] | None = None,
    extra_body: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    return _compact(
        {
            "provider": provider,
            "mode": mode,
            "url_variables": dict(url_variables) if url_variables is not None else None,
            "part_values": dict(part_values) if part_values is not None else None,
            "credential": dict(credential) if credential is not None else None,
        },
        extra_body,
    )


# ---------------------------------------------------------------------------
# Sync gateway management resources
# ---------------------------------------------------------------------------


class GatewayProviders(Resource):
    """`client.gateway.providers` — Gateway BYOK provider credentials (`/agentcc/provider-credentials/`)."""

    _t: SyncTransport

    def list(
        self,
        *,
        provider_name: str | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return self._t.raw(
            "GET",
            "/agentcc/provider-credentials/",
            query=_clean_query({"provider_name": provider_name}, extra_query),
            options=options,
        )

    def get(self, credential_id: str, *, options: RequestOptions | None = None) -> Any:
        cid = _seg(credential_id, "credential_id")
        return self._t.raw("GET", f"/agentcc/provider-credentials/{cid}/", options=options)

    def create(
        self,
        *,
        provider_name: str,
        credentials: Mapping[str, str],
        display_name: str | None = None,
        base_url: str | None = None,
        api_format: str | None = None,
        models_list: Sequence[str] | None = None,
        default_timeout_seconds: int | None = None,
        max_concurrent: int | None = None,
        conn_pool_size: int | None = None,
        extra_config: Mapping[str, Any] | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        body = _provider_create_body(
            provider_name=provider_name,
            credentials=credentials,
            display_name=display_name,
            base_url=base_url,
            api_format=api_format,
            models_list=models_list,
            default_timeout_seconds=default_timeout_seconds,
            max_concurrent=max_concurrent,
            conn_pool_size=conn_pool_size,
            extra_config=extra_config,
            extra_body=extra_body,
        )
        return self._t.raw("POST", "/agentcc/provider-credentials/", body=body, options=options)

    def update(
        self,
        credential_id: str,
        *,
        display_name: str | None = None,
        credentials: Mapping[str, str] | None = None,
        base_url: str | None = None,
        api_format: str | None = None,
        models_list: Sequence[str] | None = None,
        default_timeout_seconds: int | None = None,
        max_concurrent: int | None = None,
        conn_pool_size: int | None = None,
        extra_config: Mapping[str, Any] | None = None,
        is_active: bool | None = None,
        extra_body: Mapping[str, Any] | None = None,
        replace: bool = False,
        options: RequestOptions | None = None,
    ) -> Any:
        cid = _seg(credential_id, "credential_id")
        body = _provider_update_body(
            display_name=display_name,
            credentials=credentials,
            base_url=base_url,
            api_format=api_format,
            models_list=models_list,
            default_timeout_seconds=default_timeout_seconds,
            max_concurrent=max_concurrent,
            conn_pool_size=conn_pool_size,
            extra_config=extra_config,
            is_active=is_active,
            extra_body=extra_body,
        )
        method = "PUT" if replace else "PATCH"
        return self._t.raw(method, f"/agentcc/provider-credentials/{cid}/", body=body, options=options)

    def delete(self, credential_id: str, *, options: RequestOptions | None = None) -> Any:
        cid = _seg(credential_id, "credential_id")
        return self._t.raw("DELETE", f"/agentcc/provider-credentials/{cid}/", options=options)

    def rotate(
        self,
        credential_id: str,
        *,
        credentials: Mapping[str, str],
        replace_credentials: bool = False,
        options: RequestOptions | None = None,
    ) -> Any:
        cid = _seg(credential_id, "credential_id")
        body: Dict[str, Any] = {
            "credentials": dict(credentials),
            "replace_credentials": bool(replace_credentials),
        }
        return self._t.raw("POST", f"/agentcc/provider-credentials/{cid}/rotate/", body=body, options=options)

    def test(self, credential_id: str, *, options: RequestOptions | None = None) -> Any:
        cid = _seg(credential_id, "credential_id")
        return self._t.raw("POST", f"/agentcc/provider-credentials/{cid}/test/", body={}, options=options)

    def fetch_models(
        self,
        *,
        provider_name: str | None = None,
        base_url: str | None = None,
        api_format: str | None = None,
        api_key: str | None = None,
        saved_models_only: bool | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        body = _compact(
            {
                "provider_name": provider_name,
                "base_url": base_url,
                "api_format": api_format,
                "api_key": api_key,
                "saved_models_only": saved_models_only,
            },
            extra_body,
        )
        return self._t.raw("POST", "/agentcc/provider-credentials/fetch_models/", body=body, options=options)


class GatewayAPIKeys(Resource):
    """`client.gateway.api_keys` — Gateway API keys (`/agentcc/api-keys/`)."""

    _t: SyncTransport

    def list(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return self._t.raw("GET", "/agentcc/api-keys/", query=_clean_query({}, extra_query), options=options)

    def get(self, key_id: str, *, options: RequestOptions | None = None) -> Any:
        kid = _seg(key_id, "key_id")
        return self._t.raw("GET", f"/agentcc/api-keys/{kid}/", options=options)

    def create(
        self,
        *,
        name: str,
        owner: str | None = None,
        project_id: str | None = None,
        allowed_models: Sequence[str] | None = None,
        allowed_providers: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        expires_at: str | None = None,
        log_content: str | None = None,
        rotates_key_id: str | None = None,
        revoke_rotated_key: bool | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        body = _api_key_create_body(
            name=name,
            owner=owner,
            project_id=project_id,
            allowed_models=allowed_models,
            allowed_providers=allowed_providers,
            metadata=metadata,
            expires_at=expires_at,
            log_content=log_content,
            rotates_key_id=rotates_key_id,
            revoke_rotated_key=revoke_rotated_key,
            extra_body=extra_body,
        )
        return self._t.raw("POST", "/agentcc/api-keys/", body=body, options=options)

    def update(
        self,
        key_id: str,
        *,
        name: str | None = None,
        owner: str | None = None,
        allowed_models: Sequence[str] | None = None,
        allowed_providers: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        expires_at: Any = _UNSET,
        log_content: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        kid = _seg(key_id, "key_id")
        body = _api_key_update_body(
            name=name,
            owner=owner,
            allowed_models=allowed_models,
            allowed_providers=allowed_providers,
            metadata=metadata,
            expires_at=expires_at,
            log_content=log_content,
            extra_body=extra_body,
        )
        return self._t.raw("PATCH", f"/agentcc/api-keys/{kid}/", body=body, options=options)

    def delete(self, key_id: str, *, options: RequestOptions | None = None) -> Any:
        kid = _seg(key_id, "key_id")
        return self._t.raw("DELETE", f"/agentcc/api-keys/{kid}/", options=options)

    def revoke(self, key_id: str, *, options: RequestOptions | None = None) -> Any:
        kid = _seg(key_id, "key_id")
        return self._t.raw("POST", f"/agentcc/api-keys/{kid}/revoke/", body={}, options=options)

    def sync(self, *, options: RequestOptions | None = None) -> Any:
        return self._t.raw("POST", "/agentcc/api-keys/sync/", body={}, options=options)


class GatewayMCP(Resource):
    """`client.gateway.mcp` — Gateway MCP registry, vault credentials, probe & connections."""

    _t: SyncTransport

    def list(
        self,
        *,
        page: int | None = None,
        limit: int | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return self._t.raw(
            "GET",
            "/agentcc/mcp-registry/",
            query=_clean_query({"page": page, "limit": limit}, extra_query),
            unwrap=None,
            options=options,
        )

    def get(self, entry_id: int | str, *, options: RequestOptions | None = None) -> Any:
        eid = _seg(entry_id, "entry_id")
        return self._t.raw("GET", f"/agentcc/mcp-registry/{eid}/", options=options)

    def create(
        self,
        *,
        name: str,
        version: str,
        description: str | None = None,
        remote_url: str | None = None,
        transport: str | None = None,
        review_status: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        body = _mcp_registry_body(
            name=name,
            version=version,
            description=description,
            remote_url=remote_url,
            transport=transport,
            review_status=review_status,
            extra_body=extra_body,
        )
        return self._t.raw("POST", "/agentcc/mcp-registry/", body=body, options=options)

    def update(
        self,
        entry_id: int | str,
        *,
        name: str | None = None,
        version: str | None = None,
        description: str | None = None,
        remote_url: str | None = None,
        transport: str | None = None,
        review_status: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        eid = _seg(entry_id, "entry_id")
        body = _mcp_registry_body(
            name=name,
            version=version,
            description=description,
            remote_url=remote_url,
            transport=transport,
            review_status=review_status,
            extra_body=extra_body,
        )
        return self._t.raw("PATCH", f"/agentcc/mcp-registry/{eid}/", body=body, options=options)

    def delete(self, entry_id: int | str, *, options: RequestOptions | None = None) -> Any:
        eid = _seg(entry_id, "entry_id")
        return self._t.raw("DELETE", f"/agentcc/mcp-registry/{eid}/", options=options)

    def list_credentials(
        self,
        *,
        server_id: str | None = None,
        page: int | None = None,
        limit: int | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return self._t.raw(
            "GET",
            "/agentcc/mcp/credentials/",
            query=_clean_query({"server_id": server_id, "page": page, "limit": limit}, extra_query),
            unwrap=None,
            options=options,
        )

    def get_credential(self, credential_id: str, *, options: RequestOptions | None = None) -> Any:
        cid = _seg(credential_id, "credential_id")
        return self._t.raw("GET", f"/agentcc/mcp/credentials/{cid}/", options=options)

    def create_credential(
        self,
        *,
        server_id: str,
        kind: str,
        value: str,
        header_name: str | None = None,
        placement: str | None = None,
        name: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        body = _mcp_credential_body(
            server_id=server_id,
            kind=kind,
            value=value,
            header_name=header_name,
            placement=placement,
            name=name,
            extra_body=extra_body,
        )
        return self._t.raw("POST", "/agentcc/mcp/credentials/", body=body, options=options)

    def rotate_credential(
        self,
        credential_id: str,
        *,
        value: str,
        header_name: str | None = None,
        placement: str | None = None,
        name: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        cid = _seg(credential_id, "credential_id")
        body = _mcp_credential_body(
            value=value,
            header_name=header_name,
            placement=placement,
            name=name,
            extra_body=extra_body,
        )
        return self._t.raw("POST", f"/agentcc/mcp/credentials/{cid}/rotate/", body=body, options=options)

    def delete_credential(self, credential_id: str, *, options: RequestOptions | None = None) -> Any:
        cid = _seg(credential_id, "credential_id")
        return self._t.raw("DELETE", f"/agentcc/mcp/credentials/{cid}/", options=options)

    def use_managed(self, server_id: str, *, options: RequestOptions | None = None) -> Any:
        sid = _seg(server_id, "server_id")
        return self._t.raw("POST", f"/agentcc/mcp/credentials/{sid}/use-managed/", body={}, options=options)

    def probe(self, body: Mapping[str, Any], *, options: RequestOptions | None = None) -> Any:
        return self._t.raw("POST", "/agentcc/mcp/probe/", body=dict(body), options=options)

    def list_connections(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return self._t.raw(
            "GET",
            "/agentcc/mcp/connect/",
            query=_clean_query({}, extra_query),
            options=options,
        )

    def disconnect(self, server_id: str, *, options: RequestOptions | None = None) -> Any:
        sid = _seg(server_id, "server_id")
        return self._t.raw("DELETE", f"/agentcc/mcp/connect/{sid}/", options=options)


class GatewayConnectors(Resource):
    """`client.gateway.connectors` — Gateway connector catalog & app connections (`/agentcc/connectors/`)."""

    _t: SyncTransport

    def list(
        self,
        *,
        category: str | None = None,
        q: str | None = None,
        kind: str | None = None,
        tier: str | None = None,
        connected: bool | str | None = None,
        page: int | None = None,
        limit: int | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return self._t.raw(
            "GET",
            "/agentcc/connectors/catalog/",
            query=_clean_query(
                {
                    "category": category,
                    "q": q,
                    "kind": kind,
                    "tier": tier,
                    "connected": _bool_query(connected),
                    "page": page,
                    "limit": limit,
                },
                extra_query,
            ),
            unwrap=None,
            options=options,
        )

    def get(self, app_id: str, *, options: RequestOptions | None = None) -> Any:
        aid = _seg(app_id, "app_id")
        return self._t.raw("GET", f"/agentcc/connectors/catalog/{aid}/", options=options)

    def add(
        self,
        app_id: str,
        *,
        provider: str | None = None,
        mode: str | None = None,
        url_variables: Mapping[str, str] | None = None,
        part_values: Mapping[str, str] | None = None,
        credential: Mapping[str, Any] | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        aid = _seg(app_id, "app_id")
        body = _connector_add_body(
            provider=provider,
            mode=mode,
            url_variables=url_variables,
            part_values=part_values,
            credential=credential,
            extra_body=extra_body,
        )
        return self._t.raw("POST", f"/agentcc/connectors/apps/{aid}/add/", body=body, options=options)

    def replace_credential(
        self,
        app_id: str,
        *,
        credential: Mapping[str, Any],
        part_values: Mapping[str, str] | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        aid = _seg(app_id, "app_id")
        body = _compact(
            {
                "credential": dict(credential),
                "part_values": dict(part_values) if part_values is not None else None,
            },
            extra_body,
        )
        return self._t.raw("PUT", f"/agentcc/connectors/apps/{aid}/add/", body=body, options=options)

    def remove(self, app_id: str, *, options: RequestOptions | None = None) -> Any:
        aid = _seg(app_id, "app_id")
        return self._t.raw("DELETE", f"/agentcc/connectors/apps/{aid}/add/", options=options)

    delete = remove

    def update_part_values(
        self,
        app_id: str,
        *,
        part_values: Mapping[str, str],
        options: RequestOptions | None = None,
    ) -> Any:
        aid = _seg(app_id, "app_id")
        return self._t.raw(
            "PUT",
            f"/agentcc/connectors/apps/{aid}/part-values/",
            body={"part_values": dict(part_values)},
            options=options,
        )

    def update_connection_scope(
        self,
        app_id: str,
        body: Mapping[str, Any],
        *,
        options: RequestOptions | None = None,
    ) -> Any:
        aid = _seg(app_id, "app_id")
        return self._t.raw(
            "PATCH",
            f"/agentcc/connectors/apps/{aid}/connection/",
            body=dict(body),
            options=options,
        )

    def router(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return self._t.raw(
            "GET",
            "/agentcc/connectors/router/",
            query=_clean_query({}, extra_query),
            options=options,
        )

    def parity_summary(self, *, options: RequestOptions | None = None) -> Any:
        return self._t.raw("GET", "/agentcc/connectors/parity-summary/", options=options)

    def list_virtual_bundles(self, *, options: RequestOptions | None = None) -> Any:
        return self._t.raw("GET", "/agentcc/connectors/virtual-bundles/", options=options)

    def create_virtual_bundle(
        self,
        body: Mapping[str, Any],
        *,
        options: RequestOptions | None = None,
    ) -> Any:
        return self._t.raw("POST", "/agentcc/connectors/virtual-bundles/", body=dict(body), options=options)


class GatewayAccountPools(Resource):
    """`client.gateway.account_pools` — Connected Accounts pools (`/agentcc/account-pools/`)."""

    _t: SyncTransport

    def list(
        self,
        *,
        scope: str | None = None,
        provider: str | None = None,
        status: str | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return self._t.raw(
            "GET",
            "/agentcc/account-pools/",
            query=_clean_query({"scope": scope, "provider": provider, "status": status}, extra_query),
            unwrap=None,
            options=options,
        )

    def create(self, body: Mapping[str, Any], *, options: RequestOptions | None = None) -> Any:
        return self._t.raw("POST", "/agentcc/account-pools/", body=dict(body), unwrap=None, options=options)

    def update(
        self,
        account_id: str,
        body: Mapping[str, Any],
        *,
        options: RequestOptions | None = None,
    ) -> Any:
        aid = _seg(account_id, "account_id")
        return self._t.raw("PATCH", f"/agentcc/account-pools/{aid}/", body=dict(body), unwrap=None, options=options)

    def delete(self, account_id: str, *, options: RequestOptions | None = None) -> Any:
        aid = _seg(account_id, "account_id")
        return self._t.raw("DELETE", f"/agentcc/account-pools/{aid}/", unwrap=None, options=options)

    def health(self, *, options: RequestOptions | None = None) -> Any:
        return self._t.raw("GET", "/agentcc/account-pools/health/", unwrap=None, options=options)

    def get_policy(self, *, options: RequestOptions | None = None) -> Any:
        return self._t.raw("GET", "/agentcc/account-pools/policy/", unwrap=None, options=options)

    def update_policy(self, body: Mapping[str, Any], *, options: RequestOptions | None = None) -> Any:
        return self._t.raw("POST", "/agentcc/account-pools/policy/", body=dict(body), unwrap=None, options=options)

    def test(self, body: Mapping[str, Any], *, options: RequestOptions | None = None) -> Any:
        return self._t.raw("POST", "/agentcc/account-pools/test/", body=dict(body), unwrap=None, options=options)

    def models(self, *, options: RequestOptions | None = None) -> Any:
        return self._t.raw("GET", "/agentcc/account-pools/models/", unwrap=None, options=options)

    def refresh_models(self, *, options: RequestOptions | None = None) -> Any:
        return self._t.raw("POST", "/agentcc/account-pools/models/refresh/", body={}, unwrap=None, options=options)

    def analytics(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return self._t.raw(
            "GET",
            "/agentcc/account-pools/analytics/",
            query=_clean_query({}, extra_query),
            unwrap=None,
            options=options,
        )

    def refresh_oauth(
        self,
        account_id: str,
        body: Mapping[str, Any] | None = None,
        *,
        options: RequestOptions | None = None,
    ) -> Any:
        aid = _seg(account_id, "account_id")
        return self._t.raw(
            "POST",
            f"/agentcc/account-pools/{aid}/oauth/refresh/",
            body=dict(body) if body is not None else {},
            unwrap=None,
            options=options,
        )


# ---------------------------------------------------------------------------
# Async gateway management resources
# ---------------------------------------------------------------------------


class AsyncGatewayProviders(Resource):
    """Async counterpart of `GatewayProviders`."""

    _t: AsyncTransport

    async def list(
        self,
        *,
        provider_name: str | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return await self._t.raw(
            "GET",
            "/agentcc/provider-credentials/",
            query=_clean_query({"provider_name": provider_name}, extra_query),
            options=options,
        )

    async def get(self, credential_id: str, *, options: RequestOptions | None = None) -> Any:
        cid = _seg(credential_id, "credential_id")
        return await self._t.raw("GET", f"/agentcc/provider-credentials/{cid}/", options=options)

    async def create(
        self,
        *,
        provider_name: str,
        credentials: Mapping[str, str],
        display_name: str | None = None,
        base_url: str | None = None,
        api_format: str | None = None,
        models_list: Sequence[str] | None = None,
        default_timeout_seconds: int | None = None,
        max_concurrent: int | None = None,
        conn_pool_size: int | None = None,
        extra_config: Mapping[str, Any] | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        body = _provider_create_body(
            provider_name=provider_name,
            credentials=credentials,
            display_name=display_name,
            base_url=base_url,
            api_format=api_format,
            models_list=models_list,
            default_timeout_seconds=default_timeout_seconds,
            max_concurrent=max_concurrent,
            conn_pool_size=conn_pool_size,
            extra_config=extra_config,
            extra_body=extra_body,
        )
        return await self._t.raw("POST", "/agentcc/provider-credentials/", body=body, options=options)

    async def update(
        self,
        credential_id: str,
        *,
        display_name: str | None = None,
        credentials: Mapping[str, str] | None = None,
        base_url: str | None = None,
        api_format: str | None = None,
        models_list: Sequence[str] | None = None,
        default_timeout_seconds: int | None = None,
        max_concurrent: int | None = None,
        conn_pool_size: int | None = None,
        extra_config: Mapping[str, Any] | None = None,
        is_active: bool | None = None,
        extra_body: Mapping[str, Any] | None = None,
        replace: bool = False,
        options: RequestOptions | None = None,
    ) -> Any:
        cid = _seg(credential_id, "credential_id")
        body = _provider_update_body(
            display_name=display_name,
            credentials=credentials,
            base_url=base_url,
            api_format=api_format,
            models_list=models_list,
            default_timeout_seconds=default_timeout_seconds,
            max_concurrent=max_concurrent,
            conn_pool_size=conn_pool_size,
            extra_config=extra_config,
            is_active=is_active,
            extra_body=extra_body,
        )
        method = "PUT" if replace else "PATCH"
        return await self._t.raw(method, f"/agentcc/provider-credentials/{cid}/", body=body, options=options)

    async def delete(self, credential_id: str, *, options: RequestOptions | None = None) -> Any:
        cid = _seg(credential_id, "credential_id")
        return await self._t.raw("DELETE", f"/agentcc/provider-credentials/{cid}/", options=options)

    async def rotate(
        self,
        credential_id: str,
        *,
        credentials: Mapping[str, str],
        replace_credentials: bool = False,
        options: RequestOptions | None = None,
    ) -> Any:
        cid = _seg(credential_id, "credential_id")
        body: Dict[str, Any] = {
            "credentials": dict(credentials),
            "replace_credentials": bool(replace_credentials),
        }
        return await self._t.raw("POST", f"/agentcc/provider-credentials/{cid}/rotate/", body=body, options=options)

    async def test(self, credential_id: str, *, options: RequestOptions | None = None) -> Any:
        cid = _seg(credential_id, "credential_id")
        return await self._t.raw("POST", f"/agentcc/provider-credentials/{cid}/test/", body={}, options=options)

    async def fetch_models(
        self,
        *,
        provider_name: str | None = None,
        base_url: str | None = None,
        api_format: str | None = None,
        api_key: str | None = None,
        saved_models_only: bool | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        body = _compact(
            {
                "provider_name": provider_name,
                "base_url": base_url,
                "api_format": api_format,
                "api_key": api_key,
                "saved_models_only": saved_models_only,
            },
            extra_body,
        )
        return await self._t.raw("POST", "/agentcc/provider-credentials/fetch_models/", body=body, options=options)


class AsyncGatewayAPIKeys(Resource):
    """Async counterpart of `GatewayAPIKeys`."""

    _t: AsyncTransport

    async def list(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return await self._t.raw("GET", "/agentcc/api-keys/", query=_clean_query({}, extra_query), options=options)

    async def get(self, key_id: str, *, options: RequestOptions | None = None) -> Any:
        kid = _seg(key_id, "key_id")
        return await self._t.raw("GET", f"/agentcc/api-keys/{kid}/", options=options)

    async def create(
        self,
        *,
        name: str,
        owner: str | None = None,
        project_id: str | None = None,
        allowed_models: Sequence[str] | None = None,
        allowed_providers: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        expires_at: str | None = None,
        log_content: str | None = None,
        rotates_key_id: str | None = None,
        revoke_rotated_key: bool | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        body = _api_key_create_body(
            name=name,
            owner=owner,
            project_id=project_id,
            allowed_models=allowed_models,
            allowed_providers=allowed_providers,
            metadata=metadata,
            expires_at=expires_at,
            log_content=log_content,
            rotates_key_id=rotates_key_id,
            revoke_rotated_key=revoke_rotated_key,
            extra_body=extra_body,
        )
        return await self._t.raw("POST", "/agentcc/api-keys/", body=body, options=options)

    async def update(
        self,
        key_id: str,
        *,
        name: str | None = None,
        owner: str | None = None,
        allowed_models: Sequence[str] | None = None,
        allowed_providers: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        expires_at: Any = _UNSET,
        log_content: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        kid = _seg(key_id, "key_id")
        body = _api_key_update_body(
            name=name,
            owner=owner,
            allowed_models=allowed_models,
            allowed_providers=allowed_providers,
            metadata=metadata,
            expires_at=expires_at,
            log_content=log_content,
            extra_body=extra_body,
        )
        return await self._t.raw("PATCH", f"/agentcc/api-keys/{kid}/", body=body, options=options)

    async def delete(self, key_id: str, *, options: RequestOptions | None = None) -> Any:
        kid = _seg(key_id, "key_id")
        return await self._t.raw("DELETE", f"/agentcc/api-keys/{kid}/", options=options)

    async def revoke(self, key_id: str, *, options: RequestOptions | None = None) -> Any:
        kid = _seg(key_id, "key_id")
        return await self._t.raw("POST", f"/agentcc/api-keys/{kid}/revoke/", body={}, options=options)

    async def sync(self, *, options: RequestOptions | None = None) -> Any:
        return await self._t.raw("POST", "/agentcc/api-keys/sync/", body={}, options=options)


class AsyncGatewayMCP(Resource):
    """Async counterpart of `GatewayMCP`."""

    _t: AsyncTransport

    async def list(
        self,
        *,
        page: int | None = None,
        limit: int | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return await self._t.raw(
            "GET",
            "/agentcc/mcp-registry/",
            query=_clean_query({"page": page, "limit": limit}, extra_query),
            unwrap=None,
            options=options,
        )

    async def get(self, entry_id: int | str, *, options: RequestOptions | None = None) -> Any:
        eid = _seg(entry_id, "entry_id")
        return await self._t.raw("GET", f"/agentcc/mcp-registry/{eid}/", options=options)

    async def create(
        self,
        *,
        name: str,
        version: str,
        description: str | None = None,
        remote_url: str | None = None,
        transport: str | None = None,
        review_status: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        body = _mcp_registry_body(
            name=name,
            version=version,
            description=description,
            remote_url=remote_url,
            transport=transport,
            review_status=review_status,
            extra_body=extra_body,
        )
        return await self._t.raw("POST", "/agentcc/mcp-registry/", body=body, options=options)

    async def update(
        self,
        entry_id: int | str,
        *,
        name: str | None = None,
        version: str | None = None,
        description: str | None = None,
        remote_url: str | None = None,
        transport: str | None = None,
        review_status: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        eid = _seg(entry_id, "entry_id")
        body = _mcp_registry_body(
            name=name,
            version=version,
            description=description,
            remote_url=remote_url,
            transport=transport,
            review_status=review_status,
            extra_body=extra_body,
        )
        return await self._t.raw("PATCH", f"/agentcc/mcp-registry/{eid}/", body=body, options=options)

    async def delete(self, entry_id: int | str, *, options: RequestOptions | None = None) -> Any:
        eid = _seg(entry_id, "entry_id")
        return await self._t.raw("DELETE", f"/agentcc/mcp-registry/{eid}/", options=options)

    async def list_credentials(
        self,
        *,
        server_id: str | None = None,
        page: int | None = None,
        limit: int | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return await self._t.raw(
            "GET",
            "/agentcc/mcp/credentials/",
            query=_clean_query({"server_id": server_id, "page": page, "limit": limit}, extra_query),
            unwrap=None,
            options=options,
        )

    async def get_credential(self, credential_id: str, *, options: RequestOptions | None = None) -> Any:
        cid = _seg(credential_id, "credential_id")
        return await self._t.raw("GET", f"/agentcc/mcp/credentials/{cid}/", options=options)

    async def create_credential(
        self,
        *,
        server_id: str,
        kind: str,
        value: str,
        header_name: str | None = None,
        placement: str | None = None,
        name: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        body = _mcp_credential_body(
            server_id=server_id,
            kind=kind,
            value=value,
            header_name=header_name,
            placement=placement,
            name=name,
            extra_body=extra_body,
        )
        return await self._t.raw("POST", "/agentcc/mcp/credentials/", body=body, options=options)

    async def rotate_credential(
        self,
        credential_id: str,
        *,
        value: str,
        header_name: str | None = None,
        placement: str | None = None,
        name: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        cid = _seg(credential_id, "credential_id")
        body = _mcp_credential_body(
            value=value,
            header_name=header_name,
            placement=placement,
            name=name,
            extra_body=extra_body,
        )
        return await self._t.raw("POST", f"/agentcc/mcp/credentials/{cid}/rotate/", body=body, options=options)

    async def delete_credential(self, credential_id: str, *, options: RequestOptions | None = None) -> Any:
        cid = _seg(credential_id, "credential_id")
        return await self._t.raw("DELETE", f"/agentcc/mcp/credentials/{cid}/", options=options)

    async def use_managed(self, server_id: str, *, options: RequestOptions | None = None) -> Any:
        sid = _seg(server_id, "server_id")
        return await self._t.raw("POST", f"/agentcc/mcp/credentials/{sid}/use-managed/", body={}, options=options)

    async def probe(self, body: Mapping[str, Any], *, options: RequestOptions | None = None) -> Any:
        return await self._t.raw("POST", "/agentcc/mcp/probe/", body=dict(body), options=options)

    async def list_connections(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return await self._t.raw(
            "GET",
            "/agentcc/mcp/connect/",
            query=_clean_query({}, extra_query),
            options=options,
        )

    async def disconnect(self, server_id: str, *, options: RequestOptions | None = None) -> Any:
        sid = _seg(server_id, "server_id")
        return await self._t.raw("DELETE", f"/agentcc/mcp/connect/{sid}/", options=options)


class AsyncGatewayConnectors(Resource):
    """Async counterpart of `GatewayConnectors`."""

    _t: AsyncTransport

    async def list(
        self,
        *,
        category: str | None = None,
        q: str | None = None,
        kind: str | None = None,
        tier: str | None = None,
        connected: bool | str | None = None,
        page: int | None = None,
        limit: int | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return await self._t.raw(
            "GET",
            "/agentcc/connectors/catalog/",
            query=_clean_query(
                {
                    "category": category,
                    "q": q,
                    "kind": kind,
                    "tier": tier,
                    "connected": _bool_query(connected),
                    "page": page,
                    "limit": limit,
                },
                extra_query,
            ),
            unwrap=None,
            options=options,
        )

    async def get(self, app_id: str, *, options: RequestOptions | None = None) -> Any:
        aid = _seg(app_id, "app_id")
        return await self._t.raw("GET", f"/agentcc/connectors/catalog/{aid}/", options=options)

    async def add(
        self,
        app_id: str,
        *,
        provider: str | None = None,
        mode: str | None = None,
        url_variables: Mapping[str, str] | None = None,
        part_values: Mapping[str, str] | None = None,
        credential: Mapping[str, Any] | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        aid = _seg(app_id, "app_id")
        body = _connector_add_body(
            provider=provider,
            mode=mode,
            url_variables=url_variables,
            part_values=part_values,
            credential=credential,
            extra_body=extra_body,
        )
        return await self._t.raw("POST", f"/agentcc/connectors/apps/{aid}/add/", body=body, options=options)

    async def replace_credential(
        self,
        app_id: str,
        *,
        credential: Mapping[str, Any],
        part_values: Mapping[str, str] | None = None,
        extra_body: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        aid = _seg(app_id, "app_id")
        body = _compact(
            {
                "credential": dict(credential),
                "part_values": dict(part_values) if part_values is not None else None,
            },
            extra_body,
        )
        return await self._t.raw("PUT", f"/agentcc/connectors/apps/{aid}/add/", body=body, options=options)

    async def remove(self, app_id: str, *, options: RequestOptions | None = None) -> Any:
        aid = _seg(app_id, "app_id")
        return await self._t.raw("DELETE", f"/agentcc/connectors/apps/{aid}/add/", options=options)

    delete = remove

    async def update_part_values(
        self,
        app_id: str,
        *,
        part_values: Mapping[str, str],
        options: RequestOptions | None = None,
    ) -> Any:
        aid = _seg(app_id, "app_id")
        return await self._t.raw(
            "PUT",
            f"/agentcc/connectors/apps/{aid}/part-values/",
            body={"part_values": dict(part_values)},
            options=options,
        )

    async def update_connection_scope(
        self,
        app_id: str,
        body: Mapping[str, Any],
        *,
        options: RequestOptions | None = None,
    ) -> Any:
        aid = _seg(app_id, "app_id")
        return await self._t.raw(
            "PATCH",
            f"/agentcc/connectors/apps/{aid}/connection/",
            body=dict(body),
            options=options,
        )

    async def router(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return await self._t.raw(
            "GET",
            "/agentcc/connectors/router/",
            query=_clean_query({}, extra_query),
            options=options,
        )

    async def parity_summary(self, *, options: RequestOptions | None = None) -> Any:
        return await self._t.raw("GET", "/agentcc/connectors/parity-summary/", options=options)

    async def list_virtual_bundles(self, *, options: RequestOptions | None = None) -> Any:
        return await self._t.raw("GET", "/agentcc/connectors/virtual-bundles/", options=options)

    async def create_virtual_bundle(
        self,
        body: Mapping[str, Any],
        *,
        options: RequestOptions | None = None,
    ) -> Any:
        return await self._t.raw("POST", "/agentcc/connectors/virtual-bundles/", body=dict(body), options=options)


class AsyncGatewayAccountPools(Resource):
    """Async counterpart of `GatewayAccountPools`."""

    _t: AsyncTransport

    async def list(
        self,
        *,
        scope: str | None = None,
        provider: str | None = None,
        status: str | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return await self._t.raw(
            "GET",
            "/agentcc/account-pools/",
            query=_clean_query({"scope": scope, "provider": provider, "status": status}, extra_query),
            unwrap=None,
            options=options,
        )

    async def create(self, body: Mapping[str, Any], *, options: RequestOptions | None = None) -> Any:
        return await self._t.raw("POST", "/agentcc/account-pools/", body=dict(body), unwrap=None, options=options)

    async def update(
        self,
        account_id: str,
        body: Mapping[str, Any],
        *,
        options: RequestOptions | None = None,
    ) -> Any:
        aid = _seg(account_id, "account_id")
        return await self._t.raw("PATCH", f"/agentcc/account-pools/{aid}/", body=dict(body), unwrap=None, options=options)

    async def delete(self, account_id: str, *, options: RequestOptions | None = None) -> Any:
        aid = _seg(account_id, "account_id")
        return await self._t.raw("DELETE", f"/agentcc/account-pools/{aid}/", unwrap=None, options=options)

    async def health(self, *, options: RequestOptions | None = None) -> Any:
        return await self._t.raw("GET", "/agentcc/account-pools/health/", unwrap=None, options=options)

    async def get_policy(self, *, options: RequestOptions | None = None) -> Any:
        return await self._t.raw("GET", "/agentcc/account-pools/policy/", unwrap=None, options=options)

    async def update_policy(self, body: Mapping[str, Any], *, options: RequestOptions | None = None) -> Any:
        return await self._t.raw("POST", "/agentcc/account-pools/policy/", body=dict(body), unwrap=None, options=options)

    async def test(self, body: Mapping[str, Any], *, options: RequestOptions | None = None) -> Any:
        return await self._t.raw("POST", "/agentcc/account-pools/test/", body=dict(body), unwrap=None, options=options)

    async def models(self, *, options: RequestOptions | None = None) -> Any:
        return await self._t.raw("GET", "/agentcc/account-pools/models/", unwrap=None, options=options)

    async def refresh_models(self, *, options: RequestOptions | None = None) -> Any:
        return await self._t.raw("POST", "/agentcc/account-pools/models/refresh/", body={}, unwrap=None, options=options)

    async def analytics(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Any:
        return await self._t.raw(
            "GET",
            "/agentcc/account-pools/analytics/",
            query=_clean_query({}, extra_query),
            unwrap=None,
            options=options,
        )

    async def refresh_oauth(
        self,
        account_id: str,
        body: Mapping[str, Any] | None = None,
        *,
        options: RequestOptions | None = None,
    ) -> Any:
        aid = _seg(account_id, "account_id")
        return await self._t.raw(
            "POST",
            f"/agentcc/account-pools/{aid}/oauth/refresh/",
            body=dict(body) if body is not None else {},
            unwrap=None,
            options=options,
        )


# ---------------------------------------------------------------------------
# Top-level Gateway / AsyncGateway resources
# ---------------------------------------------------------------------------


class Gateway(GatewayResource):
    """`client.gateway`: generated gateway methods plus provider, key, MCP, connector, and account pool CRUD."""

    providers: GatewayProviders
    api_keys: GatewayAPIKeys
    mcp: GatewayMCP
    connectors: GatewayConnectors
    account_pools: GatewayAccountPools

    _children: Dict[str, type] = {
        **GatewayResource._children,
        "providers": GatewayProviders,
        "api_keys": GatewayAPIKeys,
        "mcp": GatewayMCP,
        "connectors": GatewayConnectors,
        "account_pools": GatewayAccountPools,
    }

    @default_property
    def keys(self) -> GatewayAPIKeys:
        """Alias for `client.gateway.api_keys`."""
        return self.api_keys

    @default_property
    def mcp_registry(self) -> GatewayMCP:
        """Alias for `client.gateway.mcp`."""
        return self.mcp


class AsyncGateway(AsyncGatewayResource):
    """`client.gateway` for `AsyncClient`: the same methods as `Gateway`, awaited."""

    providers: AsyncGatewayProviders
    api_keys: AsyncGatewayAPIKeys
    mcp: AsyncGatewayMCP
    connectors: AsyncGatewayConnectors
    account_pools: AsyncGatewayAccountPools

    _children: Dict[str, type] = {
        **AsyncGatewayResource._children,
        "providers": AsyncGatewayProviders,
        "api_keys": AsyncGatewayAPIKeys,
        "mcp": AsyncGatewayMCP,
        "connectors": AsyncGatewayConnectors,
        "account_pools": AsyncGatewayAccountPools,
    }

    @default_property
    def keys(self) -> AsyncGatewayAPIKeys:
        """Alias for `client.gateway.api_keys`."""
        return self.api_keys

    @default_property
    def mcp_registry(self) -> AsyncGatewayMCP:
        """Alias for `client.gateway.mcp`."""
        return self.mcp


__all__ = [
    "AsyncGateway",
    "AsyncGatewayAPIKeys",
    "AsyncGatewayAccountPools",
    "AsyncGatewayConnectors",
    "AsyncGatewayMCP",
    "AsyncGatewayProviders",
    "Gateway",
    "GatewayAPIKeys",
    "GatewayAccountPools",
    "GatewayConnectors",
    "GatewayMCP",
    "GatewayProviders",
]
