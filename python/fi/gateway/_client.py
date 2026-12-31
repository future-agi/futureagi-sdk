"""Public AgentCC and AsyncAgentCC client classes."""

from __future__ import annotations

import contextvars
import math
import os
import threading
import weakref
from collections.abc import Callable
from typing import Any, TypeVar

from fi.gateway._constants import (
    AGENTCC_PARAM_TO_HEADER,
    DEFAULT_MAX_RETRIES,
    HEADER_SESSION_ID,
    NOT_GIVEN,
)
from fi.gateway._env import clean_api_key, clean_base_url, env_api_key, env_base_url


def _timeout_of_a_copy(timeout: Any, client_timeout: Any) -> Any:
    """The timeout of a client made by ``with_options()``: a number keeps the client's own connect limit."""
    if timeout is NOT_GIVEN:
        return client_timeout
    from fi.gateway._utils import parse_timeout
    from fi.utils._timeouts import for_call

    return for_call(parse_timeout(timeout), parse_timeout(client_timeout))


class AgentCC:
    """Synchronous client for the AgentCC LLM Gateway.

    Usage::

        from fi.gateway import AgentCC

        client = AgentCC(api_key="sk-...", base_url="https://gateway.example.com")
        response = client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": "Hello"}],
        )

    ``allow_insecure_http``: ``True`` lets the client send its key to a plain ``http://`` URL whose host is not
    loopback (``localhost``, ``127.0.0.0/8`` and ``::1`` need no opt-in). ``None`` (the default) turns the opt-in on
    when ``FI_ALLOW_INSECURE_HTTP`` is ``1``; any other argument value (such as ``False``) turns it off. Without the opt-in, such a request raises
    ``AgentCCError`` with ``.code`` ``"insecure_http_origin"`` before a connection is made. The opt-in does not unlock
    a host written with userinfo, non-ASCII characters, ``%``, a trailing dot, or an IPv4 address in a short, hex or
    octal form. A keyed plain ``http://`` request goes through no proxy; with an ``http_client`` passed in, it is
    refused unless the transport that client selects for the URL goes through no proxy, and a client whose transport
    is ``httpx.MockTransport``, ``WSGITransport`` or ``ASGITransport`` is not checked.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | Any | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        default_headers: dict[str, str] | None = None,
        default_query: dict[str, str] | None = None,
        session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        config: Any = None,
        callbacks: list[Any] | None = None,
        http_client: Any = None,
        drop_params: bool = False,
        retry_policy: Any = None,
        redact_messages: bool = False,
        pre_call_rules: list[Callable] | None = None,
        modify_params: bool = False,
        enable_json_schema_validation: bool = False,
        allow_insecure_http: bool | None = None,
    ) -> None:
        from fi.gateway._exceptions import AgentCCError

        self._api_key = clean_api_key(api_key or env_api_key())
        if not self._api_key:
            raise AgentCCError(
                "api_key is required. Pass it as a parameter or set the FI_GATEWAY_API_KEY "
                "(or AGENTCC_API_KEY) environment variable."
            )

        self._base_url = clean_base_url(base_url or env_base_url())
        if not self._base_url:
            raise AgentCCError(
                "base_url is required. Pass it as a parameter or set the FI_GATEWAY_URL "
                "(or AGENTCC_BASE_URL) environment variable."
            )

        self._timeout = timeout
        self._max_retries = max_retries
        self._default_headers = default_headers
        self._default_query = default_query
        self._session_id = session_id
        self._metadata = metadata
        self._config = config
        self._callbacks = callbacks
        self._http_client = http_client
        self._drop_params = drop_params
        self._retry_policy = retry_policy
        self._redact_messages = redact_messages
        self._pre_call_rules = pre_call_rules
        self._modify_params = modify_params
        self._enable_json_schema_validation = enable_json_schema_validation
        self._allow_insecure_http = allow_insecure_http

        self._base_client: Any = None
        self._chat: Any = None
        self._models: Any = None
        self._batches: Any = None
        self._embeddings: Any = None
        self._images: Any = None
        self._audio: Any = None
        self._completions: Any = None
        self._moderations: Any = None
        self._rerank: Any = None
        self._responses: Any = None
        self._files: Any = None
        self._lock = threading.Lock()
        self._user_copied = False
        self._current_cost: float = 0.0
        self._cost_lock = threading.Lock()
        # The active session lives in a ContextVar: each thread and each asyncio task sees its own.
        self._session_var: contextvars.ContextVar[Any] = contextvars.ContextVar(f"agentcc_session_{id(self)}", default=None)
        # The clients this one was made from with `with_options()`, nearest first. Weak: a session
        # that is entered keeps its own client alive.
        self._copied_from: tuple[weakref.ref[Any], ...] = ()

    @property
    def _active_session(self) -> Any:
        """The session entered in the current thread or task, or None. A copy made by
        `with_options()` is in the session of the client it was made from unless it has its own."""
        from fi.gateway._session import active_session

        return active_session(self)

    @_active_session.setter
    def _active_session(self, session: Any) -> None:
        self._session_var.set(session)

    @property
    def redact_messages(self) -> bool:
        """Whether callbacks, and what records through them, get requests and answers without their
        texts and files, on every endpoint. The request that is sent and your answer do not change."""
        return self._redact_messages

    @redact_messages.setter
    def redact_messages(self, value: bool) -> None:
        self._redact_messages = value

    def session(
        self,
        session_id: str | None = None,
        name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        """Create a session context whose id, name and path are sent with chat, completions, responses, audio and
        ``files.create`` calls made in it. Embeddings, images, moderations, rerank and the other calls do not
        send them.

        ``metadata`` stays local, on the ``Session``, and is not sent to the gateway.

        Usage::

            with client.session(name="research") as sess:
                sess.step("search")
                client.chat.completions.create(...)
        """
        from fi.gateway._session import SessionContext

        return SessionContext(self, session_id=session_id, name=name, metadata=metadata)

    # For a client made by ``with_options()``: the base client whose pool it uses, and the process it was made in.
    _shared_from: tuple[Any, int] | None = None

    def _get_base_client(self) -> Any:
        if self._base_client is None:
            from fi.gateway._base_client import SyncBaseClient

            base_client = SyncBaseClient(
                api_key=self._api_key,
                base_url=self._base_url,
                timeout=self._timeout,
                max_retries=self._max_retries,
                default_headers=self._default_headers,
                default_query=self._default_query,
                session_id=self._session_id,
                metadata=self._metadata,
                config=self._config,
                callbacks=self._callbacks,
                http_client=self._http_client,
                retry_policy=self._retry_policy,
                allow_insecure_http=self._allow_insecure_http,
            )
            base_client._owner = self  # lets responses update the active session
            if self._shared_from is not None:
                base_client._shared_from, base_client._pid = self._shared_from
            self._base_client = base_client
        return self._base_client

    @property
    def chat(self) -> Any:
        if self._chat is None:
            with self._lock:
                if self._chat is None:
                    from fi.gateway.resources.chat import Chat

                    self._chat = Chat(self)
        return self._chat

    @property
    def models(self) -> Any:
        if self._models is None:
            with self._lock:
                if self._models is None:
                    from fi.gateway.resources.models import Models

                    self._models = Models(self)
        return self._models

    @property
    def batches(self) -> Any:
        if self._batches is None:
            with self._lock:
                if self._batches is None:
                    from fi.gateway.resources.batches import Batches

                    self._batches = Batches(self)
        return self._batches

    @property
    def embeddings(self) -> Any:
        if self._embeddings is None:
            with self._lock:
                if self._embeddings is None:
                    from fi.gateway.resources.embeddings import Embeddings

                    self._embeddings = Embeddings(self)
        return self._embeddings

    @property
    def images(self) -> Any:
        if self._images is None:
            with self._lock:
                if self._images is None:
                    from fi.gateway.resources.images import Images

                    self._images = Images(self)
        return self._images

    @property
    def audio(self) -> Any:
        if self._audio is None:
            with self._lock:
                if self._audio is None:
                    from fi.gateway.resources.audio import Audio

                    self._audio = Audio(self)
        return self._audio

    @property
    def completions(self) -> Any:
        if self._completions is None:
            with self._lock:
                if self._completions is None:
                    from fi.gateway.resources.completions import Completions

                    self._completions = Completions(self)
        return self._completions

    @property
    def moderations(self) -> Any:
        if self._moderations is None:
            with self._lock:
                if self._moderations is None:
                    from fi.gateway.resources.moderations import Moderations

                    self._moderations = Moderations(self)
        return self._moderations

    @property
    def rerank(self) -> Any:
        if self._rerank is None:
            with self._lock:
                if self._rerank is None:
                    from fi.gateway.resources.rerank import Rerank

                    self._rerank = Rerank(self)
        return self._rerank

    @property
    def responses(self) -> Any:
        if self._responses is None:
            with self._lock:
                if self._responses is None:
                    from fi.gateway.resources.responses import Responses

                    self._responses = Responses(self)
        return self._responses

    @property
    def files(self) -> Any:
        if self._files is None:
            with self._lock:
                if self._files is None:
                    from fi.gateway.resources.files import Files

                    self._files = Files(self)
        return self._files

    @property
    def current_cost(self) -> float:
        """Cumulative cost across all API calls."""
        return self._current_cost

    def _track_cost(self, cost: float) -> float | None:
        """Add cost from a completed request when finite and non-negative."""
        if isinstance(cost, bool) or not math.isfinite(cost) or cost < 0:
            return None
        with self._cost_lock:
            self._current_cost += cost
            return self._current_cost

    def reset_cost(self) -> None:
        """Reset the cumulative cost tracker to zero."""
        with self._cost_lock:
            self._current_cost = 0.0

    def with_options(
        self,
        *,
        timeout: Any = NOT_GIVEN,
        max_retries: Any = NOT_GIVEN,
        extra_headers: dict[str, str] | None = None,
        extra_query: dict[str, str] | None = None,
        session_id: Any = NOT_GIVEN,
        metadata: Any = NOT_GIVEN,
        trace_id: Any = NOT_GIVEN,
        drop_params: Any = NOT_GIVEN,
    ) -> AgentCC:
        """Return a new client with merged configuration, sharing the connection pool.

        Inside a `session()` block of this client the new one is in that session too, unless it has a
        session or a ``session_id`` of its own.

        ``extra_headers`` replace the parent's ``default_headers`` whatever the case of the name, as
        on a request: ``{"cache-control": ...}`` replaces a ``Cache-Control`` default."""
        from fi.gateway._base_client import _put_header, _put_headers

        new_headers = dict(self._default_headers or {})
        _put_headers(new_headers, extra_headers)
        if trace_id is not NOT_GIVEN and trace_id is not None:
            _put_header(new_headers, AGENTCC_PARAM_TO_HEADER["trace_id"], str(trace_id))

        new_query = dict(self._default_query or {})
        if extra_query:
            new_query.update(extra_query)

        new = _blank_copy(self)
        AgentCC.__init__(
            new,
            api_key=self._api_key,
            base_url=self._base_url,
            timeout=_timeout_of_a_copy(timeout, self._timeout),
            max_retries=max_retries if max_retries is not NOT_GIVEN else self._max_retries,
            default_headers=new_headers or None,
            default_query=new_query or None,
            session_id=session_id if session_id is not NOT_GIVEN else self._session_id,
            metadata=metadata if metadata is not NOT_GIVEN else self._metadata,
            config=self._config,
            callbacks=self._callbacks,
            http_client=self._http_client,
            drop_params=drop_params if drop_params is not NOT_GIVEN else self._drop_params,
            pre_call_rules=self._pre_call_rules,
            modify_params=self._modify_params,
            enable_json_schema_validation=self._enable_json_schema_validation,
            allow_insecure_http=self._allow_insecure_http,
            retry_policy=self._retry_policy,
            redact_messages=self._redact_messages,
        )
        # The URL is already cleaned; cleaning it again in __init__ would remove a second /v1
        # (https://h/x/v1/v1 -> https://h/x/v1 -> https://h/x). The base client is built lazily, so
        # setting it here is enough.
        new._base_url = self._base_url
        # Share the connection pool only: timeout, retries, headers, session and metadata
        # live on the base client, so the new client needs its own.
        new._shared_from = self._shared_from
        if self._base_client is not None:
            new._http_client = self._base_client._ensure_client()
            new._shared_from = (self._base_client, os.getpid())
        if session_id is NOT_GIVEN and all(name.lower() != HEADER_SESSION_ID for name in new_headers):
            new._copied_from = (weakref.ref(self), *(ref for ref in self._copied_from if ref() is not None))
        new._user_copied = True
        return new

    def close(self) -> None:
        """Close the HTTP connection pool, when this client owns one. A client made by
        `with_options()` shares its parent's pool (the base client knows, and leaves a shared or
        injected pool alone); a copy made before the parent's first request has a pool of its own."""
        if self._base_client is not None:
            self._base_client.close()

    def __enter__(self) -> AgentCC:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"AgentCC(base_url={self._base_url!r}, api_key={_end_of(self._api_key)!r})"


