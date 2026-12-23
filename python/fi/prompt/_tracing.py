"""Optional OpenTelemetry context propagation for Prompt templates.

Importing this module never imports OpenTelemetry. When OpenTelemetry is not
installed or not loaded, all helpers act as safe no-ops.
"""

from __future__ import annotations

import functools
import inspect
import json
import sys
from collections.abc import Mapping
from typing import Any, Optional

GEN_AI_PROMPT_TEMPLATE_NAME = "gen_ai.prompt.template.name"
GEN_AI_PROMPT_TEMPLATE_VERSION = "gen_ai.prompt.template.version"
GEN_AI_PROMPT_TEMPLATE_LABEL = "gen_ai.prompt.template.label"
GEN_AI_PROMPT_TEMPLATE_VARIABLES = "gen_ai.prompt.template.variables"


def _resolve_label(template: Any, label: Optional[str]) -> Optional[str]:
    if isinstance(label, str) and label.strip():
        return label.strip()
    metadata = getattr(template, "metadata", None)
    if isinstance(metadata, Mapping):
        meta_label = metadata.get("label")
        if isinstance(meta_label, str) and meta_label.strip():
            return meta_label.strip()
    return None


def prompt_trace_attributes(
    template: Any,
    *,
    label: Optional[str] = None,
    variables: Optional[Mapping[str, Any]] = None,
) -> dict[str, str]:
    """Build OTel prompt-template attributes matching fi-instrumentation keys."""
    if template is None:
        return {}
    attrs: dict[str, str] = {}
    name = getattr(template, "name", None)
    if isinstance(name, str) and name.strip():
        attrs[GEN_AI_PROMPT_TEMPLATE_NAME] = name.strip()
    version = getattr(template, "version", None)
    if version is not None and str(version).strip():
        attrs[GEN_AI_PROMPT_TEMPLATE_VERSION] = str(version).strip()
    resolved_label = _resolve_label(template, label)
    if resolved_label:
        attrs[GEN_AI_PROMPT_TEMPLATE_LABEL] = resolved_label
    if variables:
        try:
            attrs[GEN_AI_PROMPT_TEMPLATE_VARIABLES] = json.dumps(
                dict(variables), sort_keys=True, default=str
            )
        except TypeError:
            try:
                attrs[GEN_AI_PROMPT_TEMPLATE_VARIABLES] = json.dumps(
                    dict(variables), default=str
                )
            except (TypeError, ValueError):
                pass
        except ValueError:
            pass
    return attrs


def stamp_current_span(
    template: Any,
    *,
    label: Optional[str] = None,
    variables: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Attach prompt-template attributes to the active recording OTel span if loaded."""
    otel_trace = sys.modules.get("opentelemetry.trace")
    if otel_trace is None:
        return False
    try:
        span = otel_trace.get_current_span()
        if span is None or not span.is_recording():
            return False
        attrs = prompt_trace_attributes(template, label=label, variables=variables)
        if not attrs:
            return False
        for key, value in attrs.items():
            span.set_attribute(key, value)
        return True
    except Exception:
        return False


def _load_otel_context() -> Any:
    cached = sys.modules.get("opentelemetry.context")
    if cached is not None:
        return cached
    try:
        import opentelemetry.context as otel_context  # type: ignore[import-not-found]
    except ImportError:
        return None
    return otel_context


class PromptTraceContext:
    """Scoped OTel context manager and decorator binding a Prompt's version metadata.

    Propagates ``gen_ai.prompt.template.*`` values through ``opentelemetry.context``
    without leaking across calls, and degrades to a no-op when OpenTelemetry is
    unavailable.
    """

    def __init__(
        self,
        prompt: Any,
        *,
        variables: Optional[Mapping[str, Any]] = None,
        label: Optional[str] = None,
    ) -> None:
        self._prompt = prompt
        self._variables = dict(variables) if variables else None
        self._label = label
        self._token: Any = None
        self._otel_context: Any = None

    def _effective_label(self) -> Optional[str]:
        if self._label is not None:
            return self._label
        return getattr(self._prompt, "_resolved_label", None)

    def __enter__(self) -> Any:
        self._token = None
        self._otel_context = None
        otel_context = _load_otel_context()
        if otel_context is None:
            return self._prompt
        try:
            template = getattr(self._prompt, "template", None)
            attrs = prompt_trace_attributes(
                template,
                label=self._effective_label(),
                variables=self._variables,
            )
            if not attrs:
                return self._prompt
            ctx = otel_context.get_current()
            for key, value in attrs.items():
                ctx = otel_context.set_value(key, value, ctx)
            self._token = otel_context.attach(ctx)
            self._otel_context = otel_context
        except Exception:
            self._token = None
            self._otel_context = None
        return self._prompt

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        token = self._token
        otel_context = self._otel_context
        self._token = None
        self._otel_context = None
        if token is not None and otel_context is not None:
            try:
                otel_context.detach(token)
            except Exception:
                pass
        return False

    async def __aenter__(self) -> Any:
        return self.__enter__()

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        return self.__exit__(exc_type, exc_val, exc_tb)

    def __call__(self, func: Any) -> Any:
        def _fresh() -> PromptTraceContext:
            return PromptTraceContext(
                self._prompt,
                variables=self._variables,
                label=self._label,
            )

        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def _async_wrapper(*args: Any, **kwargs: Any) -> Any:
                async with _fresh():
                    return await func(*args, **kwargs)

            return _async_wrapper

        @functools.wraps(func)
        def _sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            with _fresh():
                return func(*args, **kwargs)

        return _sync_wrapper
