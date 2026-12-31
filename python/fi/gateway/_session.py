"""Session tracking and context management for the AgentCC SDK."""

from __future__ import annotations

import contextvars
import math
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fi.gateway._client import AsyncAgentCC, AgentCC


@dataclass
class Session:
    """Manages session state across multiple requests.

    Tracks a hierarchical path through a workflow, accumulates cost and token
    counts, and sends its id to the gateway (``x-agentcc-session-id``).

    Args:
        session_id: Unique identifier. Auto-generated UUID if not provided.
        name: Optional human-readable label for the session. It stays local (``Session.name``) and is
            not sent to the gateway; the first request made with a name set logs a warning saying so.
        path: Hierarchical path, starts at ``/``. It stays local (``Session.path``) and is not sent to
            the gateway; the first request made below ``/`` logs a warning saying so.
        metadata: Arbitrary key-value metadata (kept locally, not sent; use ``request_metadata``
            for metadata the gateway records).
    """

    session_id: str = ""
    name: str | None = None
    path: str = "/"
    metadata: dict[str, Any] = field(default_factory=dict)

    # Internal tracking (not part of __init__)
    _total_cost: float = field(default=0.0, init=False, repr=False)
    _request_count: int = field(default=0, init=False, repr=False)
    _total_tokens: int = field(default=0, init=False, repr=False)
    _steps: list[str] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.session_id:
            self.session_id = uuid.uuid4().hex

    def step(self, name: str) -> None:
        """Push a step onto the path.

        If the current path is ``/research``, calling ``step("summarize")``
        makes it ``/research/summarize``.
        """
        self._steps.append(name)
        if self.path == "/":
            self.path = f"/{name}"
        else:
            self.path = f"{self.path}/{name}"

    def reset_path(self) -> None:
        """Reset the path back to ``/`` and clear all steps."""
        self.path = "/"
        self._steps.clear()

    def to_headers(self) -> dict[str, str]:
        """Convert session state to HTTP headers.

        Returns:
            ``{"x-agentcc-session-id": session_id}``, the one session header the gateway reads.

        ``name``, ``path`` and ``metadata`` stay on the session for your own use but are not sent:
        the gateway reads no ``x-agentcc-session-name``, ``x-agentcc-session-path`` or
        ``x-agentcc-metadata-{key}`` header. Each logs a warning the first time it would have been.
        """
        from fi.gateway._header_contract import warn_not_sent

        if self.name is not None:
            warn_not_sent(
                "session name",
                "x-agentcc-session-name",
                "The name stays local, on the Session (Session.name).",
            )
        if self.path != "/":
            warn_not_sent(
                "session path (Session.step)",
                "x-agentcc-session-path",
                "The path stays local, on the Session (Session.path).",
            )
        if self.metadata:
            warn_not_sent(
                "session metadata",
                "x-agentcc-metadata-{key}",
                "request_metadata (sent as the x-agentcc-metadata JSON header) is the metadata the gateway reads.",
            )
        return {"x-agentcc-session-id": self.session_id}

    def track_request(self, cost: float = 0.0, tokens: int = 0) -> None:
        """Update internal counters after a completed request.

        Args:
            cost: Cost of the request in dollars. Non-finite or negative values are ignored.
            tokens: Number of tokens consumed.
        """
        if not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0:
            self._total_cost += cost
        self._total_tokens += tokens
        self._request_count += 1

    @property
    def total_cost(self) -> float:
        """Cumulative cost across all tracked requests."""
        return self._total_cost

    @property
    def request_count(self) -> int:
        """Number of tracked requests."""
        return self._request_count

    @property
    def total_tokens(self) -> int:
        """Cumulative token count across all tracked requests."""
        return self._total_tokens


def active_session(client: Any) -> Session | None:
    """The session `client` is in, else the one of the nearest client it was copied from."""
    session = client._session_var.get()
    for ref in client._copied_from:
        if session is not None:
            break
        source = ref()
        session = source._session_var.get() if source is not None else None
    return session


class SessionContext:
    """Context manager that binds a :class:`Session` to a client.

    While entered, the session is the client's ``_active_session`` for the current thread or
    asyncio task only; exiting restores whatever was active before (an outer session, or none).
    Supports both sync (``with``) and async (``async with``) usage.

    Usage::

        with client.session(name="research") as sess:
            sess.step("search")
            client.chat.completions.create(...)  # sends x-agentcc-session-id; the name stays local
    """

    def __init__(
        self,
        client: AgentCC | AsyncAgentCC,
        *,
        session_id: str | None = None,
        name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self._client = client
        self._session = Session(
            session_id=session_id or "",
            name=name,
            metadata=metadata or {},
        )
        self._tokens: list[contextvars.Token[Any]] = []  # one per block entered, for nested use

    # The client's active session is a ContextVar, so two threads or asyncio tasks sharing one
    # client each see the session they entered, and leaving a nested session restores the outer one.

    def _enter(self) -> Session:
        self._tokens.append(self._client._session_var.set(self._session))  # type: ignore[attr-defined]
        return self._session

    def _exit(self) -> None:
        if self._tokens:
            self._client._session_var.reset(self._tokens.pop())  # type: ignore[attr-defined]

    def _report(self, event: str, *args: Any) -> None:
        self._client._get_base_client()._dispatch_callback(event, self._session, *args)

    # --- Sync context manager ---

    def __enter__(self) -> Session:
        session = self._enter()
        self._report("on_session_start")
        return session

    def __exit__(self, *args: Any) -> None:
        self._exit()
        session = self._session
        self._report("on_session_end", session.total_cost, session.request_count, session.total_tokens)

    # --- Async context manager ---

    async def __aenter__(self) -> Session:
        return self.__enter__()

    async def __aexit__(self, *args: Any) -> None:
        self.__exit__()
