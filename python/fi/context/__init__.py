"""Verified immutable context consumption; installation/runtime are separate steps."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from .snapshot import (
    FileMetadata,
    ResolutionExpiredError,
    ResolutionLease,
    SnapshotIdentity,
    SnapshotIntegrityError,
    SnapshotManifest,
    VerifiedSnapshot,
)

if TYPE_CHECKING:
    from . import client as client
    from . import source as source
    from .client import AsyncContextClient as AsyncContextClient
    from .client import AsyncContextSnapshot as AsyncContextSnapshot
    from .client import ContextClient as ContextClient
    from .client import ContextSnapshot as ContextSnapshot

_CLIENT_EXPORTS = frozenset(
    {
        "AsyncContextClient",
        "AsyncContextSnapshot",
        "ContextClient",
        "ContextSnapshot",
    }
)
_LAZY_SUBMODULES = frozenset({"_receipt", "client", "source"})


def __getattr__(name: str) -> Any:
    if name in _LAZY_SUBMODULES:
        return importlib.import_module(f"{__name__}.{name}")
    if name in _CLIENT_EXPORTS:
        from . import client

        value = getattr(client, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module 'fi.context' has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _LAZY_SUBMODULES | set(__all__))


__all__ = [
    "AsyncContextClient",
    "AsyncContextSnapshot",
    "ContextClient",
    "ContextSnapshot",
    "FileMetadata",
    "ResolutionExpiredError",
    "ResolutionLease",
    "SnapshotIdentity",
    "SnapshotIntegrityError",
    "SnapshotManifest",
    "VerifiedSnapshot",
]
