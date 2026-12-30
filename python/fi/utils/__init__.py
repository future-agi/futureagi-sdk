__version__ = "0.0.1"

import importlib
from typing import TYPE_CHECKING, Any, List

if TYPE_CHECKING:
    from . import constants as constants
    from . import errors as errors
    from . import executor as executor
    from . import logging as logging
    from . import routes as routes
    from . import types as types
    from . import utils as utils

_LAZY_SUBMODULES = frozenset(
    {"_http_guard", "constants", "errors", "executor", "logging", "routes", "types", "utils"}
)


def __getattr__(name: str) -> Any:
    if name in _LAZY_SUBMODULES:
        return importlib.import_module(f"{__name__}.{name}")
    raise AttributeError(f"module 'fi.utils' has no attribute {name!r}")


def __dir__() -> List[str]:
    return sorted(set(globals()) | _LAZY_SUBMODULES)


__all__ = [
    "constants",
    "errors",
    "executor",
    "logging",
    "routes",
    "types",
    "utils",
]
