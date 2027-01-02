from __future__ import annotations

import os
import random
import threading as _threading
import time
from abc import ABC, abstractmethod
from typing import Dict, Generic, Optional, TypeVar, Union


import requests as _requests
from requests import Response
from requests_futures.sessions import FuturesSession
from urllib3.exceptions import (
    ConnectTimeoutError as _ConnectTimeoutError,
    MaxRetryError as _MaxRetryError,
    NameResolutionError as _NameResolutionError,
    NewConnectionError as _NewConnectionError,
)

from fi.api.types import HttpMethod, RequestConfig
from fi.utils.constants import (
    API_KEY_ENVVAR_NAME,
    get_base_url,
    DEFAULT_MAX_QUEUE,
    DEFAULT_MAX_WORKERS,
    DEFAULT_TIMEOUT,
    MAX_CONNECT_TIMEOUT,
    SECRET_KEY_ENVVAR_NAME,
)
from fi.utils.errors import EmptyBaseURLError as _EmptyBaseURLError, MissingAuthError
from fi.utils.executor import BoundedExecutor
from fi.utils import _http_guard as _guard
from fi.utils._header_values import trimmed as _trimmed, unusable_header_text as _unusable_header_text
from fi.utils._retry_after import retry_after_seconds as _retry_after_seconds
from fi.utils._user_agent import merge_headers as _merge_headers
from fi.utils.utils import ApiKeyName

_redirect_origin = _guard.redirect_origin_or_unreadable

_MAX_RETRY_AFTER_SECONDS = 60.0

# Held while a client is renewed in a forked process, so that no other thread sends on it halfway.
_RENEW_LOCK = _threading.Lock()


def _refuse_unusable_header(exc: Exception, headers) -> None:
    """Raise ``InvalidHeader`` without the header value when ``exc`` quotes one that cannot be sent."""
    text = _unusable_header_text(exc, headers) if isinstance(exc, ValueError) else None
    if text is not None:
        raise _requests.exceptions.InvalidHeader(text) from None


def _limit_connect(timeout, client_timeout):
    """``timeout`` as ``requests`` takes it, with opening the connection limited to ``MAX_CONNECT_TIMEOUT`` seconds.
    A caller's own ``(connect, read)`` pair and ``None`` (no limit) are kept. When the client has one of these as its
    ``client_timeout``, its connect limit also holds for a request with a number of its own. Only for a request
    without a body: ``urllib3`` keeps the connect limit on the socket until the whole body is written."""
    if not isinstance(timeout, (int, float)):
        return timeout
    if isinstance(client_timeout, (int, float)):
        limit = MAX_CONNECT_TIMEOUT
    else:
        limit = client_timeout[0] if isinstance(client_timeout, (tuple, list)) else None
    return (timeout if limit is None else min(timeout, limit), timeout)


class EmptyBaseURLError(_EmptyBaseURLError, _requests.exceptions.MissingSchema):
    """``fi.utils.errors.EmptyBaseURLError`` from the clients that send with ``requests``. It is also the error that
    0.9.0 raised here, so ``except requests.exceptions.RequestException`` and ``except OSError`` still catch it. It
    is not in ``fi.utils.errors``, because ``fi.Client`` imports that module and does not load ``requests``."""


def _explain_missing_address(exc: Exception, url: str) -> None:
    """Raise ``EmptyBaseURLError`` when ``exc`` says that ``url`` is only a path: the base URL in front of it is blank."""
    if isinstance(exc, _requests.exceptions.MissingSchema) and url.startswith("/"):
        raise EmptyBaseURLError() from None


def _parse_retry_after_seconds(header_value: str | None) -> float | None:
    """Parse an HTTP Retry-After header (seconds or HTTP-date) clamped to [0, 60]s."""
    seconds = _retry_after_seconds(header_value, past=0.0)
    return None if seconds is None else min(seconds, _MAX_RETRY_AFTER_SECONDS)


def _rate_limit_delay(response: Response, attempt: int, base_delay: float) -> float:
    """Compute sleep seconds before retrying a 429 response."""
    retry_after = _parse_retry_after_seconds(
        response.headers.get("Retry-After") if response.headers is not None else None
    )
    if retry_after is not None:
        return retry_after
    base = max(float(base_delay), 0.1)
    jitter = random.uniform(0.0, base * 0.25)
    return min(base * (2**attempt) + jitter, _MAX_RETRY_AFTER_SECONDS)


T = TypeVar("T")
U = TypeVar("U")


