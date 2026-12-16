# Changelog

## Unreleased

### Changed

* A request whose method is not GET, HEAD, OPTIONS, PUT or DELETE (such as POST or PATCH) is no longer sent again automatically once it may have reached the server. It is sent again only when the failure shows that no server was reached in that attempt: connecting timed out, the connection was refused, or the host name did not resolve, on the request's first hop, before any response was received and before any redirect was followed. Any HTTP response, a read timeout, a connection reset or closed after the request was sent, a chunked-encoding or protocol error, an error raised by session authentication or a response hook, and a failure to connect while following a redirect are raised to the caller at once, because the server may already be processing the request. GET, HEAD, OPTIONS, PUT and DELETE requests are retried as before. This applies to the `fi.api`-based clients and to `Dataset.request_with_retry` in `fi.datasets`.


## [0.9.0](https://github.com/future-agi/futureagi-sdk/compare/python-v0.8.1...python-v0.9.0) (2026-12-03)


### Features

* pair dev runs with one product commit and add the epoch MCP group ([1ad1f70](https://github.com/future-agi/futureagi-sdk/commit/1ad1f704bc7c769f3df57c6ff12f28ec1b4cc2c9))
* **python:** declare an installed skill, re-verified against disk ([b43d1c7](https://github.com/future-agi/futureagi-sdk/commit/b43d1c73b1a2b3e695468655443a94fb8daba039))
* **python:** declare an installed skill, re-verified against disk ([cd5e7c6](https://github.com/future-agi/futureagi-sdk/commit/cd5e7c694cab05b87bedbbac1b490bd55476b3d4))
* **sdkgen:** add the Epoch-from-issue operations to the epoch MCP group ([31f14dd](https://github.com/future-agi/futureagi-sdk/commit/31f14dd6799cc03db3acacb84a167e067276b7bb))
* **sdkgen:** Epoch-from-issue operations in the epoch MCP group ([05f0446](https://github.com/future-agi/futureagi-sdk/commit/05f04460e747bd1b3cab9481c4af7fc52705e184))
* **skills:** Skills and agent-context clients with skill load telemetry (Preview) ([e97db03](https://github.com/future-agi/futureagi-sdk/commit/e97db03e40b6c23614776ee4b75225c37465e149))


### Bug Fixes

* **datasets:** append later pages to Excel downloads and load JSON downloads ([e150a69](https://github.com/future-agi/futureagi-sdk/commit/e150a698b46e10f418ddfcdedc78eb6bb598673e))
* **datasets:** check columns for CSV downloads only; choose the format by path ending ([1fb35ab](https://github.com/future-agi/futureagi-sdk/commit/1fb35ab434e3a3add4f59d4c06d2d679e2f08a90))
* **datasets:** send add-rows in the server's contract; add evaluations without ai-evaluation ([54f5766](https://github.com/future-agi/futureagi-sdk/commit/54f57663b56f43d3e214c59a87cafd2e15a0eb07))
* **datasets:** send add-rows in the server's contract; add evaluations without ai-evaluation ([d486f1a](https://github.com/future-agi/futureagi-sdk/commit/d486f1a3c2e1a69e851b782cf2f65e78603d37f3))
* **datasets:** stage downloads and write the target only after the last page ([9cb1d8c](https://github.com/future-agi/futureagi-sdk/commit/9cb1d8cf5e50cb9742c0c48332ef5ced4c0f8488))
* **datasets:** stage downloads and write the target only after the last page ([37886d9](https://github.com/future-agi/futureagi-sdk/commit/37886d9060dc38783da349e7f0203a96d480c444))
* **datasets:** write each download to a fresh file ([661c0c8](https://github.com/future-agi/futureagi-sdk/commit/661c0c8dd17ed67c75f742946c962f1200de7810))
* **datasets:** write each download to a fresh file ([2831c8b](https://github.com/future-agi/futureagi-sdk/commit/2831c8babd95181de66f061182345d4ca5485b31))
* **gateway:** accept header pairs in extra_headers again ([65d14db](https://github.com/future-agi/futureagi-sdk/commit/65d14db0b89ed8e5a478b3d6352ee4d376c10e97))
* **gateway:** apply message redaction to batch requests ([4713361](https://github.com/future-agi/futureagi-sdk/commit/4713361d6b88c7873aceb47afd7464f74442e663))
* **gateway:** apply message redaction to batch requests ([8b5f2cf](https://github.com/future-agi/futureagi-sdk/commit/8b5f2cfdb70f25bc80564af2d4162a43827526df))
* **gateway:** send only headers the AgentCC gateway reads, and one /v1 in the base URL ([48fac7c](https://github.com/future-agi/futureagi-sdk/commit/48fac7c8508f80b4726fb08d04afb60dc940562e))
* **gateway:** send only headers the AgentCC gateway reads, and one /v1 in the base URL ([c937f60](https://github.com/future-agi/futureagi-sdk/commit/c937f606ff40d2c9caf748a11c9896ca6c677b2b))
* **gateway:** to_json writes cache ttl/namespace only when set ([3781eb0](https://github.com/future-agi/futureagi-sdk/commit/3781eb05207d9b7520d33777c0cd5ef5424212b8))
* **prompt:** a refused refetch drops the cached prompt instead of serving it ([a982d2d](https://github.com/future-agi/futureagi-sdk/commit/a982d2debf22bed9e39262b3ff27a51961334ba7))
* **prompt:** a refused refetch drops the cached prompt instead of serving it ([58016dd](https://github.com/future-agi/futureagi-sdk/commit/58016dd7adad44814886b3cee9ffd338670f8c65))
* **prompt:** treat the server's 400 not-found answers as TemplateNotFound ([663f1cc](https://github.com/future-agi/futureagi-sdk/commit/663f1ccda6e752d7d76aa9902c62416e1f9df9e6))
* **python:** an owned path that is not a regular file is a local modification ([d6e6e2c](https://github.com/future-agi/futureagi-sdk/commit/d6e6e2cc9e5e654d8df7e8697ac227a3343a4ceb))
* **python:** close a read descriptor exactly once; isolate the link tests ([3ee7b0a](https://github.com/future-agi/futureagi-sdk/commit/3ee7b0a1ea08d60d6712787b6936ac1ae0b73270))
* **python:** close the buffered reader in SafeProject.read ([8451980](https://github.com/future-agi/futureagi-sdk/commit/845198012af455a5d1e01f5292a272321746416c))
* **sdkgen:** name the pinned baseline record in scope mismatches and check paired flags by presence ([458f0bd](https://github.com/future-agi/futureagi-sdk/commit/458f0bd84f10fad261c8603dd1533764e733f8c7))
* **sdkgen:** name the pinned baseline record in scope mismatches; check paired flags by presence ([bdc43cf](https://github.com/future-agi/futureagi-sdk/commit/bdc43cfe614921f4bd05767bd3f47c7672020a06))
* **sdkgen:** re-sync scopes from product dev 018da02e and let the SDK re-sync scoped groups ([5d046e4](https://github.com/future-agi/futureagi-sdk/commit/5d046e47b5ba84e3c8e7d4cd72dc272fc5949b01))
* **sdkgen:** re-sync the scoped slice from product dev 018da02e; pin only unscoped operations to the baseline ([7e0d50d](https://github.com/future-agi/futureagi-sdk/commit/7e0d50d0dcce66a3ee89245e7ebe47da72dd7151))
* **sdkgen:** refuse an operation that joins or leaves a scope against the baseline ([8d84b1f](https://github.com/future-agi/futureagi-sdk/commit/8d84b1fb9dbda83ffde4fa534a11063ff8ae1efb))
* **sdkgen:** refuse an operation that joins or leaves a scope against the baseline ([dcdfb1c](https://github.com/future-agi/futureagi-sdk/commit/dcdfb1c8fd0cc61c2af2b9ee490ee4d74a960b05))
* **sdkgen:** report drift for every scope the sync knows, with a range per scope ([2cc35ae](https://github.com/future-agi/futureagi-sdk/commit/2cc35ae1887909041575993906130644d771b845))

## [0.8.1](https://github.com/future-agi/futureagi-sdk/compare/python-v0.8.0...python-v0.8.1) (2026-11-28)


### Bug Fixes

* **python:** send API keys only to the configured host over https or loopback ([5491aab](https://github.com/future-agi/futureagi-sdk/commit/5491aaba0dd0940193840d0e1d64004c32f43848))

## 0.8.1

### Changed

* A request that carries an API key to an `http://` host that is not loopback is refused before a connection is made, with `ValueError` (`AgentCCError` for `fi.gateway`) and the code `insecure_http_origin`. `fi.kb` raises the `ValueError`. `fi.datasets` raises `DatasetError` from `get_dataset_config`, from the calls built on it and from `Dataset(dataset_config=...)`, with the same code as `.code` and from `get_error_code()`, and the refusal as its context; the `Dataset` instance methods that send raise the `ValueError`. `Prompt(template=...)` that looks a template up by name logs a refused lookup as a template it did not find and keeps the template it was given. A request carries a key when its headers hold `X-Api-Key`, `X-Secret-Key`, an `Authorization` header with a Bearer or Basic value, or a cookie named `X-Api-Key` or `X-Secret-Key`. The entries below say which request is checked.
* Set `FI_ALLOW_INSECURE_HTTP=1` or pass `allow_insecure_http=True` to the client to send such a request; it then goes directly to the host, and not through `HTTP_PROXY`, `ALL_PROXY`, a session `proxies` setting or an `httpx` proxy. `FI_ALLOW_INSECURE_HTTP` is read at each request, not when the client is created. `health_check`, `check_valid_key` and `ProviderAPIKeyClient` read the opt-in from `FI_ALLOW_INSECURE_HTTP` only; `health_check` and `check_valid_key` raise the refusal (`AgentCCError`) rather than reporting a failed check.
* The `fi.prompt` classmethods that build their own client accept `allow_insecure_http`: `Prompt.list_templates`, `Prompt.delete_template_by_name`, `Prompt.get_template_by_name`, `Prompt.assign_label_to_template_version`, `Prompt.remove_label_from_template_version`, `Prompt.set_default_version` and `Prompt.get_template_labels`.
* The opt-in does not unlock a host written with userinfo (`user@host`), non-ASCII characters in the host or port (including ideographic or fullwidth full stops such as `127。0。0。1`, fullwidth digits, and characters that lower-case to ASCII, such as U+212A KELVIN SIGN; a host in IDNA form, `xn--…`, is ASCII and follows the rules above), `%`, a trailing dot (`localhost.`), or an IPv4 address in a short, whole-number, hex, octal or zero-padded form (`127.1`, `2130706433`, `0x7f.0.0.1`, `0177.0.0.1`, `127.000.000.001`).
* `http://` to a loopback host (`localhost`, `127.0.0.0/8`, `::1`) is sent directly. `0.0.0.0`, `::ffff:127.0.0.1`, `localhost.localdomain`, names under `.localhost` (such as `foo.localhost`) and `host.docker.internal` are not loopback for this rule, so a keyed plain-`http://` request to them needs the opt-in. The `httpx` clients the SDK builds for `fi.platform` and `fi.gateway` send plain `http://` through no proxy.
* For the clients built on `fi.api` (`requests` sessions; among them `fi.datasets`, `fi.prompt`, `fi.kb`, `fi.annotations` and `fi.queues`), the key check runs on the request as the session prepares it, with the session's headers, cookies and authentication (or `.netrc` credentials) applied. It runs again on each request that a response hook sends through the response's connection (`response.connection.send`), as challenge authentication such as `requests.auth.HTTPDigestAuth` does: such a request with a key is refused when its host may not receive the key over plain `http://`, or when it would go over plain `http://` through a proxy (the `proxies` given to that send) or through an adapter that is not exactly `requests.adapters.HTTPAdapter`. The same check runs on a request that a response hook of the SDK's request sends through `send` of the session given to the client, or of a session it wraps as `.session` (`session.send`), while the hook runs, on the thread that runs it; the proxies are those given to that send, else the session's `proxies` and, under `trust_env`, the environment's.
* Without the opt-in, these clients refuse a plain-`http://` request to a host that is not loopback even when it carries no key, if the session or the request has a response hook (including one its authentication registers) or the adapter mounted for its URL is not exactly `requests.adapters.HTTPAdapter`. To a loopback host, or with the opt-in, such a request is sent through no proxy. A keyed plain-`http://` request whose adapter is not exactly `requests.adapters.HTTPAdapter` (a subclass included) is refused, to a loopback host and with the opt-in as well. Each redirect hop is judged the same way: a hop to plain `http://` on a host that is not loopback, without the opt-in, is refused before it connects when the session has authentication or a response hook, when the request has a response hook, or when the adapter for the hop's URL is not exactly `requests.adapters.HTTPAdapter`; a hop that is sent is refused when the proxies `requests` uses for it (the session's `proxies`, and the environment proxies under `trust_env`) would carry it.
* Requests that your own code sends through `session.send` are not checked, apart from one that a response hook of the SDK's request sends while it runs, on its thread; such a send is judged with the plain http opt-in of the client whose request ran the hook. Requests that your own response hooks send in other ways are not checked: through `requests.Session.send` called on the class, a `send` read from the session before it was given to the client, a `send` set on the session object after it was given to the client, a session or adapter that the client does not hold, the `send` of an adapter the session holds called directly (such as `session.get_adapter(url).send`), or another thread (for example `FuturesSession.request` from a hook). These checks also do not cover a `requests.adapters.HTTPAdapter` whose `send` is replaced on the instance; an adapter or session that chooses its own proxy (an `HTTPAdapter` whose `poolmanager` is a `ProxyManager`, or a session subclass that overrides `request` or `rebuild_proxies`); a session subclass that replaces the prepared request's hooks instead of adding to them (its redirects are then not checked either); a key that a custom adapter adds inside its own `send` (the SDK gives such an adapter `proxies` that send plain `http://` directly, and an adapter that does not use them is outside the check); or a session object that is neither a `requests.Session` nor a wrapper holding one as `.session`, for which only the headers the SDK passes are checked.
* For `fi.platform` and `fi.gateway`, the request checked is the one the `httpx` client builds (`build_request`): its URL resolved against the client's `base_url`, with the client's `params`, default headers and cookies. The URL as written is checked as well. A URL, header or transport that the `httpx` client's own `auth`, its request event hooks, an overridden `send`, or a custom transport whose `handle_request` changes the URL change after the request is built is not checked.
* An `httpx` client passed as `http_client` may carry a keyed plain-`http://` request when the transport it selects for that URL (from its `proxy=`, its `mounts`, and the environment proxies it read under `trust_env` when it was built), including transports that a custom transport holds in its attributes or in the dicts, lists, tuples and sets they hold, goes through no proxy (a transport reached only through a function, bound method, closure or `functools.partial`, held in any other object (such as a plain object, a dataclass, a `types.SimpleNamespace`, a `collections.deque` or a `types.MappingProxyType`) or as a dict key, or an `httpcore` pool held under an attribute other than `_pool`, is not seen). A transport that holds a connection pool counts as going through no proxy only when that pool is exactly `httpcore.ConnectionPool` or `httpcore.AsyncConnectionPool` (not a subclass), built without `proxy=`, with no `handle_request`, `handle_async_request` or `create_connection` set on the pool object, and with httpcore's own network backend (`SyncBackend` for the sync pool; `AutoBackend`, the default, `AnyIOBackend` or `TrioBackend` for the async pool) with no `connect_tcp` or `connect_unix_socket` set on the backend object; an `AutoBackend` that holds the backend it hands connections to counts only when that backend is exactly `AnyIOBackend` or `TrioBackend`, under the same rule. Any other pool or backend (a pool subclass, a pool built with `proxy=`, another network backend, or one with such a method set on the object) is treated as one that may use a proxy. Connections that your own code places in a pool are not checked. A client whose transport lookup is missing, raises or returns something that is not an `httpx` transport, or whose `httpx` HTTP transport for the URL holds no connection pool, is treated as one that may use a proxy; otherwise the request is refused with the same error and code. A caller's client whose transport for the URL is `httpx.MockTransport`, `WSGITransport` or `ASGITransport`, or a subclass of one, is treated as making no connection and is not checked, for any host; requests that its handler, its application or the subclass makes itself are outside the check.
* Redirects of keyed requests sent with `requests` (the `fi.api`-based clients such as `fi.kb`) are followed when the target may carry the key: the target is the URL `requests` connects to, a plain-`http://` target follows the rules above and is sent directly, through no proxy (with the opt-in, such a target may be on another host; `fi.platform` follows redirects to the same origin only), and a `Location` holding a control character, DEL or whitespace is refused. A refused redirect raises `ValueError` with the code `insecure_http_origin` and is not retried.
* Session authentication (or `.netrc` credentials) runs once per attempt, and the request it produced is the one checked and sent. An error it raises ends the attempt without a send; it is retried like a failed send and, on the last attempt, raised to the caller. A redirect that would add a key, through a cookie named `X-Api-Key` or `X-Secret-Key` or through `.netrc` credentials, is checked as a keyed request.
* `fi.datasets` serves a cached dataset config, and `fi.prompt` a cached prompt template, only to a call with the same base URL, the same API and secret keys, and the same plain http opt-in (`allow_insecure_http`, else `FI_ALLOW_INSECURE_HTTP`). A dataset config entry holds the config only: each call gets a `Dataset` built from its own arguments and environment (keys, base URL, opt-in and session).
* `fi.gateway` clients do not follow redirects; a `3xx` response raises `APIStatusError` with its status code.
* `https://` requests get only the redirect and connection checks above. A plain-`http://` request without a key gets only the response hook and custom adapter rule above and this one: from the `fi.api`-based clients, a plain-`http://` request to a loopback host, or with the opt-in, goes through no proxy when its session may add a key (session authentication, a key header or cookie, a response hook, a custom adapter, or `trust_env`, which `requests` turns on by default).
* These rules apply to the `fi` package in this distribution (`futureagi`). `fi.evals` and `fi.integrations.otel` are not part of it (the build excludes them), so the rules do not cover them.
* Each client other than `APIKeyManager` sends its own keys, including for knowledge-base uploads and when several clients are created at once. `APIKeyManager` (`fi.api.auth`) is one object per process, shared by every caller. Each time it is created (`APIKeyManager()`) it reads `FI_API_KEY` and `FI_SECRET_KEY` from the environment, so every holder sends the keys of the latest creation; a creation that finds either variable unset raises `MissingAuthError` and sets both keys of the shared object to `None`. Its `headers` raise `MissingAuthError` when it has no keys, and its `request` then sends without key headers. Its provider keys (`get_api_key`, `set_api_key`) are read from the environment when it is first created and are shared by every holder: a key set through `set_api_key` applies to every holder, and a later `APIKeyManager()` does not read them again.
* A client given only one of its two keys (an API key or a secret key), or an empty value for one, takes the missing key from `FI_API_KEY` or `FI_SECRET_KEY`, one key at a time. Pass both keys so that a client reads neither variable.
* Code in the same process that replaces or patches `httpcore` or `httpx` classes, functions or object internals (such as a method or attribute set on a live connection pool or network backend object) is not checked.

## [0.8.0](https://github.com/future-agi/futureagi-sdk/compare/python-v0.7.0...python-v0.8.0) (2026-11-21)


### Features

* **sdkgen:** generate the platform SDK reference for docs.futureagi.com ([#42](https://github.com/future-agi/futureagi-sdk/issues/42)) ([d9625dc](https://github.com/future-agi/futureagi-sdk/commit/d9625dc2e150f82208b1cc586587f87477ce5f63))


### Bug Fixes

* handle UnboundLocalError in Prompt._handle_error on 400 responses ([5b8a98f](https://github.com/future-agi/futureagi-sdk/commit/5b8a98f8275812aa0e83afbf0929bf4dca126566))

## [0.7.0](https://github.com/future-agi/futureagi-sdk/compare/python-v0.6.14...python-v0.7.0) (2026-11-05)


### Features

* revamp eval template management routes and update namespace handling ([90e70a1](https://github.com/future-agi/futureagi-sdk/commit/90e70a1c800c96c3772a213035ad2412561a9659))
* **sdk:** add generated platform clients and guarded releases ([a2e781a](https://github.com/future-agi/futureagi-sdk/commit/a2e781a07d02bdb4b31c0328acd770408d2d5cd4))


### Bug Fixes

* custom eval resolution for evalId=0 and camelCase keys (TH-3610) ([866293e](https://github.com/future-agi/futureagi-sdk/commit/866293edb87362137bb2fc790f80d52a845bd3a8))
* custom eval resolution for evalId=0 and camelCase keys (TH-3610) ([7966bfa](https://github.com/future-agi/futureagi-sdk/commit/7966bfaa3ce6c7d45895f550282f9281cc40f92f))
* **datasets:** stop orphan datasets + exact by-name resolution ([1607f12](https://github.com/future-agi/futureagi-sdk/commit/1607f129bf50ba36c5120b86c0b498711b3e3d21))
* **datasets:** stop orphan datasets + exact by-name resolution (0.6.14) ([72cba35](https://github.com/future-agi/futureagi-sdk/commit/72cba3502206a3d5a114f52763c719dade4f589c))
* remove leaked credentials, restore null-safety and backward compat in dataset parsing ([8931496](https://github.com/future-agi/futureagi-sdk/commit/8931496fd3c9e0b3fe60925870e4079d8920a4a5))
