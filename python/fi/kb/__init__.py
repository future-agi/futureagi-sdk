from typing import TYPE_CHECKING

from fi._lazy import lazy_names

if TYPE_CHECKING:
    from fi.kb import client as client
    from fi.kb import types as types
    from fi.kb.client import KnowledgeBase
    from fi.kb.types import KnowledgeBaseConfig
else:
    __getattr__, __dir__ = lazy_names(
        __name__,
        {
            "fi.kb.client": ["KnowledgeBase"],
            "fi.kb.types": ["KnowledgeBaseConfig"],
        },
    )

__all__ = ["KnowledgeBaseConfig", "KnowledgeBase"]
