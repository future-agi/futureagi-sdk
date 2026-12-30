"""Text for the error about a header value that cannot be sent, without the value: it can be a key."""

from __future__ import annotations

from typing import Any


def unusable_header_text(exc: Exception, headers: Any) -> str | None:
    """What to say instead of ``exc``, in which ``requests``, ``http.client`` or ``h11`` quotes the header value it
    refused, or ``None`` when ``exc`` is about something else."""
    if "header value" not in str(exc):
        return None
    names = []
    for name, value in headers.items():
        text = value.decode("latin-1") if isinstance(value, bytes) else str(value)
        if text != text.strip() or any(ord(char) < 32 and char != "\t" for char in text):
            names.append(str(name))
    if not names:
        return None
    return (
        f"The value of {', '.join(names)} cannot be sent in a header: it starts or ends with a space, or contains a "
        "line break or another control character."
    )
