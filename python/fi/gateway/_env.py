"""Where the gateway client reads its settings from.

The gateway authenticates with its own virtual keys (``sk-agentcc-*``), so it has
its own variables; the ``AGENTCC_*`` names still work for existing agentcc users.
"""

from __future__ import annotations

import os


def env_api_key() -> str:
    return os.environ.get("FI_GATEWAY_API_KEY") or os.environ.get("AGENTCC_API_KEY") or ""


def env_base_url() -> str:
    return os.environ.get("FI_GATEWAY_URL") or os.environ.get("AGENTCC_BASE_URL") or ""


def clean_base_url(url: str) -> str:
    """Resources add ``/v1/...`` themselves, so an OpenAI-style ``.../v1`` base URL
    (the control plane and the agentcc README both show one) would call ``/v1/v1/...``.

    Surrounding whitespace is removed, and so is a query string or fragment (from the first ``?``
    or ``#``): the resource path is appended to the base URL, so it would land after them. Then
    trailing slashes and one trailing ``/v1`` are removed; any other path is kept
    (``https://h/proxy/v1`` -> ``https://h/proxy``). The match is case-sensitive, like the
    gateway's routes, so ``/V1`` is kept."""
    url = (url or "").strip()
    for mark in ("?", "#"):
        url = url.partition(mark)[0]
    url = url.rstrip("/")
    return url[: -len("/v1")] if url.endswith("/v1") else url


DEFAULT_GATEWAY_URL = "https://gateway.futureagi.com"


def openai_base_url() -> str:
    """The gateway URL for an OpenAI-compatible SDK, which does not add ``/v1`` itself:
    ``FI_GATEWAY_URL``, else ``AGENTCC_BASE_URL``, else the hosted gateway, ending in exactly one ``/v1``.

    The agentcc clients (``AgentCC``, ``Gateway``) remove that ``/v1`` again, so this value works for both."""
    return f"{clean_base_url(env_base_url() or DEFAULT_GATEWAY_URL)}/v1"
