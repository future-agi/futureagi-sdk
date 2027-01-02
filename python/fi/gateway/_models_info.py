"""Model information database -- pricing, context windows, capabilities."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ModelInfo:
    """Metadata about an LLM model."""

    max_tokens: int
    max_output_tokens: int | None = None
    input_cost_per_token: float = 0.0  # USD
    output_cost_per_token: float = 0.0  # USD
    supports_vision: bool = False
    supports_function_calling: bool = False
    supports_json_mode: bool = False


def _model(context: int, output: int | None, usd_in: float, usd_out: float, features: str = "") -> ModelInfo:
    """A table row. The prices are USD per million tokens; `features` holds any of vision, tools and json."""
    return ModelInfo(
        max_tokens=context,
        max_output_tokens=output,
        input_cost_per_token=float(f"{usd_in}e-6"),
        output_cost_per_token=float(f"{usd_out}e-6"),
        supports_vision="vision" in features,
        supports_function_calling="tools" in features,
        supports_json_mode="json" in features,
    )


# Limits, prices and features as in the model catalogue the AgentCC gateway ships, of 30 Dec 2026
# (agentcc-gateway/internal/modeldb): the entry of the model's own vendor ("mistral/..."), else the one
# without a vendor. Not from there:
# - Llama, which the catalogue lists per hosting provider only, and the retired Gemini 1.5;
# - the window of claude-sonnet-4, whose 1,000,000 tokens need a beta header;
# - the 8192 output tokens of gpt-4, and that o1-mini takes no images: OpenAI's model pages say so;
# - tools for o1-preview, gpt-4-32k and gpt-3.5-turbo-16k, which the catalogue leaves open: their dated versions
#   have function calling. Another feature it leaves open is off here;
# - json for models with JSON mode but without response schemas (gpt-4-turbo, gpt-3.5-turbo from 1106 on,
#   the first gpt-4o and its audio previews), which the catalogue does not say.
MODEL_INFO: dict[str, ModelInfo] = {
    # OpenAI
    "gpt-4.1": _model(1047576, 32768, 2, 8, "vision tools json"),
    "gpt-4.1-mini": _model(1047576, 32768, 0.4, 1.6, "vision tools json"),
    "gpt-4.1-nano": _model(1047576, 32768, 0.1, 0.4, "vision tools json"),
    "gpt-4.5-preview": _model(128000, 16384, 75, 150, "vision tools json"),
    "gpt-4o": _model(128000, 16384, 2.5, 10, "vision tools json"),
    "gpt-4o-2024-05-13": _model(128000, 4096, 5, 15, "vision tools json"),
    "gpt-4o-audio-preview": _model(128000, 16384, 2.5, 10, "tools json"),
    "gpt-4o-realtime-preview": _model(128000, 4096, 5, 20, "tools"),
    "gpt-4o-search-preview": _model(128000, 16384, 2.5, 10, "vision tools json"),
    "gpt-4o-transcribe": _model(16000, 2000, 2.5, 10),
    "gpt-4o-mini": _model(128000, 16384, 0.15, 0.6, "vision tools json"),
    "gpt-4o-mini-audio-preview": _model(128000, 16384, 0.15, 0.6, "tools json"),
    "gpt-4o-mini-realtime-preview": _model(128000, 4096, 0.6, 2.4, "tools"),
    "gpt-4o-mini-search-preview": _model(128000, 16384, 0.15, 0.6, "vision tools json"),
    "gpt-4o-mini-transcribe": _model(16000, 2000, 1.25, 5),
    "gpt-4-turbo": _model(128000, 4096, 10, 30, "vision tools json"),
    "gpt-4-turbo-preview": _model(128000, 4096, 10, 30, "tools json"),
    "gpt-4-1106-preview": _model(128000, 4096, 10, 30, "tools json"),
    "gpt-4-0125-preview": _model(128000, 4096, 10, 30, "tools json"),
    "gpt-4-vision-preview": _model(128000, 4096, 10, 30, "vision"),
    "gpt-4-1106-vision-preview": _model(128000, 4096, 10, 30, "vision"),
    "gpt-4": _model(8192, 8192, 30, 60, "tools"),
    "gpt-4-0314": _model(8192, 8192, 30, 60),
    "gpt-4-32k": _model(32768, 4096, 60, 120, "tools"),
    "gpt-3.5-turbo": _model(16385, 4096, 0.5, 1.5, "tools json"),
    "gpt-3.5-turbo-1106": _model(16385, 4096, 1, 2, "tools json"),
    "gpt-3.5-turbo-0613": _model(4097, 4096, 1.5, 2, "tools"),
    "gpt-3.5-turbo-0301": _model(4097, 4096, 1.5, 2),
    "gpt-3.5-turbo-16k": _model(16385, 4096, 3, 4, "tools"),
    "gpt-3.5-turbo-instruct": _model(8192, 4096, 1.5, 2),
    "o1": _model(200000, 100000, 15, 60, "vision tools json"),
    "o1-pro": _model(200000, 100000, 150, 600, "vision tools json"),
    "o1-preview": _model(128000, 32768, 15, 60, "vision tools"),
    "o1-mini": _model(128000, 65536, 1.1, 4.4),
    "o1-mini-2024-09-12": _model(128000, 65536, 3, 12),
    "o3-mini": _model(200000, 100000, 1.1, 4.4, "tools json"),
    # OpenAI Embeddings
    "text-embedding-3-small": _model(8191, None, 0.02, 0),
    "text-embedding-3-large": _model(8191, None, 0.13, 0),
    "text-embedding-ada-002": _model(8191, None, 0.1, 0),
    # Anthropic
    "claude-sonnet-4-20250514": _model(200000, 64000, 3, 15, "vision tools json"),
    "claude-3-5-sonnet-20241022": _model(200000, 8192, 3, 15, "vision tools json"),
    "claude-3-5-haiku-20241022": _model(200000, 8192, 0.8, 4, "vision tools json"),
    "claude-3-opus-20240229": _model(200000, 4096, 15, 75, "vision tools json"),
    "claude-3-haiku-20240307": _model(200000, 4096, 0.25, 1.25, "vision tools json"),
    # Google
    "gemini-2.0-flash": _model(1048576, 8192, 0.1, 0.4, "vision tools json"),
    "gemini-2.0-flash-lite": _model(1048576, 8192, 0.075, 0.3, "vision tools json"),
    "gemini-2.0-flash-exp": _model(1048576, 8192, 0.15, 0.6, "vision tools json"),
    "gemini-2.0-flash-live-preview-04-09": _model(1048576, 65535, 0.5, 2, "vision tools json"),
    "gemini-2.0-flash-preview-image-generation": _model(1048576, 8192, 0.1, 0.4, "vision tools json"),
    "gemini-1.5-pro": _model(2097152, 8192, 1.25, 5, "vision tools json"),
    "gemini-1.5-flash": _model(1048576, 8192, 0.075, 0.3, "vision tools json"),
    # Meta
    "llama-3.1-70b": _model(128000, 4096, 0.88, 0.88, "tools"),
    "llama-3.1-8b": _model(128000, 4096, 0.18, 0.18),
    # Mistral
    "mistral-large-latest": _model(262144, 262144, 0.7, 2.1, "vision tools json"),
    "mistral-small-latest": _model(262144, 262144, 0.15, 0.6, "vision tools json"),
}
_SHIPPED = dict(MODEL_INFO)

# What follows a name of the table when it is another model: more of the version number ("gpt-4" in "gpt-4.2",
# "o1" in "o11"; "gpt-4.0" is still "gpt-4"), or a kind of output with its own price. A digit after a letter
# ("gpt-4o2") or after a date is the caller's own.
_ANOTHER_MODEL = re.compile(r"(?<!\d\d)(?<=\d)(?!\.0(?!\d))\.?\d|.*-(tts|image-generation)\b")

# Released names that callers may have continued with letters of their own ("gpt-4omni", "gemini-1.5-prod"): they
# keep their numbers. After any other name such letters make another word: "o1-prod" is "o1", not "o1-pro".
_LETTERS_MAY_FOLLOW = frozenset({
    "gpt-4o", "gpt-4o-mini", "gpt-4-turbo", "gpt-3.5-turbo", "o1-mini", "o3-mini",
    "text-embedding-3-small", "text-embedding-3-large", "gemini-2.0-flash", "gemini-1.5-pro", "gemini-1.5-flash",
    "llama-3.1-70b", "llama-3.1-8b", "mistral-large-latest", "mistral-small-latest",
})

model_alias_map: dict[str, str] = {}
"""Map short names to full model names. E.g. ``{"gpt4": "gpt-4o"}``"""

# --- Required environment variables ---

# Each setting has two names; the clients read either (see `_env.py`).
_REQUIRED_ENV_VARS = [("FI_GATEWAY_API_KEY", "AGENTCC_API_KEY"), ("FI_GATEWAY_URL", "AGENTCC_BASE_URL")]


def _is_named_after(model: str, known: str) -> bool:
    if not model.startswith(known):
        return False
    if MODEL_INFO[known] is not _SHIPPED.get(known):  # registered by the caller
        return True
    letters_follow = known[-1].isalpha() and model[len(known) :][:1].isalpha()
    if letters_follow and known not in _LETTERS_MAY_FOLLOW:
        return False
    return not _ANOTHER_MODEL.match(model, len(known))


def get_model_info(model: str) -> ModelInfo | None:
    """Look up model info by name.

    Resolution order:

    1. Exact match in ``MODEL_INFO``.
    2. Alias lookup via ``model_alias_map``, then steps 1 and 3 for the name it gives. An alias to a name that
       is not known (``"azure/gpt-4o-eu"``) changes nothing: step 3 follows for ``model`` itself.
    3. The longest known name that ``model`` starts with: a dated version (``"gpt-4o-2024-08-06"`` ->
       ``"gpt-4o"``) or your own name for a deployment (``"gpt-4o-prod"``). Letters that go on with its last
       word make another name: ``"o1-pro-eu"`` is ``"o1-pro"``, ``"o1-prod"`` is ``"o1"``. Only a few older
       names, such as ``"gpt-4o"`` and ``"gemini-1.5-pro"``, also match then (``"gpt-4omni"``).

    Another version number (``"gpt-4.2"`` for ``"gpt-4"``) and a speech or image model
    (``"gpt-4o-mini-tts"``) do not match in step 3 and give ``None``, unless you registered the shorter name.
    """
    if model in MODEL_INFO:
        return MODEL_INFO[model]

    longest_first = sorted(MODEL_INFO, key=len, reverse=True)
    for name in (model_alias_map.get(model), model):
        for known in longest_first:
            if name is not None and _is_named_after(name, known):
                return MODEL_INFO[known]
    return None


def get_valid_models() -> list[str]:
    """Return all known model names from the model info database."""
    return list(MODEL_INFO.keys())


def register_model(model_name: str, model_info: ModelInfo | Mapping[str, Any]) -> None:
    """Register or update a model in the info database.

    Args:
        model_name: The model identifier (e.g. ``"my-custom-model"``).
        model_info: A :class:`ModelInfo`, or a dict of its fields (``{"max_tokens": 32000}``).
    """
    MODEL_INFO[model_name] = model_info if isinstance(model_info, ModelInfo) else ModelInfo(**model_info)


def supports_vision(model: str) -> bool:
    """Check if *model* supports vision/image inputs."""
    info = get_model_info(model)
    return info.supports_vision if info else False


def supports_function_calling(model: str) -> bool:
    """Check if *model* supports function/tool calling."""
    info = get_model_info(model)
    return info.supports_function_calling if info else False


def supports_json_mode(model: str) -> bool:
    """Check if *model* supports JSON mode / structured output."""
    info = get_model_info(model)
    return info.supports_json_mode if info else False


def supports_response_schema(model: str) -> bool:
    """Alias for :func:`supports_json_mode`."""
    return supports_json_mode(model)


def validate_environment() -> dict[str, Any]:
    """Check that the gateway key and address are set: ``FI_GATEWAY_API_KEY`` or ``AGENTCC_API_KEY``, and
    ``FI_GATEWAY_URL`` or ``AGENTCC_BASE_URL``. (``Gateway()`` needs no address for the hosted gateway.)

    Returns:
        A dict with:
            - ``keys_set``: list of these names that are set.
            - ``keys_missing``: the ``AGENTCC_*`` name of each setting that has neither.
            - ``ready``: ``True`` if both settings are there.
    """
    keys_set: list[str] = []
    keys_missing: list[str] = []

    for names in _REQUIRED_ENV_VARS:
        found = [name for name in names if os.environ.get(name)]
        keys_set.extend(found)
        if not found:
            keys_missing.append(names[1])

    return {
        "keys_set": keys_set,
        "keys_missing": keys_missing,
        "ready": len(keys_missing) == 0,
    }
