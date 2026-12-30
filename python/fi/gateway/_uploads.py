"""The file a caller passes to an upload."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager

from fi.gateway._base_client import RequestOptions

logger = logging.getLogger("agentcc")


@contextmanager
def open_upload(options: RequestOptions) -> Iterator[None]:
    """Hold the ``file`` of ``options`` open for one call when it is a path object.

    Text is the content to upload, never a path to read. Text that is the path of a file is uploaded too, with a
    warning that does not repeat it.
    """
    file = (options.files or {}).get("file")
    if isinstance(file, str) and os.path.isfile(file):
        logger.warning(
            "fi.gateway: the text given as file for %s is the path of an existing file. The text itself is uploaded, "
            "not that file. To upload the file, pass pathlib.Path(...) or open(..., 'rb'). To upload this text "
            "without a warning, pass it as bytes.",
            options.url,
        )
    if not isinstance(file, os.PathLike):
        yield
        return
    with open(file, "rb") as content:
        options.files = {"file": content}
        yield
