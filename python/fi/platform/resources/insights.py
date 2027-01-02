"""Hand-written read-only resource for `client.insights`.

Wraps the platform Insights read endpoints under `/tracer/insights/`:
- `list_configs(project_id)` -> `GET /tracer/insights/configs/?project_id=...`
- `get_config(config_id)` -> `GET /tracer/insights/configs/{config_id}/`
- `list_runs(config_id)` -> returns `runs` from `GET /tracer/insights/configs/{config_id}/`
- `get_run(run_id)` -> `GET /tracer/insights/runs/{run_id}/`
- `list_run_units(run_id, ...)` -> `GET /tracer/insights/runs/{run_id}/units/`
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Dict, List
from urllib.parse import quote

from .._resource import Resource
from .._transport import AsyncTransport, RequestOptions, SyncTransport


def _require_id(value: str, label: str) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError(f"{label} is required")
    return text


def _seg(value: str, label: str) -> str:
    return quote(_require_id(value, label), safe="")


def _clean_query(
    values: Mapping[str, Any],
    extra: Mapping[str, Any] | None = None,
) -> Dict[str, Any] | None:
    out: Dict[str, Any] = {k: v for k, v in values.items() if v is not None}
    if extra:
        out.update(extra)
    return out or None


def _units_query(
    *,
    category_id: str | None = None,
    sub_category_id: str | None = None,
    unit_ids: str | Sequence[str] | None = None,
    offset: int | None = None,
    limit: int | None = None,
    include_content: bool | None = None,
    extra_query: Mapping[str, Any] | None = None,
) -> Dict[str, Any] | None:
    formatted_unit_ids: str | None
    if unit_ids is None:
        formatted_unit_ids = None
    elif isinstance(unit_ids, str):
        formatted_unit_ids = unit_ids
    else:
        formatted_unit_ids = ",".join(s for u in unit_ids if (s := str(u).strip()))
    formatted_include_content: str | None = None
    if include_content is not None:
        formatted_include_content = "true" if include_content else "false"
    return _clean_query(
        {
            "category_id": category_id,
            "sub_category_id": sub_category_id,
            "unit_ids": formatted_unit_ids,
            "offset": offset,
            "limit": limit,
            "include_content": formatted_include_content,
        },
        extra_query,
    )


class Insights(Resource):
    """Read-only `client.insights` resource for saved Insights configs, runs, and units."""

    _t: SyncTransport

    def list_configs(
        self,
        project_id: str,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """List saved Insights report configs for a project, newest first."""
        query = _clean_query({"project_id": _require_id(project_id, "project_id")}, extra_query)
        return self._t.raw("GET", "/tracer/insights/configs/", query=query, unwrap="result", options=options)

    def get_config(
        self,
        config_id: str,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Fetch one saved Insights report config with its latest runs."""
        return self._t.raw(
            "GET",
            f"/tracer/insights/configs/{_seg(config_id, 'config_id')}/",
            query=dict(extra_query) if extra_query else None,
            unwrap="result",
            options=options,
        )

    def list_runs(
        self,
        config_id: str,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> List[Dict[str, Any]]:
        """Return the latest runs recorded under a saved Insights report config."""
        config = self.get_config(config_id, extra_query=extra_query, options=options)
        if isinstance(config, Mapping):
            runs = config.get("runs")
            if isinstance(runs, list):
                return list(runs)
        return []

    def get_run(
        self,
        run_id: str,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Fetch one Insights run's status, progress, and full report."""
        return self._t.raw(
            "GET",
            f"/tracer/insights/runs/{_seg(run_id, 'run_id')}/",
            query=dict(extra_query) if extra_query else None,
            unwrap="result",
            options=options,
        )

    def list_run_units(
        self,
        run_id: str,
        *,
        category_id: str | None = None,
        sub_category_id: str | None = None,
        unit_ids: str | Sequence[str] | None = None,
        offset: int | None = None,
        limit: int | None = None,
        include_content: bool | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """List analysed units for an Insights run, optionally filtered by category or unit IDs."""
        query = _units_query(
            category_id=category_id,
            sub_category_id=sub_category_id,
            unit_ids=unit_ids,
            offset=offset,
            limit=limit,
            include_content=include_content,
            extra_query=extra_query,
        )
        return self._t.raw(
            "GET",
            f"/tracer/insights/runs/{_seg(run_id, 'run_id')}/units/",
            query=query,
            unwrap="result",
            options=options,
        )


class AsyncInsights(Resource):
    """Async read-only `client.insights` resource for saved Insights configs, runs, and units."""

    _t: AsyncTransport

    async def list_configs(
        self,
        project_id: str,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """List saved Insights report configs for a project, newest first."""
        query = _clean_query({"project_id": _require_id(project_id, "project_id")}, extra_query)
        return await self._t.raw("GET", "/tracer/insights/configs/", query=query, unwrap="result", options=options)

    async def get_config(
        self,
        config_id: str,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Fetch one saved Insights report config with its latest runs."""
        return await self._t.raw(
            "GET",
            f"/tracer/insights/configs/{_seg(config_id, 'config_id')}/",
            query=dict(extra_query) if extra_query else None,
            unwrap="result",
            options=options,
        )

    async def list_runs(
        self,
        config_id: str,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> List[Dict[str, Any]]:
        """Return the latest runs recorded under a saved Insights report config."""
        config = await self.get_config(config_id, extra_query=extra_query, options=options)
        if isinstance(config, Mapping):
            runs = config.get("runs")
            if isinstance(runs, list):
                return list(runs)
        return []

    async def get_run(
        self,
        run_id: str,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Fetch one Insights run's status, progress, and full report."""
        return await self._t.raw(
            "GET",
            f"/tracer/insights/runs/{_seg(run_id, 'run_id')}/",
            query=dict(extra_query) if extra_query else None,
            unwrap="result",
            options=options,
        )

    async def list_run_units(
        self,
        run_id: str,
        *,
        category_id: str | None = None,
        sub_category_id: str | None = None,
        unit_ids: str | Sequence[str] | None = None,
        offset: int | None = None,
        limit: int | None = None,
        include_content: bool | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """List analysed units for an Insights run, optionally filtered by category or unit IDs."""
        query = _units_query(
            category_id=category_id,
            sub_category_id=sub_category_id,
            unit_ids=unit_ids,
            offset=offset,
            limit=limit,
            include_content=include_content,
            extra_query=extra_query,
        )
        return await self._t.raw(
            "GET",
            f"/tracer/insights/runs/{_seg(run_id, 'run_id')}/units/",
            query=query,
            unwrap="result",
            options=options,
        )
