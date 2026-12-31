"""Audio response types."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class Transcription(BaseModel):
    text: str  # The whole answer, with its times, when response_format is "text", "srt" or "vtt"
    model_config = ConfigDict(extra="allow")


class Translation(BaseModel):
    text: str  # As for Transcription
    model_config = ConfigDict(extra="allow")
