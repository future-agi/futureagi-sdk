"""Rerank response types."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator


class RerankResult(BaseModel):
    model_config = ConfigDict(extra="allow")

    index: int
    relevance_score: float
    document: str | None = None  # Only present if return_documents=True

    @field_validator("document", mode="before")
    @classmethod
    def _document_text(cls, value: Any) -> Any:
        """The gateway answers ``{"text": ...}`` for a document that was sent as text."""
        return value["text"] if isinstance(value, dict) and "text" in value else value


class RerankResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str | None = None
    results: list[RerankResult] = []
    model: str | None = None
    usage: dict | None = None  # Some providers return token usage
