"""How the context commands print their answer and write a plan file."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path


def print_json(value: object) -> None:
    """Print one JSON document, with escapes when the console cannot show a letter."""
    text = json.dumps(value, ensure_ascii=False)
    try:
        # Standard output is None when it is closed, and a program's own writer need not have an encoding.
        text.encode(getattr(sys.stdout, "encoding", None) or "utf-8")
    except UnicodeEncodeError:
        text = json.dumps(value)
    except LookupError:
        pass  # an encoding that Python does not know: the writer gets the text as it is
    print(text)


def write_private_json(path: Path, value: object) -> None:
    """Write a plan that only its owner can read, from its first byte."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        # A pipe or a terminal, such as /dev/stdout, has no mode of ours to set and nothing to cut off.
        if stat.S_ISREG(os.fstat(fd).st_mode):
            # A file that was there before keeps its mode when it is opened, and its content until it is truncated.
            os.chmod(fd if os.chmod in os.supports_fd else path, 0o600)
            stream.truncate(0)
        stream.write(json.dumps(value))
