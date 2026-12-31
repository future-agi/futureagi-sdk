# Vendored from agent-command-center-sdk

`fi/gateway` is the `agentcc` Python package from
https://github.com/future-agi/agent-command-center-sdk (`sdk/python/src/agentcc`, commit 988c46e, agentcc 1.0.0),
copied in so the gateway client ships inside `futureagi`.

Changes from upstream:
- imports rewritten from `agentcc` to `fi.gateway` (logger names stay `agentcc` so existing logging config keeps working);
- `_fi.py` adds `Gateway` / `AsyncGateway` (Future AGI env vars, hosted default URL, tolerant of a trailing `/v1`).
- bugs fixed after running against a real gateway with real providers (regression tests in
  `tests/gateway/test_live_fixes.py`):
  - `audio.transcriptions` / `audio.translations` sent the file inside a JSON body; they now upload
    `multipart/form-data` (`RequestOptions.files`);
  - `Usage.completion_tokens` was required, so every embeddings response failed to parse;
  - `Session.request_count` / `total_cost` / `total_tokens` stayed 0: nothing called `track_request`.
- bugs found in code review (regression tests in `tests/gateway/test_review_fixes.py`):
  - the SSE parsers split each network chunk on its own, so a line straddling two chunks was torn
    (truncated JSON, or a multibyte character replaced); they now buffer partial lines and decode
    UTF-8 incrementally;
  - a cache hit on `stream=True` called `response.json()` on an unread streamed response;
  - a streamed error response was never closed, leaking a pooled connection; a 246 guardrail
    warning on a stream was not raised;
  - `{"error": "<string>"}` bodies crashed error parsing instead of giving a typed error;
  - `on_request_end` callbacks got the parsed model instead of a `CallbackResponse`, so the built-in
    logging/recording handlers always raised (and were silenced); the JSON logger also read a
    field that does not exist (`cache_hit`);
  - `audio.speech` serialised agentcc params with `str()`, so `request_metadata` was sent as a
    Python repr, not JSON;
  - `files.create` / `files.content` / `responses.delete` bypassed the base client (no retries,
    callbacks, session tracking or error mapping);
  - `with_options()` shared the parent's base client, so timeout, retries, headers, session and
    metadata overrides were ignored once the parent had made a request; `trace_id` was accepted
    and dropped;
  - `FI_GATEWAY_API_KEY` / `FI_GATEWAY_URL` (and the `/v1` fix) apply to `AgentCC`, `Gateway` and
    `patch_openai`, through `_env.py` (`health_check` and the other helpers: see the header and
    base-URL fix below; `validate_environment` still checks only the `AGENTCC_*` names).
- bugs found in the security / correctness review of futureagi-sdk#35 (regression tests in
  `tests/gateway/test_security_review_fixes.py`):
  - `redact_messages=True` was stored and never applied: callbacks (and so `RequestRecorder`)
    received the full message body. Callbacks now get a redacted copy (`messages[].content`,
    `prompt`, `input`, `instructions` replaced by `[REDACTED]`); the request to the provider is
    untouched;
  - the active session was one attribute on the client, so two threads or asyncio tasks sharing a
    client overwrote each other's session, a request could be credited to another task's session,
    and leaving a nested session dropped the outer one. It is a `ContextVar` now, restored on exit,
    and a request is credited to the session it started in;
  - `to_response_format()` sent Pydantic's schema with `strict: true`, which OpenAI rejects
    (`additionalProperties`, `required`, `default`). The schema is converted (`strict_schema`):
    every object closed, every property required, defaulted fields made nullable, `$defs` too;
  - `responses.create(stream=True)` and `completions.create(stream=True)` decoded every event as
    a chat chunk and failed on the first one; each endpoint now has its own event model
    (`ResponseStreamEvent` with a string `delta`, `Completion`);
  - a stream that ended normally (or with an error) never closed its HTTP response, holding a
    pooled connection until the caller remembered `close()`; both streams close themselves when
    they end (closing is idempotent);
  - `AsyncStream` built a new parser on every `async for`, so breaking out of a loop and then
    calling `get_final_completion()` hit httpx's `StreamConsumed`; one iterator is shared;
  - `create_mock_client()` returned an ordinary network client that ignored its fixture mapping
    (a reachable gateway would have made billable calls); it now installs an httpx mock transport
    that serves the mapping and answers 404 for anything else;
  - `Embedding.embedding` only accepted `list[float]`, so `encoding_format="base64"` responses
    failed validation; the base64 string is accepted and `decode_base64_embedding()` unpacks it;
  - `close()` / `aclose()` skipped every client made by `with_options()`, so a copy made before
    the parent's first request could never close the pool it owns; closing is delegated to the
    base client, which already knows whether its pool is owned, shared or injected;
  - (review 2, 2026-11-03) a streaming call went straight to `_stream_request` and so was never
    counted in the session nor reported to the callbacks; `_open_stream` wraps it with the same
    `on_request_start` / `on_request_end` / `on_error` as a plain call plus the stream callbacks,
    and credits the session captured when the request started once the stream closes (tokens
    from the last usage event, cost from the response headers; a failed stream, or one closed
    before its end (closed early, a loop that stopped, cancellation), is an error, not a request;
    a Responses stream is finished once its `response.completed` event has been handed out: the
    stream counts as finished, and an error later in the body is still raised to the caller but
    is not reported through `on_error`; a chat or legacy completions stream has no such event
    and is finished only at `[DONE]` or the end of its body, so stopping after the chunk that
    carries `finish_reason` is an early close, because a usage chunk may still follow);
  - async `responses.create(stream=True)` and `completions.create(stream=True)` built an
    `AsyncStream` directly, so they had no callbacks and no session accounting; they go through
    `_open_stream` now, like chat. A JSON stream body that cannot be read, decoded or validated is
    reported through `on_error` (sync and async). A stream closed before its end is not counted in
    the session and is reported through `on_error` with a `StreamError`; a `KeyboardInterrupt`
    while the body is read takes the same path and still propagates (regression tests in
    `tests/gateway/test_async_stream_lifecycle.py`);
  - `strict_schema()` removed every dictionary key named `default`, so a user model with a field
    called `default` lost that property; it now walks schema nodes only and leaves the name maps
    (`properties`, `$defs`, ...) alone;
  - redaction left `messages[].tool_calls[].function.arguments` (and `function_call.arguments`)
    in the copy callbacks get; they are `[REDACTED]` too (`callbacks.base.redact_body`);
  - redaction skipped the `requests` list of `batches.create`, so callbacks and `RequestRecorder`
    files kept every batch prompt; each entry is redacted like a single request body now.