class ResponseHandler(Generic[T, U], ABC):
    """Handles response parsing and validation"""

    @classmethod
    def parse(cls, response: Response) -> Union[T, U]:
        """Parse the response into the expected type"""
        if not (200 <= response.status_code < 300):
            cls._handle_error(response)
        return cls._parse_success(response)

    @classmethod
    @abstractmethod
    def _parse_success(cls, response: Response) -> Union[T, U]:
        """Parse successful response"""
        pass

    @classmethod
    @abstractmethod
    def _handle_error(cls, response: Response) -> None:
        """Handle error responses"""
        pass


# Methods the server may receive twice without a second effect. Any other method (POST, PATCH) is sent again only
# when the failed attempt provably never reached the server, because the server finishes (and bills) a request even
# when the client has gone.
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})

# urllib3 causes, carried by a ``requests`` ``ConnectionError``, that are raised before any byte of the request is
# written: the name did not resolve, the connection was refused, or connecting timed out.
_NEVER_SENT_CAUSES = (_NameResolutionError, _NewConnectionError, _ConnectTimeoutError)

# Set to True on an exception raised by an attempt in which a response was received (see ``HttpClient._send``): a
# server already answered, so the request may have run even if a later redirect hop failed to connect.
_ANSWERED_ATTR = "_fi_response_received"


def _first_hop_url(url: str, params: Optional[Dict] = None) -> str:
    """The URL ``requests`` prepares from ``url`` and ``params`` for the first hop of a request."""
    probe = _requests.models.PreparedRequest()
    probe.prepare_url(url, params)
    return probe.url


def _is_first_hop(failed: object, method: str, url: str, params: Optional[Dict] = None) -> bool:
    """Whether ``failed`` (the ``PreparedRequest`` that ``requests`` attaches to the exception as ``.request``) is
    the first hop of the request sent with ``method`` to ``url`` with ``params``: it is missing, or its method and
    URL are those of the original request. A redirect hop (a 303 that turns the request into a GET, or a 307 or 308
    to another URL) is not, and neither is anything that cannot be compared."""
    if failed is None:
        return True
    try:
        failed_method = getattr(failed, "method", None)
        failed_url = getattr(failed, "url", None)
        if not isinstance(failed_method, str) or not isinstance(failed_url, str):
            return False
        if failed_method.upper() != method.upper():
            return False
        return failed_url == _first_hop_url(url, params)
    except Exception:
        return False


def _never_sent(exc: BaseException, method: str, url: str, params: Optional[Dict] = None) -> bool:
    """Whether ``exc`` proves the request sent with ``method`` to ``url`` with ``params`` reached no server in this
    attempt: a ``requests`` ``ConnectTimeout``, or a ``requests`` ``ConnectionError`` caused by a name that did not
    resolve, a refused connection or a connect timeout, raised on the first hop (no redirect was followed, see
    :func:`_is_first_hop`) of an attempt in which no response was received. A connect failure on a redirect hop, a
    read timeout, a connection reset or closed after the request went out, a chunked-encoding or protocol error, and
    any other exception (an error raised by session authentication or by a response hook included) are not."""
    if getattr(exc, _ANSWERED_ATTR, False) is True or getattr(exc, "response", None) is not None:
        return False
    if not isinstance(exc, _requests.exceptions.ConnectTimeout):
        if not isinstance(exc, _requests.exceptions.ConnectionError):
            return False
        cause = exc.args[0] if exc.args else None
        if isinstance(cause, _MaxRetryError):
            cause = cause.reason
        if not isinstance(cause, _NEVER_SENT_CAUSES):
            return False
    return _is_first_hop(getattr(exc, "request", None), method, url, params)


def _may_resend(method: str, exc: BaseException, url: str, params: Optional[Dict] = None) -> bool:
    """Whether a request sent with ``method`` to ``url`` with ``params`` that failed with ``exc`` may be sent again
    automatically: always for an idempotent method, otherwise only when :func:`_never_sent` holds for ``exc``."""
    return method.upper() in _IDEMPOTENT_METHODS or _never_sent(exc, method, url, params)


def _mark_answered(exc: BaseException) -> None:
    """Record on ``exc`` that a response was received in the attempt that raised it (see :func:`_never_sent`)."""
    try:
        setattr(exc, _ANSWERED_ATTR, True)
    except Exception:
        pass


