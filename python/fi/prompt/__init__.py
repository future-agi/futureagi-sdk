from typing import TYPE_CHECKING

from fi._lazy import lazy_names

if TYPE_CHECKING:
    from fi.prompt import _tracing as _tracing
    from fi.prompt import cache as cache
    from fi.prompt import client as client
    from fi.prompt import label_management as label_management
    from fi.prompt import types as types
    from fi.prompt._tracing import PromptTraceContext
    from fi.prompt.client import Prompt, PromptFallbackSelector
    from fi.prompt.types import (
        AssistantMessage,
        MessageBase,
        ModelConfig,
        PromptTemplate,
        SystemMessage,
        UserMessage,
    )
else:
    __getattr__, __dir__ = lazy_names(
        __name__,
        {
            "fi.prompt._tracing": ["PromptTraceContext"],
            "fi.prompt.cache": [],
            "fi.prompt.client": ["Prompt", "PromptFallbackSelector"],
            "fi.prompt.label_management": [],
            "fi.prompt.types": [
                "AssistantMessage",
                "MessageBase",
                "ModelConfig",
                "PromptTemplate",
                "SystemMessage",
                "UserMessage",
            ],
        },
    )

__all__ = [
    "AssistantMessage",
    "MessageBase",
    "ModelConfig",
    "Prompt",
    "PromptFallbackSelector",
    "PromptTemplate",
    "PromptTraceContext",
    "SystemMessage",
    "UserMessage",
]