- request headers and base URLs checked against the AgentCC gateway source (regression tests in
  `tests/gateway/test_header_contract.py`; the rules are in `_header_contract.py`):
  - parameters whose header the gateway never reads are still accepted (no signature changes) but
    are not sent; the first use of each logs one warning on the `agentcc` logger. They are
    `user_id` (`x-agentcc-user-id`) and a session's `metadata` (`x-agentcc-metadata-{key}`).
    `properties`, `request_id` and a session's `name` and `path` are sent since gateway v1.68.0
    reads them, as far as the 64 metadata names and 12 KB of one request leave room; one warning
    names the rest. A name that the caller's metadata has itself keeps that value, and a number or a
    boolean in `properties` is not sent, each with one warning. Headers the caller writes
    (`default_headers`, `extra_headers`) are sent as given, except labels over the 64 names, which
    the gateway would answer with a 400;
  - `GatewayConfig.to_headers()` (dataclass and Pydantic) sends `x-agentcc-config` with the
    sections gateway v1.68.0 reads (fallback, gateway retries, mirroring), in the gateway's
    names and within its limits. A client sends them with chat completions only, the only
    endpoint the gateway applies them to, and warns once on another one. Load balancing,
    routing, guardrails and the cache and timeout fields without a header are key or
    organisation configuration; setting one logs a warning once per field. `cache.enabled=False` is sent as
    `Cache-Control: no-store` instead of `x-agentcc-cache-enabled`;
  - `x-agentcc-guardrail-policy` (policy ids, from `GuardrailConfig` and `create_headers`) is no
    longer sent. `create_headers(guardrail_policy=)` and per-request `guardrail_policy=` send
    `X-Guardrail-Policy` when the value is `log-only`, `disabled` or `strict` (the only values
    the gateway accepts) and raise `ValueError` for unsupported values (including policy IDs)
    before provider dispatch; `GatewayConfig(guardrails=...).to_headers()` (dataclass and Pydantic)
    similarly raises `ValueError` so requested guardrail policies are never silently ignored;
  - the cache TTL was sent as a bare number (`"300"`), which the gateway's duration parser
    ignores; a number is now sent as seconds with a unit (`"300s"`), strings such as `"10m"` as
    given. A float `request_timeout` is sent as whole milliseconds (the gateway ignores `"30.5"`);
  - `x-agentcc-sdk-version` is no longer sent (no reader; the version is in `User-Agent`);
  - `health_check`, `check_valid_key` and `return_raw_request` remove a trailing `/v1` like the
    clients (they called `/v1/v1/...`); `health_check` reads `FI_GATEWAY_*` before `AGENTCC_*` and
    calls `/healthz` (the gateway has no `/health`);
  - `AGENTCC_GATEWAY_URL` reads `FI_GATEWAY_URL`, then `AGENTCC_BASE_URL`, then the hosted
    gateway, and ends in exactly one `/v1`: it is the base URL for an OpenAI-compatible SDK, which
    does not add `/v1` itself. `AgentCC` / `Gateway` remove that `/v1` before adding their own.
  - (review, 2026-12-03) the base URL is cleaned once: `Gateway` / `AsyncGateway` cleaned it and then
    `AgentCC.__init__` cleaned it again, removing two trailing `/v1` (`https://h/v1/v1` -> `https://h`),
    and `with_options()` passed the cleaned URL back through `__init__` (`https://h/x/v1/v1` ->
    `https://h/x` on the derived client). `_fi._resolve` no longer cleans, and `with_options()` keeps
    the parent's `_base_url`;
  - the header layers in `_build_headers` merge case-insensitively: a later layer replaces an earlier
    one whatever the case of the name, so `extra_headers={"cache-control": "no-cache"}` or
    `cache_control="no-cache"` replaces the config's `Cache-Control: no-store` and one value is sent
    (before, both were sent and the gateway read the first). A lowercase `cache-control` in
    `default_headers` now loses to the config, which comes later in the order;
  - the Pydantic `config.GatewayConfig.to_headers()` sends `cache.ttl` / `cache.namespace` when the
    caller set them (`model_fields_set`), not when they differ from the model defaults: an explicit
    `CacheConfig(ttl="1h")` was dropped, and the gateway then used the key's or organisation's TTL or
    its configured default (5 minutes when none is set). (An unsent namespace is `default` on the gateway, so the namespace change
    has no effect there.)

Tests are in `tests/gateway/` (upstream `sdk/python/tests`, same rewrite). `test_gateway_live.py` runs
against a real gateway when `FI_GATEWAY_URL` / `FI_GATEWAY_API_KEY` are set (see its docstring).
