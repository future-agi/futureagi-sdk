"""The file a caller passes to an upload."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

from fi.gateway._base_client import RequestOptions


@contextmanager
def open_upload(options: RequestOptions) -> Iterator[None]:
    """Hold the ``file`` of ``options`` open for one call when it is a path object.

    Text is the content to upload, never a path to read, so text that is the path of a file is refused.
    """
    file = (options.files or {}).get("file")
    if isinstance(file, str) and os.path.isfile(file):
        raise ValueError(
            f"file={file!r} is the path of a file, but text is uploaded as the content itself. "
            "To upload the file, pass pathlib.Path(...) or open(..., 'rb'). To upload this text, pass it as bytes."
        )
    if not isinstance(file, os.PathLike):
        yield
        return
    with open(file, "rb") as content:
        options.files = {"file": content}
        yield