class HttpClient:
    """Base HTTP client with improved request handling"""

    def __init__(
        self,
        base_url: Optional[str] = None,
        session: Optional[FuturesSession] = None,
        default_headers: Optional[Dict[str, str]] = None,
        allow_insecure_http: Optional[bool] = None,
        user_agent: Optional[str] = None,
        **kwargs,
    ):
        self._allow_insecure_http = allow_insecure_http
        self._base_url = base_url.rstrip("/") if base_url else get_base_url().rstrip("/")
        self._owns_session = not session
        self._session = session or FuturesSession(
            executor=BoundedExecutor(
                bound=kwargs.get("max_queue", DEFAULT_MAX_QUEUE),
                max_workers=kwargs.get("max_workers", DEFAULT_MAX_WORKERS),
            ),
        )
        self._default_headers = dict(default_headers) if default_headers else {}
        self._user_agent = user_agent
        self._default_timeout = kwargs.get("timeout", DEFAULT_TIMEOUT)
        self._pid = os.getpid()
        _judge_session_chain(self._session)

    def _request_headers(
        self,
        extra: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        """Build outbound headers: user_agent default < _default_headers < per-request extra."""
        headers = dict(self._default_headers)
        if self._user_agent and not any(k.lower() == "user-agent" for k in headers):
            headers["User-Agent"] = self._user_agent
        return _merge_headers(headers, extra)

    def _session_for_headers(self) -> Optional[_requests.Session]:
        """The ``requests`` session whose headers, cookies and authentication apply to a request."""
        session: object = self._session
        for _ in range(8):
            inner = getattr(session, "session", None)
            if not isinstance(inner, _requests.Session):
                break
            session = inner
        return session if isinstance(session, _requests.Session) else None

    def _renew_after_fork(self) -> None:
        """Leave the parent process its worker threads, which do not exist here, and its open connections, on which
        both processes would read each other's answers. A session passed in is left as it is."""
        with _RENEW_LOCK:
            if self._pid == os.getpid():
                return  # another thread did it
            if self._owns_session:
                self._session.executor.renew()
                for adapter in self._session.adapters.values():
                    adapter.close()
            self._pid = os.getpid()

    def _send(self, method: str, url: str, headers: Dict[str, str], params: Dict, json, data, files, timeout) -> Response:
        """Send one attempt. With a ``requests`` session, the session's authentication runs once, while the session
        prepares the request, and the prepared request is judged right after it, on the object that is sent. An
        exception raised after a response was received in this attempt (a redirect hop that failed, for example) is
        marked so that the request is not sent again (see :func:`_never_sent`)."""
        if self._pid != os.getpid():
            self._renew_after_fork()
        session = self._session_for_headers()
        _judge_session_chain(self._session)
        kwargs: Dict
        judging: Optional[_Judging] = None
        if session is None:
            kwargs = _unprepared_kwargs(url, headers, self._allow_insecure_http)
        else:
            keyed = _guard.carries_key(headers) or _guard.carries_key(session.headers)
            _guard.requires_direct(url, keyed, self._allow_insecure_http, ValueError)
            may_add_key = _may_add_key_later(session, url)
            if may_add_key:
                _guard.requires_direct(url, True, self._allow_insecure_http, ValueError)
            maybe_keyed = (
                keyed or may_add_key or session.auth is not None or _session_has_key_cookie(session) or session.trust_env
            )
            try:
                direct = _guard.requires_direct(url, maybe_keyed, self._allow_insecure_http, ValueError) is not None
            except ValueError:
                direct = False
            judging = _Judging(session, url, self._allow_insecure_http, direct)
            kwargs = {"auth": judging}
            if direct:
                kwargs["proxies"] = _guard.requests_direct_proxies(url, session)
        try:
            return self._session.request(
                method=method,
                url=url,
                headers=headers,
                params=params,
                json=json,
                data=data,
                files=files,
                timeout=timeout if json or data or files else _limit_connect(timeout, self._default_timeout),
                **kwargs,
            ).result()
        except Exception as exc:
            if judging is not None and judging.answered:
                _mark_answered(exc)
            _refuse_unusable_header(exc, headers)
            _explain_missing_address(exc, url)
            raise

    def request(
        self,
        config: RequestConfig,
        response_handler: Optional[ResponseHandler[T, U]] = None,
    ) -> Union[Response, T]:
        """Make an HTTP request, retrying only transport-level failures.

        The network round-trip is the only thing retried, up to
        ``config.retry_attempts`` sends in all. Response parsing runs once,
        after the loop, so a parse/deserialization error (or an HTTP error
        status) never re-sends the request — retrying a non-idempotent POST on a
        parse failure silently duplicates server-side writes. A request refused
        for plain http (``.code`` ``insecure_http_origin``) is raised at once.

        An idempotent method (GET, HEAD, OPTIONS, PUT, DELETE) is sent again
        after any other failed attempt. Any other method (POST, PATCH) is sent
        again only when the failure proves the request reached no server in
        that attempt: a connect timeout, or a connection that could not be
        opened (refused, or a name that did not resolve), on the first hop,
        before any response was received. A connect failure on a redirect hop
        means a server already answered, so it is raised at once, as is any
        other failure (a read timeout, a connection reset or closed after
        sending, a chunked-encoding or protocol error, an error raised by
        session authentication or by a response hook), because the server may
        already be running the request and would run it twice.

        One status is an exception: after HTTP 429 a GET waits (``Retry-After``,
        at most 60 seconds) and is sent again, unless
        ``config.wait_on_rate_limit`` is False. A write is sent only once.
        """

        url = config.url
        headers = self._request_headers(config.headers)
        params = config.params or {}
        # Don't turn an empty GET configuration into a JSON request body.
        # Keep explicit nonempty payloads and the existing default for writes.
        json = config.json_body or (None if config.method == HttpMethod.GET else {})
        timeout = config.timeout or self._default_timeout
        files = config.files or {}
        data = config.data or {}
        response: Optional[Response] = None
        for attempt in range(config.retry_attempts):
            try:
                response = self._send(config.method.value, url, headers, params, json, data, files, timeout)
                if (
                    response is not None
                    and getattr(response, "status_code", None) == 429
                    and config.method == HttpMethod.GET
                    and config.wait_on_rate_limit
                    and attempt < config.retry_attempts - 1
                ):
                    time.sleep(_rate_limit_delay(response, attempt, config.retry_delay))
                    continue
                break
            except Exception as exc:
                if (
                    getattr(exc, "code", None) == _guard.ERROR_CODE
                    or isinstance(exc, EmptyBaseURLError)
                    or attempt == config.retry_attempts - 1
                    or not _may_resend(config.method.value, exc, url, params)
                ):
                    raise
                time.sleep(config.retry_delay)

        if response_handler:
            return response_handler.parse(response=response)
        return response

    def close(self):
        """Close the client session"""
        self._session.close()


class APIKeyAuth(HttpClient):
    """An ``HttpClient`` that sends ``X-Api-Key`` and ``X-Secret-Key`` with each request. The keys are held by the
    instance, so each client sends its own keys, whichever clients exist in the process or are created at the same
    time on other threads."""

    _fi_api_key: Optional[str] = None
    _fi_secret_key: Optional[str] = None

    def __init__(
        self,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        default_headers: Optional[Dict[str, str]] = None,
        **kwargs,
    ):
        api_key = fi_api_key or os.environ.get(API_KEY_ENVVAR_NAME)
        secret_key = fi_secret_key or os.environ.get(SECRET_KEY_ENVVAR_NAME)
        if api_key is None or secret_key is None:
            raise MissingAuthError(api_key, secret_key)
        api_key, secret_key = _trimmed(api_key), _trimmed(secret_key)
        self._fi_api_key = api_key
        self._fi_secret_key = secret_key

        headers = _merge_headers(
            dict(default_headers) if default_headers else {},
            {
                "X-Api-Key": api_key,
                "X-Secret-Key": secret_key,
            },
        )
        super().__init__(
            base_url=fi_base_url,
            default_headers=headers,
            **kwargs,
        )


class APIKeyManager(APIKeyAuth):
    """A process-wide manager of provider keys. Its own keys come from ``FI_API_KEY`` and ``FI_SECRET_KEY``, read
    each time it is created; without them it raises ``MissingAuthError``, and so does reading its ``headers``. It
    does not take the keys of other clients."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialize()
        return cls._instance

    def __init__(self):
        try:
            super().__init__()
        except MissingAuthError:
            self._fi_api_key = None
            self._fi_secret_key = None
            self._default_headers = {}
            raise

    @property
    def url(self) -> str:
        return get_base_url() + "/model_hub/api-keys"

    @property
    def headers(self) -> dict:
        api_key = getattr(self, "_fi_api_key", None)
        secret_key = getattr(self, "_fi_secret_key", None)
        if api_key is None or secret_key is None:
            raise MissingAuthError(api_key, secret_key)
        return {
            "X-Api-Key": api_key,
            "X-Secret-Key": secret_key,
        }

    def _initialize(self):
        self._api_keys: Dict[ApiKeyName, Optional[str]] = {
            key: os.getenv(key.value) for key in ApiKeyName
        }
        self._set_here: set[ApiKeyName] = set()

    def _key(self, provider: ApiKeyName) -> Optional[str]:
        """The key of ``provider``, an ``ApiKeyName`` or its text. One that was not set when this process-wide
        manager was created is looked up again; a value given to ``set_api_key`` stays, also an empty one."""
        key = self._api_keys.get(provider)
        if key or provider in self._set_here:
            return key
        return os.getenv(getattr(provider, "value", provider), key)

    def get_api_key(self, provider: ApiKeyName) -> Optional[str]:
        if provider not in self._api_keys:
            raise ValueError(f"Provider {provider} not found in API keys")  # noqa: E713
        return self._key(provider)

    def set_api_key(self, provider: ApiKeyName, key: str) -> None:
        self._api_keys[provider] = key
        self._set_here.add(provider)

    def validate_required_keys(self, required_providers: list[ApiKeyName]) -> bool:
        if not required_providers:
            return True

        missing_keys = [
            str(getattr(provider, "value", provider))
            for provider in required_providers
            if not self._key(provider)
        ]

        if missing_keys:
            raise ValueError(f"Missing required API keys: {', '.join(missing_keys)}")
        return True


def _prepare(session: _requests.Session, request: _requests.Request, allow_insecure_http: Optional[bool] = None) -> _requests.PreparedRequest:
    """``session.prepare_request(request)``. A URL ``requests`` cannot read is judged as written first, so a plain
    ``http://`` URL that a key may not be sent to is reported as that refusal."""
    try:
        return session.prepare_request(request)
    except _requests.exceptions.InvalidURL:
        _guard.requires_direct(request.url, True, allow_insecure_http, ValueError)
        raise
    except _requests.exceptions.InvalidHeader as exc:
        _refuse_unusable_header(exc, request.headers or {})
        raise
    except _requests.exceptions.MissingSchema as exc:
        _explain_missing_address(exc, request.url)
        raise


def _session_has_key_cookie(session: _requests.Session) -> bool:
    try:
        return any(_guard.header_name(cookie.name) in ("x-api-key", "x-secret-key") for cookie in session.cookies)
    except Exception:
        return True


class _Judging(_requests.auth.AuthBase):
    """Authentication for a send through a ``requests`` session: it runs the session's own authentication (or the
    ``.netrc`` credentials ``requests`` would use) once, then judges the prepared request (see
    :func:`_judge_prepared`) and registers the redirect check and :func:`_judged_connection_hook`. A response hook
    the authentication registered may send the request again with a key, so plain ``http://`` that a key may not be
    sent to is then refused; a send through ``session.send`` that such a hook makes is judged as it is sent (see
    :class:`_InFlightHook`). ``direct`` says whether the send goes through no proxy;
    when it does not, a keyed plain-http request that a proxy setting would carry is refused. Response hooks added
    to the request after it (the session's, and those given to ``Session.request``, which a session subclass may
    add there) are judged as they are added (see :class:`_JudgedHooks`). ``answered`` becomes True when a response
    to the request (or to one of its redirect hops) is received."""

    def __init__(self, session: _requests.Session, url: str, allow_insecure_http: Optional[bool], direct: bool) -> None:
        self._session = session
        self._url = url
        self._allow = allow_insecure_http
        self._direct = direct
        self.answered = False

    def _on_response(self) -> None:
        self.answered = True

    def __call__(self, request: _requests.PreparedRequest) -> _requests.PreparedRequest:
        _judge_session_sends(self._session)
        auth = self._session.auth
        if auth is None and self._session.trust_env:
            auth = _requests.utils.get_netrc_auth(request.url)
        if isinstance(auth, tuple) and len(auth) == 2:
            auth = _requests.auth.HTTPBasicAuth(*auth)
        if auth is not None:
            request = auth(request)
        if _guard._has_response_hooks((request.hooks or {}).get("response")):
            self._judge_hooked(request)
        keyed, mode = _judge_prepared(self._session, request, self._allow, self._url)
        if mode is not None and not self._direct:
            _guard.refuse_requests_proxy(request.url, dict(self._session.proxies or {}), self._session)
        request.register_hook("response", _guard.requests_redirect_check(keyed, self._allow, self._session))
        request.hooks["response"].insert(0, _judged_connection_hook(self._allow, self._on_response))
        request.hooks["response"] = _JudgedHooks(request.hooks["response"], lambda: self._judge_hooked(request, True), self._allow)
        return request

    def _judge_hooked(self, request: _requests.PreparedRequest, proxy: bool = False) -> None:
        """Judge ``request``, which has a response hook that may send it again with a key, as keyed. With
        ``proxy``, a send that is not direct is refused as well when a proxy of the session would carry it."""
        _guard.requires_direct(self._url, True, self._allow, ValueError)
        mode = _guard.requires_direct(request.url, True, self._allow, ValueError)
        if proxy and mode is not None and not self._direct:
            _guard._refuse_proxy(request.url, dict(self._session.proxies or {}), self._session)


class _JudgedHooks(list):
    """The response hooks of a request :class:`_Judging` judged. ``Session.prepare_request`` adds the session's
    hooks and those given to ``Session.request`` after the authentication ran; when a hook that is not one of the
    SDK's is added, ``judge`` runs first, so a request that may not be sent with a key is refused before it
    connects. Each hook that is not one of the SDK's is held in an :class:`_InFlightHook`, so a send through the
    session that it makes is judged as well."""

    def __init__(self, hooks, judge, allow_insecure_http: Optional[bool] = None) -> None:
        super().__init__(_in_flight_hooks(hooks, allow_insecure_http))
        self._judge = judge
        self._allow = allow_insecure_http

    def _judged(self, hooks) -> list:
        hooks = list(hooks)
        if _guard._has_response_hooks(hooks, foreign_only=True):
            self._judge()
        return _in_flight_hooks(hooks, self._allow)

    def append(self, hook) -> None:
        super().extend(self._judged([hook]))

    def extend(self, hooks) -> None:
        super().extend(self._judged(hooks))

    def insert(self, index, hook) -> None:
        super().insert(index, *self._judged([hook]))

    def __iadd__(self, hooks):
        self.extend(hooks)
        return self


def _judge_prepared(
    session: _requests.Session,
    prepared: _requests.PreparedRequest,
    allow_insecure_http: Optional[bool] = None,
    url: Optional[str] = None,
):
    """``(keyed, mode)`` for ``prepared`` (see ``requires_direct``). ``url`` is the URL as the caller wrote it, judged
    as well as the prepared one. Raises ``ValueError`` (with ``.code``) when the request is refused, including a
    keyed plain-http request that ``session`` would send through a custom adapter."""
    from requests.adapters import HTTPAdapter

    keyed = _guard.carries_key(prepared.headers)
    if url is not None:
        _guard.requires_direct(url, keyed, allow_insecure_http, ValueError)
    mode = _guard.requires_direct(prepared.url, keyed, allow_insecure_http, ValueError)
    if mode is not None and type(session.get_adapter(prepared.url)) is not HTTPAdapter:
        raise _guard.refuse(ValueError, "API keys are not sent over http:// through a custom adapter. Use an https:// base URL.")
    if not keyed:
        _guard.warn_other_token(prepared.url, prepared.headers, allow_insecure_http)
    return keyed, mode


def _send_prepared(
    session: _requests.Session,
    prepared: _requests.PreparedRequest,
    timeout,
    allow_insecure_http: Optional[bool] = None,
    url: Optional[str] = None,
) -> Response:
    """Judge ``prepared`` (see :func:`_judge_prepared`) and send that object with ``session`` as ``Session.request``
    would. A keyed request goes over plain ``http://`` through no proxy, and its redirects are judged the same way
    before they are followed. A send through ``session`` that a response hook of ``prepared`` makes is judged as
    well (see :class:`_InFlightHook`)."""
    keyed, _mode = _judge_prepared(session, prepared, allow_insecure_http, url)
    may_add_key = _may_add_key_later(session, prepared.url, (prepared.hooks or {}).get("response"))
    if may_add_key:
        if url is not None:
            _guard.requires_direct(url, True, allow_insecure_http, ValueError)
        _guard.requires_direct(prepared.url, True, allow_insecure_http, ValueError)
    settings = session.merge_environment_settings(prepared.url, {}, None, None, None)
    if keyed or may_add_key:
        settings["proxies"] = _guard.requests_keyed_proxies(settings.get("proxies"))
    hooks = _in_flight_hooks(prepared.hooks.get("response"), allow_insecure_http)
    prepared.hooks["response"] = hooks
    _judge_session_sends(session)
    hooks.insert(0, _guard.requests_redirect_check(keyed, allow_insecure_http, session))
    hooks.insert(0, _judged_connection_hook(allow_insecure_http))
    try:
        return session.send(prepared, timeout=timeout, allow_redirects=True, **settings)
    except ValueError as exc:
        _refuse_unusable_header(exc, prepared.headers)
        raise


def _may_add_key_later(session: _requests.Session, url: str, hooks=None) -> bool:
    """Whether something that runs after the request is judged may add a key to it: a response hook of the session,
    one of ``hooks`` (the request's response hooks, among them those its authentication registered), or a mounted
    adapter for ``url`` that is not exactly ``HTTPAdapter``. A key added inside a custom adapter cannot be judged,
    and a send through ``session.send`` is judged only while a response hook of a judged request runs on that
    thread, so such a send is judged as keyed. Hook containers are judged by
    their items. The same holds for each redirect hop (see ``requests_redirect_check``)."""
    from requests.adapters import HTTPAdapter

    if _guard._has_response_hooks((session.hooks or {}).get("response")) or _guard._has_response_hooks(hooks):
        return True
    try:
        return type(session.get_adapter(url)) is not HTTPAdapter
    except Exception:
        return True


class _JudgedConnection:
    """Stands in for ``response.connection`` (the adapter that sent the response), so that a request a response hook
    sends again through it (as ``HTTPDigestAuth.handle_401`` does) is judged first: a keyed request to plain
    ``http://`` that may not be sent is refused, and so is one the adapter would send through a proxy (``proxies`` as
    given to that send) or one sent through an adapter that is not exactly ``HTTPAdapter``. Other attributes are the
    adapter's."""

    def __init__(self, adapter, allow_insecure_http: Optional[bool]) -> None:
        self._adapter = adapter
        self._allow = allow_insecure_http

    def send(self, request, **kwargs):
        from requests.adapters import HTTPAdapter
        from requests.utils import select_proxy

        mode = _guard.requires_direct(request.url, _guard.carries_key(request.headers), self._allow, ValueError)
        if mode is not None:
            if select_proxy(request.url, kwargs.get("proxies") or {}):
                raise _guard.refuse(
                    ValueError, "API keys are not sent over http:// through a proxy. Send without a proxy, or use an https:// base URL."
                )
            if type(self._adapter) is not HTTPAdapter:
                raise _guard.refuse(ValueError, "API keys are not sent over http:// through a custom adapter. Use an https:// base URL.")
        response = self._adapter.send(request, **kwargs)
        try:
            response.connection = self
        except Exception:
            pass
        return response

    def __getattr__(self, name):
        return getattr(self._adapter, name)


_IN_FLIGHT = _threading.local()


class _InFlightHook:
    """A response hook of a judged request, called as the hook it holds and returning what that hook returns. While
    it runs, a send that a response hook makes on this thread through a session whose ``send`` is a
    :class:`_JudgedSessionSend` is judged with the hook's ``allow_insecure_http``. It compares equal to the hook it
    holds."""

    __slots__ = ("hook", "allow")

    def __init__(self, hook, allow_insecure_http: Optional[bool]) -> None:
        self.hook = hook
        self.allow = allow_insecure_http

    def __call__(self, *args, **kwargs):
        stack = getattr(_IN_FLIGHT, "allow", None)
        if stack is None:
            stack = _IN_FLIGHT.allow = []
        stack.append(self.allow)
        try:
            return self.hook(*args, **kwargs)
        finally:
            stack.pop()

    def __eq__(self, other) -> bool:
        if isinstance(other, _InFlightHook):
            other = other.hook
        return bool(self.hook == other)

    def __hash__(self) -> int:
        return hash(self.hook)

    def __repr__(self) -> str:
        return repr(self.hook)


def _in_flight_hook(hook, allow_insecure_http: Optional[bool]):
    """``hook`` held in an :class:`_InFlightHook`, unless it is one of the SDK's hooks, already held, or not callable."""
    if not callable(hook) or isinstance(hook, _InFlightHook) or getattr(hook, _guard._OWN_HOOK, False):
        return hook
    return _InFlightHook(hook, allow_insecure_http)


def _in_flight_hooks(hooks, allow_insecure_http: Optional[bool]) -> list:
    """The response hooks ``hooks`` (a hook, or a container of them) as a list, each held by :func:`_in_flight_hook`."""
    if hooks is None:
        return []
    if callable(hooks) and not hasattr(hooks, "__iter__"):
        hooks = [hooks]
    return [_in_flight_hook(hook, allow_insecure_http) for hook in hooks]


class _JudgedSessionSend:
    """Stands in for ``session.send`` on the session object. While an :class:`_InFlightHook` runs on the current
    thread, a send is judged first: a keyed request to plain ``http://`` that may not be sent is refused, and so is
    one that ``Session.send`` would send through a proxy (``proxies`` as given to the send, else the session's
    proxies and, when it trusts the environment, the environment) or through an adapter that is not exactly
    ``HTTPAdapter``. Each send then goes to the ``send`` the session's class has at that time (so a ``send``
    replaced on the class applies), or to the ``send`` set on the session object before this one."""

    def __init__(self, session: _requests.Session, own_send=None) -> None:
        self._session = session
        self._own_send = own_send

    def __call__(self, *args, **kwargs):
        stack = getattr(_IN_FLIGHT, "allow", None)
        if stack:
            request = args[0] if args else kwargs.get("request")
            _judge_hook_send(self._session, request, kwargs, stack[-1])
        if self._own_send is not None:
            return self._own_send(*args, **kwargs)
        return type(self._session).send(self._session, *args, **kwargs)


def _judge_hook_send(session: _requests.Session, request, kwargs: Dict, allow_insecure_http: Optional[bool]) -> None:
    """Judge ``request``, sent through ``session.send`` with ``kwargs`` by a response hook (see
    :class:`_JudgedSessionSend`). Raises ``ValueError`` (with ``.code``) when it is refused."""
    from requests.adapters import HTTPAdapter
    from requests.utils import resolve_proxies, select_proxy

    url = getattr(request, "url", None)
    mode = _guard.requires_direct(url, _guard.carries_key(getattr(request, "headers", None)), allow_insecure_http, ValueError)
    if mode is None:
        return
    if "proxies" in kwargs:
        proxies = kwargs["proxies"] or {}
    else:
        proxies = resolve_proxies(request, session.proxies, session.trust_env)
    if select_proxy(url, proxies):
        raise _guard.refuse(
            ValueError, "API keys are not sent over http:// through a proxy. Send without a proxy, or use an https:// base URL."
        )
    if type(session.get_adapter(url)) is not HTTPAdapter:
        raise _guard.refuse(ValueError, "API keys are not sent over http:// through a custom adapter. Use an https:// base URL.")


def _judge_session_sends(session: _requests.Session) -> None:
    """Put a :class:`_JudgedSessionSend` on ``session.send``. A ``send`` set on the session object itself is held
    and called; otherwise each send goes to the class's ``send`` (a subclass's own included). A session that has
    one keeps it."""
    send = getattr(session, "send", None)
    if send is None or isinstance(send, _JudgedSessionSend):
        return
    try:
        session.send = _JudgedSessionSend(session, vars(session).get("send"))
    except Exception:
        pass


def _judge_session_chain(session: object) -> None:
    """:func:`_judge_session_sends` for ``session`` and each ``requests`` session it wraps as ``.session``."""
    for _ in range(8):
        if isinstance(session, _requests.Session):
            _judge_session_sends(session)
        inner = getattr(session, "session", None)
        if inner is None or inner is session:
            return
        session = inner


def _judged_connection_hook(allow_insecure_http: Optional[bool], on_response=None):
    """A response hook, registered first, that puts a :class:`_JudgedConnection` on ``response.connection``. It calls
    ``on_response`` (when given) first, for each response it sees."""

    def hook(response, *args, **kwargs):
        if on_response is not None:
            on_response()
        connection = getattr(response, "connection", None)
        if connection is not None and not isinstance(connection, _JudgedConnection):
            try:
                response.connection = _JudgedConnection(connection, allow_insecure_http)
            except Exception:
                pass
        return response

    return _guard._own_hook(hook)


def _unprepared_kwargs(url: str, headers: Dict[str, str], allow_insecure_http: Optional[bool]) -> Dict:
    """Extra arguments for a session object that is not a ``requests`` session: judged on ``headers`` alone."""
    keyed = _guard.carries_key(headers)
    if not keyed:
        _guard.warn_other_token(url, headers, allow_insecure_http)
        return {}
    kwargs: Dict = {"hooks": {"response": _guard.requests_redirect_check(keyed, allow_insecure_http)}}
    if _guard.requires_direct(url, keyed, allow_insecure_http, ValueError):
        kwargs["proxies"] = _guard.requests_direct_proxies(url)
    return kwargs
