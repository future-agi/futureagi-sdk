"""Hand-written additions to `client.dashboards`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here
survive regeneration. The generated methods live in `fi.platform.resources.base`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Dict, List, TypedDict
from urllib.parse import quote

from .._transport import RequestOptions
from .base import AsyncDashboardsResource, DashboardsResource

DASHBOARD_EXPORT_SCHEMA_VERSION = 1


class DashboardWidgetExport(TypedDict, total=False):
    name: str
    description: str
    position: int
    width: int
    height: int
    query_config: Dict[str, Any]
    chart_config: Dict[str, Any]


class DashboardExportBody(TypedDict, total=False):
    name: str
    description: str
    widgets: List[DashboardWidgetExport]


class DashboardExportPayload(TypedDict, total=False):
    schema_version: int
    exported_at: str
    dashboard: DashboardExportBody


def _require_dashboard_id(dashboard_id: str) -> str:
    text = str(dashboard_id).strip()
    if not text:
        raise ValueError("dashboard_id is required")
    return quote(text, safe="")


def _validate_import_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("payload must be a mapping")
    version = payload.get("schema_version")
    if isinstance(version, bool) or version != DASHBOARD_EXPORT_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported schema_version: {version!r}. "
            f"Supported version: {DASHBOARD_EXPORT_SCHEMA_VERSION}."
        )
    dashboard = payload.get("dashboard")
    if not isinstance(dashboard, Mapping):
        raise ValueError("payload['dashboard'] must be a mapping")
    return dict(payload)


class Dashboards(DashboardsResource):
    """`client.dashboards`: generated methods plus hand-written helpers."""

    def export_dashboard(
        self,
        dashboard_id: str,
        *,
        options: RequestOptions | None = None,
    ) -> DashboardExportPayload:
        """Export a dashboard and its active widgets as a versioned JSON payload."""
        encoded_id = _require_dashboard_id(dashboard_id)
        return self._t.raw(
            "GET",
            f"/tracer/dashboard/{encoded_id}/export/",
            unwrap="result",
            options=options,
        )

    def import_dashboard(
        self,
        payload: Mapping[str, Any],
        *,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Import a versioned dashboard JSON payload into the active workspace."""
        body = _validate_import_payload(payload)
        return self._t.raw(
            "POST",
            "/tracer/dashboard/import/",
            body=body,
            unwrap="result",
            options=options,
        )


class AsyncDashboards(AsyncDashboardsResource):
    """`client.dashboards` for `AsyncClient`: the same methods, awaited."""

    async def export_dashboard(
        self,
        dashboard_id: str,
        *,
        options: RequestOptions | None = None,
    ) -> DashboardExportPayload:
        """Export a dashboard and its active widgets as a versioned JSON payload."""
        encoded_id = _require_dashboard_id(dashboard_id)
        return await self._t.raw(
            "GET",
            f"/tracer/dashboard/{encoded_id}/export/",
            unwrap="result",
            options=options,
        )

    async def import_dashboard(
        self,
        payload: Mapping[str, Any],
        *,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Import a versioned dashboard JSON payload into the active workspace."""
        body = _validate_import_payload(payload)
        return await self._t.raw(
            "POST",
            "/tracer/dashboard/import/",
            body=body,
            unwrap="result",
            options=options,
        )
