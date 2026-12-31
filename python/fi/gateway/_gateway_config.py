"""Gateway configuration dataclasses and header-serialization helpers.

These config objects describe gateway behaviour (fallback, load balancing,
caching, guardrails, routing, traffic mirroring, retry, timeouts) from SDK code.

Only part of it can be set per request. ``GatewayConfig.to_headers()`` sends the
parts the AgentCC gateway reads from request headers: cache TTL, namespace and
force-refresh, ``cache.enabled=False`` (as ``Cache-Control: no-store``),
``timeout.total`` (as ``x-agentcc-request-timeout``), and fallback, gateway retries
and mirroring (in ``x-agentcc-config``, which gateways read from v1.68.0 on). The
gateway applies these three to chat completions only, so a client sends them with
those and logs one warning on another endpoint. Load balancing, routing, guardrail
policies and the other cache and timeout fields are key or organisation
configuration on the gateway; they are not sent, and the ``agentcc`` logger warns
once when one is set.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from fi.gateway._header_contract import (
    HEADER_CACHE_CONTROL,
    HEADER_CACHE_FORCE_REFRESH,
    HEADER_CACHE_NAMESPACE,
    HEADER_CACHE_TTL,
    HEADER_REQUEST_TIMEOUT,
    Label,
    as_list,
    cache_ttl_value,
    config_headers,
    fallback_section,
    guardrail_policy_headers,
    leave_out_surplus_labels,
    mirror_section,
    reject_per_request_guardrails,
    request_timeout_value,
    retry_section,
    tracking_headers,
    warn_ignored_config,
    warn_once,
)

# ---------------------------------------------------------------------------
# Fallback
# ---------------------------------------------------------------------------


@dataclass
class FallbackTarget:
    """A single fallback model target."""

    model: str
    provider: str | None = None
    override_params: dict[str, Any] | None = None


@dataclass
class FallbackConfig:
    """Configuration for automatic model fallback on errors of a chat completion.

    The targets are tried in order, up to 15; a text is a model name. Without
    ``on_status_codes`` the organisation's or the gateway's own list applies,
    which can hold more codes than the ones shown here. ``override_params`` of a target are not sent.
    """

    targets: list[FallbackTarget] = field(default_factory=list)
    on_status_codes: list[int] | None = None

    def __post_init__(self) -> None:
        if self.on_status_codes is None:
            self.on_status_codes = [429, 500, 502, 503, 504]
            self._shown_codes = list(self.on_status_codes)


# ---------------------------------------------------------------------------
# Load balancing
# ---------------------------------------------------------------------------


@dataclass
class LoadBalanceTarget:
    """A single target in a load-balanced pool."""

    model: str
    provider: str | None = None
    weight: float = 1.0
    virtual_key: str | None = field(default=None, repr=False)


@dataclass
class LoadBalanceConfig:
    """Configuration for load balancing across multiple models/providers.

    Maps to the gateway's ``RoutingConfig.Strategy`` field.

    Strategies: ``round_robin``, ``weighted``, ``least_latency``,
    ``cost_optimized``.
    """

    strategy: str = "round_robin"
    targets: list[LoadBalanceTarget] | None = None


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


@dataclass
class CacheConfig:
    """Configuration for the gateway response cache."""

    enabled: bool = True
    strategy: str = "exact"  # "exact" or "semantic"
    ttl: int | None = None  # seconds
    namespace: str | None = None
    force_refresh: bool = False
    semantic_threshold: float | None = None  # 0-1
    cache_by_model: bool = True
    ignore_keys: list[str] | None = None


# ---------------------------------------------------------------------------
# Guardrails
# ---------------------------------------------------------------------------


@dataclass
class GuardrailCheck:
    """A single guardrail check configuration.

    Maps to the gateway's ``GuardrailCheck`` struct with ``enabled``,
    ``action``, ``confidence_threshold``, and ``config`` fields.
    """

    name: str
    enabled: bool = True
    action: str = "block"  # "block", "warn", "mask", "log"
    confidence_threshold: float = 0.8
    config: dict[str, Any] | None = None


@dataclass
class GuardrailConfig:
    """Configuration for input/output guardrails.

    Supports both simple policy-ID mode (``input_guardrails`` /
    ``output_guardrails``) and structured check mode (``checks``) that
    matches the gateway's ``GuardrailConfig`` with per-check settings.
    """

    input_guardrails: list[str] | None = None  # guardrail policy IDs
    output_guardrails: list[str] | None = None
    deny: bool = True  # True=block, False=warn
    async_mode: bool = False
    sequential: bool = False
    # Structured checks (maps to gateway's checks map)
    checks: list[GuardrailCheck] | None = None
    pipeline_mode: str | None = None  # "parallel" or "sequential"
    fail_open: bool = False
    timeout_ms: int | None = None


# ---------------------------------------------------------------------------
# Conditional routing
# ---------------------------------------------------------------------------


@dataclass
class RoutingCondition:
    """A single conditional routing rule.

    ``operator`` is one of: ``$eq``, ``$ne``, ``$in``, ``$nin``, ``$regex``,
    ``$gt``, ``$gte``, ``$lt``, ``$lte``.

    Maps to the gateway's ``ConditionalRoute`` struct.
    """

    field: str  # e.g. "metadata.tier"
    operator: str  # e.g. "$eq"
    value: Any
    target: str


@dataclass
class ConditionalRoutingConfig:
    """Configuration for conditional (rule-based) routing.

    Maps to the gateway's ``RoutingConfig.ConditionalRoutes`` and
    ``DefaultModel`` fields.
    """

    conditions: list[RoutingCondition] = field(default_factory=list)
    default_target: str | None = None


# ---------------------------------------------------------------------------
# Traffic mirroring
# ---------------------------------------------------------------------------


@dataclass
class TrafficMirrorConfig:
    """Configuration for traffic mirroring (shadow traffic): the gateway sends a copy of
    ``sample_rate`` of the chat completions to the target too, and each copy costs a model
    call. A call with ``stream=True`` is not mirrored. ``enabled=False`` turns the
    organisation's mirroring off for the request."""

    enabled: bool = True
    target_model: str | None = None
    target_provider: str | None = None
    sample_rate: float = 1.0  # 0-1


