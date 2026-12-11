"""Hand-written additions to `client.integrations`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
regeneration. The generated methods live in `fi.platform.resources.base`.

    class Datasets(DatasetsResource):
        def get_by_name(self, name: str):
            ...                                     # compose generated methods, or
            return self._t.raw("GET", "/some/path/")  # call an endpoint the catalog lacks
"""

from __future__ import annotations

from .base import AsyncIntegrationsResource, IntegrationsResource


class Integrations(IntegrationsResource):
    """`client.integrations`: every generated `integrations.*` method, plus the hand-written additions in this module."""


class AsyncIntegrations(AsyncIntegrationsResource):
    """`client.integrations` for `AsyncClient`: the same methods as `Integrations`, awaited."""
