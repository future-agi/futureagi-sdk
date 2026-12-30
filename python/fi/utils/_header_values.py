"""Keys as header values: white space at the ends is removed, and an error about one never shows it."""

from __future__ import annotations

from typing import Any


def trimmed(key: Any) -> Any:
    """``key`` without the white space around it, such as the line break at the end of a file it was read from. A key
    of white space alone is kept, and refused when a request is sent."""
    return key.strip() or key if isinstance(key, str) else key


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