# ---------------------------------------------------------------------------
# Retry
# ---------------------------------------------------------------------------


@dataclass
class RetryConfig:
    """Per-request retry configuration.

    Controls how many times the gateway retries a failed chat completion and under
    what conditions. The gateway retries up to 4 times, and not more often than
    the organisation allows. The client's own ``max_retries`` repeats the whole
    call: with 2 here and the client's default of 2, a provider that is down gets
    up to 9 calls, and each can cost. ``Gateway(max_retries=0)`` leaves the
    retries to the gateway. ``on_status_codes`` and the backoff are sent when you
    change them; otherwise the organisation's or the gateway's own apply. The first
    retry waits ``backoff_factor`` seconds, each next one twice as long, up to
    ``backoff_max`` (at most 60). ``backoff_jitter``, ``respect_retry_after`` and
    ``max_retry_wait`` are not sent.
    """

    max_retries: int = 2
    on_status_codes: list[int] | None = None
    backoff_factor: float = 0.5
    backoff_max: float = 30.0
    backoff_jitter: float = 0.25
    respect_retry_after: bool = True
    max_retry_wait: float = 60.0  # max cumulative wait seconds

    def __post_init__(self) -> None:
        if self.on_status_codes is None:
            self.on_status_codes = [429, 500, 502, 503]
            self._shown_codes = list(self.on_status_codes)


# ---------------------------------------------------------------------------
# Timeout
# ---------------------------------------------------------------------------


@dataclass
class TimeoutConfig:
    """Granular per-request timeout configuration.

    All values are in seconds.
    """

    connect: float | None = None
    read: float | None = None
    write: float | None = None
    pool: float | None = None
    total: float | None = None


# ---------------------------------------------------------------------------
# Top-level gateway config
# ---------------------------------------------------------------------------


def _to_serializable(obj: Any) -> Any:
    """Recursively convert dataclass instances to plain dicts."""
    if hasattr(obj, "__dataclass_fields__"):
        result: dict[str, Any] = {}
        for k in obj.__dataclass_fields__:
            v = getattr(obj, k)
            if v is not None:
                result[k] = _to_serializable(v)
        return result
    if isinstance(obj, list):
        return [_to_serializable(item) for item in obj]
    return obj


def _chosen_codes(config: Any) -> list[int] | None:
    """The status codes the caller chose, or None when the list is the one ``__post_init__`` shows."""
    return None if config.on_status_codes == getattr(config, "_shown_codes", None) else config.on_status_codes


def _of_type(name: str, section: Any, expected: type[Any]) -> Any:
    """The section, or None with a warning when it is something else, such as a dict."""
    if section is None or isinstance(section, expected):
        return section
    given = f"{type(section).__module__}.{type(section).__qualname__}"
    warn_once(
        f"GatewayConfig.{name} type",
        f"fi.gateway: GatewayConfig.{name} is not sent: it takes a fi.gateway.{expected.__name__}, not a {given}.",
    )
    return None


def _as_target(given: Any) -> FallbackTarget:
    """A target as given, or the one that a model name, a dict or another object with its fields means."""
    if isinstance(given, str):
        return FallbackTarget(given)
    get = given.get if isinstance(given, dict) else lambda name: getattr(given, name, None)
    return FallbackTarget(get("model"), get("provider"), get("override_params"))


