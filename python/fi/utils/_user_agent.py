"""User-Agent helpers for hand-written platform SDK modules.

Kept in a ``futureagi``-only utility module (outside ``fi.api.auth``, which
``agent-learning-kit`` also ships in the shared ``fi`` namespace) so mixed
installations never fail with ``ImportError`` or missing ``fi.__version__``.
"""

from importlib import metadata as _metadata
from typing import Dict, Optional


def merge_headers(
    base: Dict[str, str],
    override: Optional[Dict[str, str]],
) -> Dict[str, str]:
    """Merge ``override`` on top of ``base`` with case-insensitive key replacement."""
    if not override:
        return dict(base)
    override_lower = {k.lower() for k in override}
    merged = {k: v for k, v in base.items() if k.lower() not in override_lower}
    merged.update(override)
    return merged


def _sdk_version() -> str:
    """Resolve the ``futureagi`` package version safely under mixed ``fi`` installs."""
    try:
        import fi

        version = getattr(fi, "__version__", None)
        if isinstance(version, str) and version:
            return version
    except Exception:
        pass
    try:
        return _metadata.version("futureagi")
    except Exception:
        return "unknown"


def handwritten_user_agent() -> str:
    """User-Agent token sent by the hand-written platform SDK modules."""
    return f"futureagi-python-handwritten/{_sdk_version()}"
