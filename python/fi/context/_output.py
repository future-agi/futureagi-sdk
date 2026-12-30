"""How the context commands print their answer and write a plan file."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def print_json(value: object) -> None:
    """Print one JSON document, with escapes when the console cannot show a letter."""
    text = json.dumps(value, ensure_ascii=False)
    try:
        text.encode(sys.stdout.encoding or "utf-8")
    except UnicodeEncodeError:
        text = json.dumps(value)
    print(text)


def write_private_json(path: Path, value: object) -> None:
    """Write a plan that only its owner can read, from its first byte. A symbolic link is not followed."""
    if path.is_symlink():
        raise ValueError("The --out path is a symbolic link; name the file itself")
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        # A file that was there before keeps its mode when it is opened, and its content until it is truncated.
        os.chmod(stream.fileno() if os.chmod in os.supports_fd else path, 0o600)
        stream.truncate(0)
        stream.write(json.dumps(value))