def _changed(config: Any, *names: str) -> list[str]:
    """Those of the fields that differ from their default."""
    return [name for name in names if getattr(config, name) != getattr(type(config), name)]


@dataclass
class GatewayConfig:
    """Top-level gateway configuration aggregating all sub-configs.

    ``to_headers()`` sends the per-request parts the gateway reads (see the
    module docstring); the rest is key or organisation configuration on the
    gateway and is not sent.

    Usage::

        config = GatewayConfig(
            cache=CacheConfig(ttl=300, namespace="prod"),
            timeout=TimeoutConfig(total=30),
        )
        headers = config.to_headers()
        # {"x-agentcc-cache-ttl": "300s", "x-agentcc-cache-namespace": "prod",
        #  "x-agentcc-request-timeout": "30000"}
    """

    fallback: FallbackConfig | None = None
    load_balance: LoadBalanceConfig | None = None
    cache: CacheConfig | None = None
    guardrails: GuardrailConfig | None = None
    routing: ConditionalRoutingConfig | None = None
    mirror: TrafficMirrorConfig | None = None
    retry: RetryConfig | None = None
    timeout: TimeoutConfig | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serialisable dictionary, omitting None values."""
        return _to_serializable(self)  # type: ignore[return-value]

    def to_headers(self) -> dict[str, str]:
        """Serialise the per-request parts of the config to the headers the gateway reads.

        - ``cache.ttl`` -> ``x-agentcc-cache-ttl`` as a duration in seconds (``300`` -> ``"300s"``);
        - ``cache.namespace`` -> ``x-agentcc-cache-namespace``;
        - ``cache.force_refresh=True`` -> ``x-agentcc-cache-force-refresh: true``;
        - ``cache.enabled=False`` -> ``Cache-Control: no-store`` (no cache lookup, no store);
        - ``timeout.total`` (seconds) -> ``x-agentcc-request-timeout`` in milliseconds;
        - ``fallback``, ``retry`` and ``mirror`` -> ``x-agentcc-config`` (a JSON object), which the gateway
          applies to chat completions only. A value the gateway would refuse is brought to its limit or
          left out, with a warning.

        Nothing else is sent: ``load_balance``, ``routing``, ``cache.strategy`` / ``semantic_threshold`` /
        ``cache_by_model`` / ``ignore_keys`` and ``timeout.connect`` / ``read`` / ``write`` / ``pool``
        have no per-request form on the gateway (setting one logs a warning once per field).
        Setting ``guardrails`` raises ``ValueError`` so requested guardrail policies are never
        silently ignored.
        """
        reject_per_request_guardrails("GatewayConfig", self.guardrails)
        ignored: list[str] = [name for name in ("load_balance", "routing") if getattr(self, name) is not None]

        sections: dict[str, dict[str, Any]] = {}
        fallback = _of_type("fallback", self.fallback, FallbackConfig)
        retry = _of_type("retry", self.retry, RetryConfig)
        mirror = _of_type("mirror", self.mirror, TrafficMirrorConfig)
        if fallback is not None:
            targets = [_as_target(target) for target in as_list(fallback.targets)]
            sections["fallback"] = fallback_section(
                "GatewayConfig", [(t.model, t.provider) for t in targets], _chosen_codes(fallback)
            )
            if not targets:
                ignored.append("fallback (without targets)")
            if any(t.override_params for t in targets):
                ignored.append("fallback.targets.override_params")
        if retry is not None:
            delays = (retry.backoff_factor, retry.backoff_max) if _changed(retry, "backoff_factor", "backoff_max") else None
            sections["retry"] = retry_section("GatewayConfig", retry.max_retries, _chosen_codes(retry), delays)
            unread = _changed(retry, "backoff_jitter", "respect_retry_after", "max_retry_wait")
            ignored.extend(f"retry.{name}" for name in unread)
        if mirror is not None:
            sections["mirror"] = mirror_section(
                "GatewayConfig", mirror.enabled, mirror.target_model, mirror.target_provider, mirror.sample_rate
            )
        headers = config_headers(**sections)

        cache = self.cache
        if cache is not None:
            if cache.ttl is not None:
                headers[HEADER_CACHE_TTL] = cache_ttl_value(cache.ttl)
            if cache.namespace is not None:
                headers[HEADER_CACHE_NAMESPACE] = cache.namespace
            if cache.force_refresh:
                headers[HEADER_CACHE_FORCE_REFRESH] = "true"
            if not cache.enabled:
                headers[HEADER_CACHE_CONTROL] = "no-store"
            if cache.strategy != "exact":
                ignored.append("cache.strategy")
            if cache.semantic_threshold is not None:
                ignored.append("cache.semantic_threshold")
            if not cache.cache_by_model:
                ignored.append("cache.cache_by_model")
            if cache.ignore_keys:
                ignored.append("cache.ignore_keys")

        timeout = self.timeout
        if timeout is not None:
            if timeout.total is not None:
                headers[HEADER_REQUEST_TIMEOUT] = request_timeout_value(float(timeout.total) * 1000)
            ignored.extend(
                f"timeout.{name}" for name in ("connect", "read", "write", "pool") if getattr(timeout, name) is not None
            )

        warn_ignored_config("GatewayConfig", ignored)
        return headers


# ---------------------------------------------------------------------------
# create_headers() helper
# ---------------------------------------------------------------------------


def create_headers(
    api_key: str | None = None,
    config: GatewayConfig | None = None,
    trace_id: str | None = None,
    session_id: str | None = None,
    session_name: str | None = None,
    session_path: str | None = None,
    metadata: dict[str, Any] | None = None,
    user_id: str | None = None,
    request_id: str | None = None,
    cache_ttl: int | None = None,
    cache_namespace: str | None = None,
    cache_force_refresh: bool | None = None,
    guardrail_policy: str | None = None,
    properties: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build a dict of the ``x-agentcc-*`` headers the gateway reads, for any OpenAI SDK.

    This is the primary entry point for users who want to use AgentCC gateway
    features without migrating away from the ``openai`` package::

        from openai import OpenAI
        import fi.gateway as agentcc

        headers = agentcc.create_headers(
            api_key="sk-...",
            config=agentcc.GatewayConfig(cache=agentcc.CacheConfig(ttl=300)),
            trace_id="abc",
        )
        client = OpenAI(
            base_url=agentcc.AGENTCC_GATEWAY_URL,  # ends in /v1, as the OpenAI SDK expects
            default_headers=headers,
        )

    ``cache_ttl`` in seconds is sent as a duration (``600`` -> ``"600s"``); a string such as
    ``"10m"`` is sent as given. ``guardrail_policy`` is sent as ``X-Guardrail-Policy`` when it is
    ``"log-only"``, ``"disabled"`` or ``"strict"`` (the gateway honours it only for a key that
    allows policy overrides, and answers 403 otherwise); any other value, such as a policy id,
    raises ``ValueError``. ``session_name``, ``session_path``, ``request_id`` and ``properties`` are
    recorded in the request's metadata by the gateway (v1.68.0 or later). A request takes 64 metadata
    names in all. What ``metadata`` leaves goes to ``properties`` (each one name), ``session_name``,
    ``session_path`` and ``request_id``, in this order, up to 12 KB of them; the rest is left out with one
    warning, and so is a name that ``metadata`` has itself. The ``metadata`` you give in a request itself
    counts too and is not known here: leave room for it, because the gateway answers 400 to more than 64
    names, and use other names, because a header wins over it. A property is text: a number or a boolean is
    left out with a warning, and ``metadata`` takes them. A proxy may drop a header whose name has ``_`` or
    ``.``, as nginx does by default, so ``-`` is the safe character in the name of a property. Rules and
    routes of the gateway on metadata apply to these too. ``user_id`` is accepted but
    not sent: pass ``user`` in the request instead. The gateway applies the ``fallback``, ``retry`` and
    ``mirror`` of ``config`` to chat completions only.
    """
    headers: dict[str, str] = {}

    if api_key is not None:
        headers["Authorization"] = f"Bearer {api_key}"

    if trace_id is not None:
        headers["x-agentcc-trace-id"] = trace_id

    if session_id is not None:
        headers["x-agentcc-session-id"] = session_id

    if metadata is not None:
        headers["x-agentcc-metadata"] = json.dumps(metadata, separators=(",", ":"))

    headers.update(
        tracking_headers(
            request_id=request_id,
            session_name=session_name,
            session_path=session_path,
            properties=properties,
            user_id=user_id,
        )
    )

    if cache_ttl is not None:
        headers[HEADER_CACHE_TTL] = cache_ttl_value(cache_ttl)

    if cache_namespace is not None:
        headers[HEADER_CACHE_NAMESPACE] = cache_namespace

    if cache_force_refresh is not None and cache_force_refresh:
        headers[HEADER_CACHE_FORCE_REFRESH] = "true"

    if guardrail_policy is not None:
        headers.update(guardrail_policy_headers(guardrail_policy, "guardrail_policy"))

    # Merge config headers (config.to_headers() takes precedence for overlaps)
    if config is not None:
        config_headers = config.to_headers()
        headers.update(config_headers)

    leave_out_surplus_labels(headers)
    return {name: str(value) if isinstance(value, Label) else value for name, value in headers.items()}
