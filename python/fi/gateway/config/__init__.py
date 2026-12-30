"""Gateway configuration builders — routing, fallback, retry, cache, guardrails.

This module re-exports all configuration classes from ``agentcc._gateway_config``
and provides backward-compatible Pydantic-based wrappers for the older
``config/`` submodule API.

The canonical implementation lives in ``_gateway_config.py`` (pure dataclasses).
The Pydantic models in ``config/caching.py``, ``config/routing.py``, etc. are
kept for backward compatibility but new code should use the dataclass versions.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator
from typing_extensions import Literal

# Re-export the dataclass-based config classes as the primary API
from fi.gateway._gateway_config import (
    CacheConfig as DataclassCacheConfig,
    ConditionalRoutingConfig,
    FallbackConfig,
    FallbackTarget,
    GatewayConfig as DataclassGatewayConfig,
    GuardrailCheck,
    GuardrailConfig as DataclassGuardrailConfig,
    LoadBalanceConfig,
    LoadBalanceTarget,
    RetryConfig as DataclassRetryConfig,
    RoutingCondition,
    TimeoutConfig,
    TrafficMirrorConfig,
    create_headers,
)

# ---------------------------------------------------------------------------
# Pydantic wrappers (backward compat with config/ submodule API)
# ---------------------------------------------------------------------------


class Target(BaseModel):
    """A single routing target (provider + optional model)."""

    provider: str
    model: str | None = None
    weight: float | None = None
    virtual_key: str | None = Field(default=None, repr=False)


class LoadBalanceStrategy(BaseModel):
    """Load-balance strategy across multiple targets."""

    mode: Literal["round-robin", "weighted", "least-latency", "cost-optimized"]
    targets: list[Target]

    @field_validator("targets")
    @classmethod
    def _min_one_target(cls, v: list[Target]) -> list[Target]:
        if len(v) < 1:
            msg = "At least one target is required"
            raise ValueError(msg)
        return v

    def model_post_init(self, __context: object) -> None:
        """Validate that weighted mode targets have weights summing to ~1.0."""
        if self.mode == "weighted":
            for t in self.targets:
                if t.weight is None:
                    msg = "All targets must have 'weight' set when mode is 'weighted'"
                    raise ValueError(msg)
            total = sum(t.weight for t in self.targets if t.weight is not None)
            if abs(total - 1.0) > 0.01:
                msg = f"Weights must sum to 1.0 (±0.01), got {total}"
                raise ValueError(msg)


class FallbackStrategy(BaseModel):
    """Ordered list of fallback targets, for chat completions."""

    targets: list[Target] = Field(min_length=1)
    on_status_codes: list[int] = Field(default=[429, 500, 502, 503, 504])


class RetryConfig(BaseModel):
    """How the gateway retries a failed chat completion; see ``RetryConfig`` in ``_gateway_config.py``. The
    gateway retries up to 4 times: a higher ``max_retries`` is sent as 4, with a warning. The client's own
    ``max_retries`` repeats the whole call."""

    max_retries: int = Field(default=2, ge=0, le=10)
    retry_on_status: list[int] = Field(default=[429, 500, 502, 503])
    backoff_factor: float = 0.5
    backoff_max: float = 30.0
    backoff_jitter: float = 0.25
    respect_retry_after: bool = True


class CacheConfig(BaseModel):
    """Caching configuration sent to the gateway."""

    enabled: bool = True
    mode: Literal["exact", "semantic"] = "exact"
    ttl: str = "1h"
    namespace: str = "default"
    semantic_threshold: float = Field(default=0.92, ge=0.0, le=1.0)
    force_refresh: bool = False


class GuardrailRule(BaseModel):
    """A single guardrail rule."""

    name: str
    action: Literal["block", "warn", "log", "mask"] = "block"
    threshold: float = Field(default=0.8, ge=0.0, le=1.0)


class GuardrailConfig(BaseModel):
    """Pre- and post-request guardrail rules."""

    pre: list[GuardrailRule] = Field(default_factory=list)
    post: list[GuardrailRule] = Field(default_factory=list)


class RouteCondition(BaseModel):
    """A single condition for conditional routing."""

    field: str
    operator: Literal[
        "$eq", "$ne", "$in", "$nin", "$regex",
        "$gt", "$lt", "$gte", "$lte", "$exists",
    ]
    value: str | int | float | bool | list[str]


class ConditionalRoute(BaseModel):
    """A target selected when a condition matches."""

    condition: RouteCondition
    target: Target


def _changed(config: BaseModel, *names: str) -> list[str]:
    """Those of the fields that differ from their default. (Not ``model_fields_set``: a config loaded
    from ``to_json()`` has every field set and must send what the original sends.)"""
    return [name for name in names if getattr(config, name) != type(config).model_fields[name].default]


class GatewayConfig(BaseModel):
    """Top-level gateway configuration object (Pydantic version).

    For the lightweight dataclass version, use ``agentcc.GatewayConfig``
    (from ``_gateway_config.py``).
    """

    routing: LoadBalanceStrategy | None = None
    fallback: FallbackStrategy | None = None
    retry: RetryConfig | None = None
    cache: CacheConfig | None = None
    guardrails: GuardrailConfig | None = None
    conditional_routes: list[ConditionalRoute] | None = None

    def to_headers(self) -> dict[str, str]:
        """Emit the per-request parts of the configuration as the headers the gateway reads.

        ``cache.ttl`` -> ``x-agentcc-cache-ttl`` (a number of seconds gets an ``s``) and
        ``cache.namespace`` -> ``x-agentcc-cache-namespace``, each only when the caller set it
        (``CacheConfig(ttl="1h")`` is sent; a ``CacheConfig()`` that leaves the ``"1h"`` default sends
        no TTL, and the gateway then uses the key's or organisation's TTL, or its own default);
        ``cache.force_refresh`` -> ``x-agentcc-cache-force-refresh``;
        ``cache.enabled=False`` -> ``Cache-Control: no-store``; ``fallback`` and ``retry`` ->
        ``x-agentcc-config`` (a JSON object, read by gateways from v1.68.0 on), with the status codes and
        the backoff only when they differ from the defaults. Nothing else is sent: ``routing``,
        ``conditional_routes``, ``cache.mode`` and ``cache.semantic_threshold`` have no per-request
        form on the gateway. Setting one logs a warning, once per field.
        """
        from fi.gateway._header_contract import (
            HEADER_CACHE_CONTROL,
            HEADER_CACHE_FORCE_REFRESH,
            HEADER_CACHE_NAMESPACE,
            HEADER_CACHE_TTL,
            cache_ttl_value,
            config_headers,
            fallback_section,
            reject_per_request_guardrails,
            retry_section,
            warn_ignored_config,
        )

        owner = "config.GatewayConfig"
        reject_per_request_guardrails(owner, self.guardrails)
        ignored: list[str] = ["routing"] if self.routing is not None else []
        if self.conditional_routes:
            ignored.append("conditional_routes")

        sections = {}
        if self.fallback is not None:
            fallback = self.fallback
            codes = fallback.on_status_codes if _changed(fallback, "on_status_codes") else None
            sections["fallback"] = fallback_section(owner, [(t.model, t.provider) for t in fallback.targets], codes)
        if self.retry is not None:
            retry = self.retry
            codes = retry.retry_on_status if _changed(retry, "retry_on_status") else None
            delays = (retry.backoff_factor, retry.backoff_max) if _changed(retry, "backoff_factor", "backoff_max") else None
            sections["retry"] = retry_section(owner, retry.max_retries, codes, delays)
            ignored.extend(f"retry.{name}" for name in _changed(retry, "backoff_jitter", "respect_retry_after"))
        headers = config_headers(**sections)

        cache = self.cache
        if cache is not None:
            # What the caller set, not what differs from the model default: an explicit ttl="1h"
            # must be sent, or the gateway applies its own TTL instead.
            if "ttl" in cache.model_fields_set:
                headers[HEADER_CACHE_TTL] = cache_ttl_value(cache.ttl)
            if "namespace" in cache.model_fields_set:
                headers[HEADER_CACHE_NAMESPACE] = cache.namespace
            if cache.force_refresh:
                headers[HEADER_CACHE_FORCE_REFRESH] = "true"
            if not cache.enabled:
                headers[HEADER_CACHE_CONTROL] = "no-store"
            if cache.mode != "exact":
                ignored.append("cache.mode")
            if cache.semantic_threshold != 0.92:
                ignored.append("cache.semantic_threshold")

        warn_ignored_config(owner, ignored)
        return headers

    def to_json(self) -> str:
        """Serialize the full config to JSON (excluding None fields).

        ``cache.ttl`` and ``cache.namespace`` are written only when the caller set them, so a config
        loaded back with ``model_validate_json`` sends the same headers as the original: a default
        ``"1h"`` written out would come back as set and be sent as an explicit TTL.
        """
        unset = (
            {name for name in ("ttl", "namespace") if name not in self.cache.model_fields_set}
            if self.cache is not None
            else set()
        )
        return self.model_dump_json(exclude_none=True, exclude={"cache": unset} if unset else None)


__all__ = [
    "CacheConfig",
    "ConditionalRoute",
    "ConditionalRoutingConfig",
    "DataclassCacheConfig",
    "DataclassGatewayConfig",
    "DataclassGuardrailConfig",
    "DataclassRetryConfig",
    "FallbackConfig",
    "FallbackStrategy",
    "FallbackTarget",
    "GatewayConfig",
    "GuardrailCheck",
    "GuardrailConfig",
    "GuardrailRule",
    "LoadBalanceConfig",
    "LoadBalanceStrategy",
    "LoadBalanceTarget",
    "RetryConfig",
    "RouteCondition",
    "RoutingCondition",
    "Target",
    "TimeoutConfig",
    "TrafficMirrorConfig",
    "create_headers",
]
