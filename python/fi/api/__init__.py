from typing import TYPE_CHECKING

from fi._lazy import lazy_names

if TYPE_CHECKING:
    from fi.api import auth as auth
    from fi.api import types as types
    from fi.api.auth import APIKeyAuth
else:
    __getattr__, __dir__ = lazy_names(
        __name__,
        {"fi.api.auth": ["APIKeyAuth"], "fi.api.types": []},
    )

__all__ = ["APIKeyAuth"]
