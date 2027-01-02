"""Hand-written additions to `client.projects`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
regeneration. The generated methods live in `fi.platform.resources.base`.
"""

from __future__ import annotations

import math
from typing import Any, Dict

from .._transport import RequestOptions
from .base import AsyncProjectsResource, ProjectsResource


def _require_project_id(project_id: str) -> str:
    text = str(project_id).strip()
    if not text:
        raise ValueError("project_id is required")
    return text


def _validate_sampling_rate(sampling_rate: float) -> float:
    if isinstance(sampling_rate, bool) or not isinstance(sampling_rate, (int, float)):
        raise ValueError("sampling_rate must be a finite number between 0.0 and 1.0")
    rate = float(sampling_rate)
    if not math.isfinite(rate) or rate < 0.0 or rate > 1.0:
        raise ValueError("sampling_rate must be a finite number between 0.0 and 1.0")
    return rate


def _build_sampling_body(
    project_id: str,
    project_name: str,
    sampling_rate: float,
    sampling_contact_attribute: str | None = None,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "project_id": project_id,
        "name": project_name,
        "sampling_rate": sampling_rate,
    }
    if sampling_contact_attribute is not None:
        body["sampling_contact_attribute"] = sampling_contact_attribute
    return body


class Projects(ProjectsResource):
    """`client.projects`: every generated `projects.*` method, plus the hand-written additions in this module."""

    def get_sampling_rate(
        self,
        project_id: str,
        *,
        options: RequestOptions | None = None,
    ) -> float:
        """Return the current trace scan sampling rate (0.0 to 1.0) for a project."""
        pid = _require_project_id(project_id)
        project = self.get(pid, options=options)
        rate = getattr(project, "sampling_rate", None)
        return float(rate) if rate is not None else 0.0

    def set_sampling_rate(
        self,
        project_id: str,
        sampling_rate: float,
        *,
        name: str | None = None,
        sampling_contact_attribute: str | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Update a project's trace scan sampling rate (0.0 to 1.0).

        When ``name`` is omitted, fetches the project first so its existing name is preserved.
        """
        pid = _require_project_id(project_id)
        rate = _validate_sampling_rate(sampling_rate)
        resolved_name = name.strip() if isinstance(name, str) else ""
        if not resolved_name:
            project = self.get(pid, options=options)
            resolved_name = str(getattr(project, "name", "") or "").strip()
            if not resolved_name:
                raise ValueError("project name could not be resolved; pass name explicitly")
        body = _build_sampling_body(pid, resolved_name, rate, sampling_contact_attribute)
        return self._t.raw(
            "POST",
            "/tracer/project/update_project_name/",
            body=body,
            unwrap="result",
            options=options,
        )


class AsyncProjects(AsyncProjectsResource):
    """`client.projects` for `AsyncClient`: the same methods as `Projects`, awaited."""

    async def get_sampling_rate(
        self,
        project_id: str,
        *,
        options: RequestOptions | None = None,
    ) -> float:
        """Return the current trace scan sampling rate (0.0 to 1.0) for a project."""
        pid = _require_project_id(project_id)
        project = await self.get(pid, options=options)
        rate = getattr(project, "sampling_rate", None)
        return float(rate) if rate is not None else 0.0

    async def set_sampling_rate(
        self,
        project_id: str,
        sampling_rate: float,
        *,
        name: str | None = None,
        sampling_contact_attribute: str | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Update a project's trace scan sampling rate (0.0 to 1.0).

        When ``name`` is omitted, fetches the project first so its existing name is preserved.
        """
        pid = _require_project_id(project_id)
        rate = _validate_sampling_rate(sampling_rate)
        resolved_name = name.strip() if isinstance(name, str) else ""
        if not resolved_name:
            project = await self.get(pid, options=options)
            resolved_name = str(getattr(project, "name", "") or "").strip()
            if not resolved_name:
                raise ValueError("project name could not be resolved; pass name explicitly")
        body = _build_sampling_body(pid, resolved_name, rate, sampling_contact_attribute)
        return await self._t.raw(
            "POST",
            "/tracer/project/update_project_name/",
            body=body,
            unwrap="result",
            options=options,
        )