class AsyncAgentCC:
    """Asynchronous client for the AgentCC LLM Gateway.

    Usage::

        from fi.gateway import AsyncAgentCC

        client = AsyncAgentCC(api_key="sk-...", base_url="https://gateway.example.com")
        response = await client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": "Hello"}],
        )

    ``allow_insecure_http``: ``True`` lets the client send its key to a plain ``http://`` URL whose host is not
    loopback (``localhost``, ``127.0.0.0/8`` and ``::1`` need no opt-in). ``None`` (the default) turns the opt-in on
    when ``FI_ALLOW_INSECURE_HTTP`` is ``1``; any other argument value (such as ``False``) turns it off. Without the opt-in, such a request raises
    ``AgentCCError`` with ``.code`` ``"insecure_http_origin"`` before a connection is made. The opt-in does not unlock
    a host written with userinfo, non-ASCII characters, ``%``, a trailing dot, or an IPv4 address in a short, hex or
    octal form. A keyed plain ``http://`` request goes through no proxy; with an ``http_client`` passed in, it is
    refused unless the transport that client selects for the URL goes through no proxy, and a client whose transport
    is ``httpx.MockTransport``, ``WSGITransport`` or ``ASGITransport`` is not checked.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | Any | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        default_headers: dict[str, str] | None = None,
        default_query: dict[str, str] | None = None,
        session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        config: Any = None,
        callbacks: list[Any] | None = None,
        http_client: Any = None,
        drop_params: bool = False,
        retry_policy: Any = None,
        redact_messages: bool = False,
        pre_call_rules: list[Callable] | None = None,
        modify_params: bool = False,
        enable_json_schema_validation: bool = False,
        allow_insecure_http: bool | None = None,
    ) -> None:
        from fi.gateway._exceptions import AgentCCError

        self._api_key = clean_api_key(api_key or env_api_key())
        if not self._api_key:
            raise AgentCCError(
                "api_key is required. Pass it as a parameter or set the FI_GATEWAY_API_KEY "
                "(or AGENTCC_API_KEY) environment variable."
            )

        self._base_url = clean_base_url(base_url or env_base_url())
        if not self._base_url:
            raise AgentCCError(
                "base_url is required. Pass it as a parameter or set the FI_GATEWAY_URL "
                "(or AGENTCC_BASE_URL) environment variable."
            )

        self._timeout = timeout
        self._max_retries = max_retries
        self._default_headers = default_headers
        self._default_query = default_query
        self._session_id = session_id
        self._metadata = metadata
        self._config = config
        self._callbacks = callbacks
        self._http_client = http_client
        self._drop_params = drop_params
        self._retry_policy = retry_policy
        self._redact_messages = redact_messages
        self._pre_call_rules = pre_call_rules
        self._modify_params = modify_params
        self._enable_json_schema_validation = enable_json_schema_validation
        self._allow_insecure_http = allow_insecure_http

        self._base_client: Any = None
        self._chat: Any = None
        self._models: Any = None
        self._batches: Any = None
        self._embeddings: Any = None
        self._images: Any = None
        self._audio: Any = None
        self._completions: Any = None
        self._moderations: Any = None
        self._rerank: Any = None
        self._responses: Any = None
        self._files: Any = None
        self._lock = threading.Lock()
        self._user_copied = False
        self._current_cost: float = 0.0
        self._cost_lock = threading.Lock()
        # The active session lives in a ContextVar: each thread and each asyncio task sees its own.
        self._session_var: contextvars.ContextVar[Any] = contextvars.ContextVar(f"agentcc_session_{id(self)}", default=None)
        # The clients this one was made from with `with_options()`, nearest first. Weak: a session
        # that is entered keeps its own client alive.
        self._copied_from: tuple[weakref.ref[Any], ...] = ()

    @property
    def _active_session(self) -> Any:
        """The session entered in the current thread or task, or None. A copy made by
        `with_options()` is in the session of the client it was made from unless it has its own."""
        from fi.gateway._session import active_session

        return active_session(self)

    @_active_session.setter
    def _active_session(self, session: Any) -> None:
        self._session_var.set(session)

    @property
    def redact_messages(self) -> bool:
        """Whether callbacks, and what records through them, get requests and answers without their
        texts and files, on every endpoint. The request that is sent and your answer do not change."""
        return self._redact_messages

    @redact_messages.setter
    def redact_messages(self, value: bool) -> None:
        self._redact_messages = value

    def session(
        self,
        session_id: str | None = None,
        name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        """Create a session context whose id, name and path are sent with chat, completions, responses, audio and
        ``files.create`` calls made in it. Embeddings, images, moderations, rerank and the other calls do not
        send them.

        ``metadata`` stays local, on the ``Session``, and is not sent to the gateway.

        Usage::

            async with client.session(name="research") as sess:
                sess.step("search")
                await client.chat.completions.create(...)
        """
        from fi.gateway._session import SessionContext

        return SessionContext(self, session_id=session_id, name=name, metadata=metadata)

    def _get_base_client(self) -> Any:
        if self._base_client is None:
            from fi.gateway._base_client import AsyncBaseClient

            self._base_client = AsyncBaseClient(
                api_key=self._api_key,
                base_url=self._base_url,
                timeout=self._timeout,
                max_retries=self._max_retries,
                default_headers=self._default_headers,
                default_query=self._default_query,
                session_id=self._session_id,
                metadata=self._metadata,
                config=self._config,
                callbacks=self._callbacks,
                http_client=self._http_client,
                retry_policy=self._retry_policy,
                allow_insecure_http=self._allow_insecure_http,
            )
            self._base_client._owner = self  # lets responses update the active session
        return self._base_client

    @property
    def chat(self) -> Any:
        if self._chat is None:
            with self._lock:
                if self._chat is None:
                    from fi.gateway.resources.chat import AsyncChat

                    self._chat = AsyncChat(self)
        return self._chat

    @property
    def models(self) -> Any:
        if self._models is None:
            with self._lock:
                if self._models is None:
                    from fi.gateway.resources.models import AsyncModels

                    self._models = AsyncModels(self)
        return self._models

    @property
    def batches(self) -> Any:
        if self._batches is None:
            with self._lock:
                if self._batches is None:
                    from fi.gateway.resources.batches import AsyncBatches

                    self._batches = AsyncBatches(self)
        return self._batches

    @property
    def embeddings(self) -> Any:
        if self._embeddings is None:
            with self._lock:
                if self._embeddings is None:
                    from fi.gateway.resources.embeddings import AsyncEmbeddings

                    self._embeddings = AsyncEmbeddings(self)
        return self._embeddings

    @property
    def images(self) -> Any:
        if self._images is None:
            with self._lock:
                if self._images is None:
                    from fi.gateway.resources.images import AsyncImages

                    self._images = AsyncImages(self)
        return self._images

    @property
    def audio(self) -> Any:
        if self._audio is None:
            with self._lock:
                if self._audio is None:
                    from fi.gateway.resources.audio import AsyncAudio

                    self._audio = AsyncAudio(self)
        return self._audio

    @property
    def completions(self) -> Any:
        if self._completions is None:
            with self._lock:
                if self._completions is None:
                    from fi.gateway.resources.completions import AsyncCompletions

                    self._completions = AsyncCompletions(self)
        return self._completions

    @property
    def moderations(self) -> Any:
        if self._moderations is None:
            with self._lock:
                if self._moderations is None:
                    from fi.gateway.resources.moderations import AsyncModerations

                    self._moderations = AsyncModerations(self)
        return self._moderations

    @property
    def rerank(self) -> Any:
        if self._rerank is None:
            with self._lock:
                if self._rerank is None:
                    from fi.gateway.resources.rerank import AsyncRerank

                    self._rerank = AsyncRerank(self)
        return self._rerank

    @property
    def responses(self) -> Any:
        if self._responses is None:
            with self._lock:
                if self._responses is None:
                    from fi.gateway.resources.responses import AsyncResponses

                    self._responses = AsyncResponses(self)
        return self._responses

    @property
    def files(self) -> Any:
        if self._files is None:
            with self._lock:
                if self._files is None:
                    from fi.gateway.resources.files import AsyncFiles

                    self._files = AsyncFiles(self)
        return self._files

    @property
    def current_cost(self) -> float:
        """Cumulative cost across all API calls."""
        return self._current_cost

    def _track_cost(self, cost: float) -> float | None:
        """Add cost from a completed request when finite and non-negative."""
        if isinstance(cost, bool) or not math.isfinite(cost) or cost < 0:
            return None
        with self._cost_lock:
            self._current_cost += cost
            return self._current_cost

    def reset_cost(self) -> None:
        """Reset the cumulative cost tracker to zero."""
        with self._cost_lock:
            self._current_cost = 0.0

    def with_options(
        self,
        *,
        timeout: Any = NOT_GIVEN,
        max_retries: Any = NOT_GIVEN,
        extra_headers: dict[str, str] | None = None,
        extra_query: dict[str, str] | None = None,
        session_id: Any = NOT_GIVEN,
        metadata: Any = NOT_GIVEN,
        trace_id: Any = NOT_GIVEN,
        drop_params: Any = NOT_GIVEN,
    ) -> AsyncAgentCC:
        """See `AgentCC.with_options`."""
        from fi.gateway._base_client import _put_header, _put_headers

        new_headers = dict(self._default_headers or {})
        _put_headers(new_headers, extra_headers)
        if trace_id is not NOT_GIVEN and trace_id is not None:
            _put_header(new_headers, AGENTCC_PARAM_TO_HEADER["trace_id"], str(trace_id))

        new_query = dict(self._default_query or {})
        if extra_query:
            new_query.update(extra_query)

        new = _blank_copy(self)
        AsyncAgentCC.__init__(
            new,
            api_key=self._api_key,
            base_url=self._base_url,
            timeout=_timeout_of_a_copy(timeout, self._timeout),
            max_retries=max_retries if max_retries is not NOT_GIVEN else self._max_retries,
            default_headers=new_headers or None,
            default_query=new_query or None,
            session_id=session_id if session_id is not NOT_GIVEN else self._session_id,
            metadata=metadata if metadata is not NOT_GIVEN else self._metadata,
            config=self._config,
            callbacks=self._callbacks,
            http_client=self._http_client,
            drop_params=drop_params if drop_params is not NOT_GIVEN else self._drop_params,
            pre_call_rules=self._pre_call_rules,
            modify_params=self._modify_params,
            enable_json_schema_validation=self._enable_json_schema_validation,
            allow_insecure_http=self._allow_insecure_http,
            retry_policy=self._retry_policy,
            redact_messages=self._redact_messages,
        )
        new._base_url = self._base_url  # already cleaned; see AgentCC.with_options
        if self._base_client is not None:
            new._http_client = self._base_client._ensure_client()
        if session_id is NOT_GIVEN and all(name.lower() != HEADER_SESSION_ID for name in new_headers):
            new._copied_from = (weakref.ref(self), *(ref for ref in self._copied_from if ref() is not None))
        new._user_copied = True
        return new

    async def aclose(self) -> None:
        """See `AgentCC.close`."""
        if self._base_client is not None:
            await self._base_client.aclose()

    async def __aenter__(self) -> AsyncAgentCC:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()

    def __repr__(self) -> str:
        return f"AsyncAgentCC(base_url={self._base_url!r}, api_key={_end_of(self._api_key)!r})"


def _end_of(key: str) -> str:
    """What a printed client shows of its key: enough to tell one key from another, and nothing of a short key."""
    return f"...{key[-4:]}" if len(key) > 14 else "***"


_Client = TypeVar("_Client")


def _blank_copy(client: _Client) -> _Client:
    """An object of the client's class with its attributes, for `__init__` of the base class to set up. The
    class's own `__init__` is not called: a subclass may take other arguments."""
    copy = object.__new__(type(client))
    copy.__dict__.update(client.__dict__)
    return copy
