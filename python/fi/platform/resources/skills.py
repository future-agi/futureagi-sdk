"""Hand-written additions to `client.skills`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
regeneration. The generated methods live in `fi.platform.resources.base`.

    class Datasets(DatasetsResource):
        def get_by_name(self, name: str):
            ...                                     # compose generated methods, or
            return self._t.raw("GET", "/some/path/")  # call an endpoint the catalog lacks
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, List

from .._transport import NOT_GIVEN, NotGiven, RequestOptions
from .base import AsyncSkillsResource, SkillsResource


def _release_packet_payload(packet: Any) -> Any:
    """Convert a preview packet to the JSON shape expected by submit.

    ``preview_release_request`` returns generated Pydantic models.  Passing one directly
    to httpx's JSON encoder fails, and ``model_dump()`` without aliases emits ``schema_``
    instead of the wire field ``schema``.  Keep plain dictionaries supported while
    normalising nested mappings and the Pydantic alias.
    """
    dump = getattr(packet, "model_dump", None)
    if callable(dump):
        packet = dump(mode="json", by_alias=True)

    def normalize(value: Any) -> Any:
        if isinstance(value, Mapping):
            normalized = {}
            for key, item in value.items():
                # Prefer an explicit wire alias when a caller supplied both
                # spellings, and never emit the Python-only ``schema_`` key.
                if key == "schema_":
                    if "schema" in value:
                        continue
                    key = "schema"
                normalized[key] = normalize(item)
            return normalized
        if isinstance(value, list):
            return [normalize(item) for item in value]
        if isinstance(value, tuple):
            return [normalize(item) for item in value]
        return value

    return normalize(packet)


class Skills(SkillsResource):
    """`client.skills`: every generated `skills.*` method, plus the hand-written additions in this module."""

    def submit_release_request(
        self,
        packet: Any,
        *,
        expected_fingerprint: str,
        recipient_ids: List[str],
        request_id: str | None | NotGiven = NOT_GIVEN,
        revision: int | None | NotGiven = NOT_GIVEN,
        idempotency_key: str | None = None,
        extra_query: dict[str, Any] | None = None,
        extra_body: dict[str, Any] | None = None,
        options: RequestOptions | None = None,
    ):
        return super().submit_release_request(
            packet=_release_packet_payload(packet),
            expected_fingerprint=expected_fingerprint,
            recipient_ids=recipient_ids,
            request_id=request_id,
            revision=revision,
            idempotency_key=idempotency_key,
            extra_query=extra_query,
            extra_body=extra_body,
            options=options,
        )


class AsyncSkills(AsyncSkillsResource):
    """`client.skills` for `AsyncClient`: the same methods as `Skills`, awaited."""

    async def submit_release_request(
        self,
        packet: Any,
        *,
        expected_fingerprint: str,
        recipient_ids: List[str],
        request_id: str | None | NotGiven = NOT_GIVEN,
        revision: int | None | NotGiven = NOT_GIVEN,
        idempotency_key: str | None = None,
        extra_query: dict[str, Any] | None = None,
        extra_body: dict[str, Any] | None = None,
        options: RequestOptions | None = None,
    ):
        return await super().submit_release_request(
            packet=_release_packet_payload(packet),
            expected_fingerprint=expected_fingerprint,
            recipient_ids=recipient_ids,
            request_id=request_id,
            revision=revision,
            idempotency_key=idempotency_key,
            extra_query=extra_query,
            extra_body=extra_body,
            options=options,
        )
