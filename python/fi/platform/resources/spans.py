"""Hand-written additions to `client.spans`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
regeneration. The generated methods live in `fi.platform.resources.base`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Dict, List

from ...utils._lists import as_list
from .._transport import RequestOptions
from .base import AsyncSpansResource, SpansResource

INGEST_PATH = "/tracer/observation-span/create_otel_span/"


def _batch(spans: Any) -> List[Any]:
    """The spans to send. An empty text or mapping has always been an empty batch, not one span."""
    if isinstance(spans, (str, bytes, Mapping)) and not spans:
        return []
    return as_list(spans)


class Spans(SpansResource):
    """`client.spans`: every generated `spans.*` method, plus `ingest()`."""

    def ingest(self, spans: List[Dict[str, Any]], *, options: RequestOptions | None = None) -> Dict[str, Any]:
        """Send spans straight to the tracer (`{"ids": [...]}`), without the traceAI exporter.

        POST /tracer/observation-span/create_otel_span/

        Hand-written: the endpoint takes a JSON *array*, which the catalog cannot express.
        Send one span for a brand-new project first; the backend creates the project from
        parallel threads, so a first batch of several spans can race on its unique constraint.
        """
        return self._t.raw("POST", INGEST_PATH, body=_batch(spans), options=options)


class AsyncSpans(AsyncSpansResource):
    """`client.spans` for `AsyncClient`: the same methods as `Spans`, awaited."""

    async def ingest(self, spans: List[Dict[str, Any]], *, options: RequestOptions | None = None) -> Dict[str, Any]:
        """See `Spans.ingest`."""
        return await self._t.raw("POST", INGEST_PATH, body=_batch(spans), options=options)
