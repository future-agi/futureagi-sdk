"""Verified leaf reads through the isolated F12 consumption facade, and skill writes.

Writes call the generated skills operations directly on the platform client's
transport (never through `client.skills`, which can be replaced), build every request
body here, and are never retried automatically. No request on the write path follows a
redirect: a 3xx answer raises `APIError`. Labels the skill protects are never moved by
these methods: they raise `ProtectedLabelError` instead, whose message says where
protected labels move. The public methods take only their declared arguments; anything
else raises `TypeError` before any request. Each method captures the client's base URL,
credentials and workspace (or its absence) when it starts; every request it sends,
including each retry and list page, must go to that scope with exactly its own query,
or the method raises `FutureAGIError` before sending it. A platform client cannot write
when its HTTP client has its own auth or default query parameters, or when it or its
HTTP client has a default `Idempotency-Key` header: the method raises `TypeError` before
any request.
"""

from __future__ import annotations

import hashlib
from typing import Any, Callable, Mapping, Optional, Sequence

import httpx

from fi.context.client import (
    AsyncSnapshotClient,
    AsyncSnapshotSource,
    SnapshotClient,
    SnapshotSource,
)
from fi.context.snapshot import ResolutionLease, SnapshotIdentity
from fi.context.source import AsyncConsumptionSource, ConsumptionSource
from fi.platform import AsyncClient, Client, ContextAuth, FutureAGIError

from . import _write

# Headers that say whom a request acts as. Only a digest of their values is kept.
_IDENTITY_HEADERS = ("authorization", "x-api-key", "x-secret-key")
_SCOPE_CHANGED = (
    "The client's base URL, credentials or workspace changed during this skill call;"
    " it stopped before sending its next request."
)
_QUERY_CHANGED = (
    "A skill request no longer carried exactly its own query (such as after a default"
    " query parameter was added to the HTTP client); it was not sent."
)
_OWN_AUTH = "A skill write cannot use an HTTP client with its own authentication."
_DEFAULT_IDEMPOTENCY_KEY = (
    "A default Idempotency-Key header cannot be used with skill writes, which are sent once."
)


def _scope(request: httpx.Request) -> tuple[Any, ...]:
    """Where `request` goes and as whom: scheme, host and port, a digest of its
    credential headers, and its workspace header values (empty when it has none)."""
    identity = hashlib.sha256()
    for name in _IDENTITY_HEADERS:
        for value in request.headers.get_list(name):
            identity.update(f"{name}\n{value}\n".encode())
    workspace = tuple(request.headers.get_list("x-workspace-id"))
    url = request.url
    return url.scheme, url.host, url.port, identity.hexdigest(), workspace


class _ScopedTransport:
    """The platform transport, held to the scope one high-level call started in.

    The scope is read once, from a request built (not sent) the way the transport builds
    them. Every request the call sends is checked immediately before it goes out.
    """

    def __init__(self, transport: Any) -> None:
        self._transport = transport
        # The error a before_send check raised: that request was never sent.
        self.stopped: Optional[BaseException] = None
        self._base_url = transport.config.base_url
        probe = transport._http.build_request(
            "GET", self._base_url + "/", headers=transport.config.headers()
        )
        self._scope = _scope(probe)

    def _check(
        self, query: Optional[Mapping[str, Any]]
    ) -> Callable[[httpx.Request], None]:
        expected = sorted(httpx.QueryParams(query or {}).multi_items())

        def before_send(request: httpx.Request) -> None:
            error = None
            if (
                self._transport.config.base_url != self._base_url
                or _scope(request) != self._scope
            ):
                error = FutureAGIError(_SCOPE_CHANGED)
            elif sorted(request.url.params.multi_items()) != expected:
                error = FutureAGIError(_QUERY_CHANGED)
            if error is not None:
                self.stopped = error
                raise error

        return before_send

    def call(self, op: Any, *, query: Any = None, **kwargs: Any) -> Any:
        return self._transport.call(
            op, query=query, before_send=self._check(query), **kwargs
        )

    async def acall(self, op: Any, *, query: Any = None, **kwargs: Any) -> Any:
        return await self._transport.acall(
            op, query=query, before_send=self._check(query), **kwargs
        )


def _write_transport(platform: Any) -> Any:
    if platform is None:
        raise TypeError("A custom SnapshotSource cannot write; pass a platform Client")
    if isinstance(platform._transport.config.auth, ContextAuth):
        raise TypeError(
            "Skill writes need API-key authentication; a ContextAuth client cannot write"
        )
    http = platform._transport._http
    # An httpx auth flow (such as DigestAuth) may send a request again within one send.
    if http.auth is not None:
        raise TypeError(_OWN_AUTH)
    # httpx merges a client's default query parameters into every request, so a default
    # filter (such as a tag) could hide an existing skill from the pre-read.
    if len(http.params) > 0:
        raise TypeError("skill writes need a client without default query parameters")
    defaults = [*(platform._transport.config.default_headers or {}), *http.headers.keys()]
    if any(name.lower() == "idempotency-key" for name in defaults):
        raise TypeError(_DEFAULT_IDEMPOTENCY_KEY)
    return _ScopedTransport(platform._transport)


def _set_labels_args(
    name: str,
    version: int,
    labels: Sequence[str],
    expected_release_revision: Optional[int],
    expected_digest: Optional[str],
    note: str,
    evidence_run_id: Optional[str],
) -> tuple[str, ...]:
    _write._check_name(name)
    _write._check_version(version)
    checked = _write._check_labels(labels)
    _write._check_revision(expected_release_revision)
    _write._check_digest(expected_digest)
    _write._check_note(note, _write.MAX_LABEL_NOTE, "note")
    _write._check_evidence(evidence_run_id)
    return checked


def _publish_args(
    name: str,
    files: Sequence[Mapping[str, str]],
    labels: Sequence[str],
    expected_release_revision: Optional[int],
    expected_digest: Optional[str],
    note: str,
    label_note: str,
    tags: Optional[Sequence[str]],
    acknowledge_warnings: bool,
    evidence_run_id: Optional[str],
) -> tuple[tuple[str, ...], dict[str, Any]]:
    _write._check_name(name)
    checked = _write._check_labels(labels, allow_empty=True)
    if not checked:
        raise ValueError("labels is empty: use create_version / createVersion for an unlabelled push")
    _write._check_revision(expected_release_revision)
    _write._check_note(label_note, _write.MAX_LABEL_NOTE, "label_note")
    _write._check_evidence(evidence_run_id)
    # evidence_run_id goes on the label writes only, never on publish's push.
    body = _write._push_body(
        files,
        note=note,
        tags=tags,
        acknowledge_warnings=acknowledge_warnings,
        expected_digest=expected_digest,
        expected_release_revision=expected_release_revision,
    )
    if _write._frontmatter_name(body["files"]) != name:
        raise ValueError(f"SKILL.md does not name the skill '{name}'")
    return checked, body


class SkillsClient(SnapshotClient):
    def __init__(self, source: Client | SnapshotSource, *, tracing: bool = True) -> None:
        self._platform = source if isinstance(source, Client) else None
        self._consumption = (
            ConsumptionSource(source, kind="skill", tracing=tracing)
            if isinstance(source, Client)
            else None
        )
        super().__init__(self._consumption or source, kind="skill", tracing=tracing)

    def check_access(self, identity: SnapshotIdentity, lease: ResolutionLease) -> None:
        if self._consumption is None:
            raise TypeError(
                "A custom SnapshotSource must supply its own live authorizer"
            )
        self._consumption.check_access(identity, lease)

    def create_version(
        self,
        files: Sequence[Mapping[str, str]],
        *,
        expected_digest: str | None = None,
        note: str = "",
        tags: Sequence[str] | None = None,
        acknowledge_warnings: bool = False,
        evidence_run_id: str | None = None,
    ) -> _write.SkillVersion:
        """Push a new version of the skill that SKILL.md names, without moving any label.

        The push is by name and unconditional: it is not compared against the skill's
        current head version. Pushing files identical to the latest version returns
        it with `unchanged=True`. `tags=None` keeps the skill's tags; a list replaces
        them. `evidence_run_id` is sent with the push. Invalid arguments raise
        `ValueError` before any request. The request is not retried automatically.
        Server refusals (failed checks, unacknowledged warnings, too large, name taken)
        raise the usual `APIError` subclasses.
        """
        transport = _write_transport(self._platform)
        body = _write._push_body(
            files,
            note=note,
            tags=tags,
            acknowledge_warnings=acknowledge_warnings,
            expected_digest=expected_digest,
            evidence_run_id=evidence_run_id,
        )
        data = transport.call(_write.OP_PUBLISH, body=body, options=_write._WRITE_OPTIONS)
        return _write._pushed(_write._push_result(data))

    def set_labels(
        self,
        name: str,
        *,
        version: int,
        labels: Sequence[str],
        expected_release_revision: int | None = None,
        expected_digest: str | None = None,
        note: str = "",
        evidence_run_id: str | None = None,
    ) -> _write.SkillLabels:
        """Point `labels` at `version` of the skill named `name`.

        Each label write is checked against the skill's release revision and the label's
        current version, so a concurrent change fails instead of being overwritten.
        Labels already at `version`, protected or not, are reported as unchanged and not
        written. Any other label the skill protects refuses the whole call with
        `ProtectedLabelError` before any label changes. With `expected_release_revision`,
        a skill at another revision raises `StaleReleaseRevisionError` before any write.
        Invalid arguments raise `ValueError` before any request. Writes are not retried
        automatically; if a later label fails after earlier ones moved,
        `PartialLabelUpdateError` lists the moved labels. `note` is at most 500
        characters.
        """
        transport = _write_transport(self._platform)
        checked = _set_labels_args(
            name, version, labels, expected_release_revision, expected_digest, note, evidence_run_id
        )
        state = self._read_state(transport, name, required=True)
        _write._check_expected_revision(state, expected_release_revision)
        return self._move_labels(
            transport,
            state,
            version,
            checked,
            expected_digest=expected_digest,
            note=note,
            evidence_run_id=evidence_run_id,
        )

    def publish(
        self,
        name: str,
        files: Sequence[Mapping[str, str]],
        *,
        labels: Sequence[str],
        expected_release_revision: int | None = None,
        expected_digest: str | None = None,
        note: str = "",
        label_note: str = "",
        tags: Sequence[str] | None = None,
        acknowledge_warnings: bool = False,
        evidence_run_id: str | None = None,
    ) -> _write.SkillPublication:
        """Push a version of the skill `name`, then point `labels` at it.

        SKILL.md must name the skill `name` in exactly one top-level `name:` frontmatter
        key; otherwise, and for any other invalid argument, `ValueError` is raised before
        any request. Protected labels are refused before anything is pushed: on an
        existing skill, any requested label the skill protects; on a skill that does not
        exist yet, any requested label a new skill protects by default (create the
        skill with `create_version`, then request the release). Unlike `set_labels`,
        a protected label is never reported as unchanged here: `publish` is for a new
        version, so it refuses every protected label, whatever version it points at.

        The push is by name and unconditional (it is not compared against the skill's
        current head version) and carries no labels. If the pushed skill protects a
        requested label after all, `ProtectedLabelError` is raised before any label
        write. Its `version` is the created version (it exists without labels, and
        `tags` given here were applied), or None when the push returned an existing
        version unchanged. Otherwise the label writes are checked against the revision
        and digest the push returned. `evidence_run_id` is sent on the label writes
        only, not on the push. `note` describes the version (at most 2000 characters);
        `label_note` describes the label move (at most 500). Nothing is retried
        automatically.
        """
        transport = _write_transport(self._platform)
        checked, body = _publish_args(
            name, files, labels, expected_release_revision, expected_digest,
            note, label_note, tags, acknowledge_warnings, evidence_run_id,
        )
        before = self._read_state(transport, name, required=False)
        _write._check_before_push(before, checked, expected_release_revision)
        data = _write._push_result(
            transport.call(_write.OP_PUBLISH, body=body, options=_write._WRITE_OPTIONS)
        )
        pushed = _write._pushed(data)
        state = _write._pushed_state(data)
        _write._check_bound(before, state, name, pushed)
        _write._check_after_push(state, checked, pushed)
        moved = self._move_labels(
            transport,
            state,
            pushed.number,
            checked,
            expected_digest=pushed.digest,
            note=label_note,
            evidence_run_id=evidence_run_id,
        )
        return _write.SkillPublication(version=pushed, labels=moved)

    def _read_state(
        self, transport: Any, name: str, *, required: bool
    ) -> Optional[_write._SkillState]:
        matches: list[Any] = []
        page = 1
        while True:
            data = transport.call(
                _write.OP_LIST, query=_write._list_query(name, page), options=_write._READ_OPTIONS
            )
            items, last = _write._list_page(data, page)
            matches.extend(item for item in items if _write._exact(item, name))
            if last:
                return _write._single(matches, name, required=required)
            page += 1

    def _move_labels(
        self,
        transport: Any,
        state: _write._SkillState,
        version: int,
        labels: tuple[str, ...],
        *,
        expected_digest: Optional[str],
        note: str,
        evidence_run_id: Optional[str],
    ) -> _write.SkillLabels:
        unchanged, protected, direct = _write._classify(state, version, labels)
        if protected:
            raise _write.ProtectedLabelError(
                skill_id=state.skill_id,
                labels=protected,
                release_revision=state.release_revision,
            )
        revision = state.release_revision
        applied: list[str] = []
        for label in direct:
            body = _write._label_body(
                version,
                revision,
                state.labels.get(label),
                expected_digest=expected_digest,
                note=note,
                evidence_run_id=evidence_run_id,
            )
            try:
                data = transport.call(
                    _write.OP_SET_LABEL,
                    path={"skill_id": state.skill_id, "label": label},
                    body=body,
                    options=_write._WRITE_OPTIONS,
                )
                revision = _write._label_revision(data, label, version)
            except Exception as exc:
                if not applied:
                    raise
                raise _write._partial(
                    exc, state, version, applied, label, revision, sent=exc is not transport.stopped
                ) from exc
            applied.append(label)
        return _write.SkillLabels(
            skill_id=state.skill_id,
            version=version,
            applied=tuple(applied),
            unchanged=unchanged,
            release_revision=revision,
        )


class AsyncSkillsClient(AsyncSnapshotClient):
    def __init__(self, source: AsyncClient | AsyncSnapshotSource, *, tracing: bool = True) -> None:
        self._platform = source if isinstance(source, AsyncClient) else None
        self._consumption = (
            AsyncConsumptionSource(source, kind="skill", tracing=tracing)
            if isinstance(source, AsyncClient)
            else None
        )
        super().__init__(self._consumption or source, kind="skill", tracing=tracing)

    async def check_access(
        self, identity: SnapshotIdentity, lease: ResolutionLease
    ) -> None:
        if self._consumption is None:
            raise TypeError(
                "A custom SnapshotSource must supply its own live authorizer"
            )
        await self._consumption.check_access(identity, lease)

    async def create_version(
        self,
        files: Sequence[Mapping[str, str]],
        *,
        expected_digest: str | None = None,
        note: str = "",
        tags: Sequence[str] | None = None,
        acknowledge_warnings: bool = False,
        evidence_run_id: str | None = None,
    ) -> _write.SkillVersion:
        """Async `SkillsClient.create_version`: a by-name, unconditional push."""
        transport = _write_transport(self._platform)
        body = _write._push_body(
            files,
            note=note,
            tags=tags,
            acknowledge_warnings=acknowledge_warnings,
            expected_digest=expected_digest,
            evidence_run_id=evidence_run_id,
        )
        data = await transport.acall(_write.OP_PUBLISH, body=body, options=_write._WRITE_OPTIONS)
        return _write._pushed(_write._push_result(data))

    async def set_labels(
        self,
        name: str,
        *,
        version: int,
        labels: Sequence[str],
        expected_release_revision: int | None = None,
        expected_digest: str | None = None,
        note: str = "",
        evidence_run_id: str | None = None,
    ) -> _write.SkillLabels:
        """Async `SkillsClient.set_labels`."""
        transport = _write_transport(self._platform)
        checked = _set_labels_args(
            name, version, labels, expected_release_revision, expected_digest, note, evidence_run_id
        )
        state = await self._read_state(transport, name, required=True)
        _write._check_expected_revision(state, expected_release_revision)
        return await self._move_labels(
            transport,
            state,
            version,
            checked,
            expected_digest=expected_digest,
            note=note,
            evidence_run_id=evidence_run_id,
        )

    async def publish(
        self,
        name: str,
        files: Sequence[Mapping[str, str]],
        *,
        labels: Sequence[str],
        expected_release_revision: int | None = None,
        expected_digest: str | None = None,
        note: str = "",
        label_note: str = "",
        tags: Sequence[str] | None = None,
        acknowledge_warnings: bool = False,
        evidence_run_id: str | None = None,
    ) -> _write.SkillPublication:
        """Async `SkillsClient.publish`: refuses protected labels before it pushes, and
        its by-name push is unconditional."""
        transport = _write_transport(self._platform)
        checked, body = _publish_args(
            name, files, labels, expected_release_revision, expected_digest,
            note, label_note, tags, acknowledge_warnings, evidence_run_id,
        )
        before = await self._read_state(transport, name, required=False)
        _write._check_before_push(before, checked, expected_release_revision)
        data = _write._push_result(
            await transport.acall(_write.OP_PUBLISH, body=body, options=_write._WRITE_OPTIONS)
        )
        pushed = _write._pushed(data)
        state = _write._pushed_state(data)
        _write._check_bound(before, state, name, pushed)
        _write._check_after_push(state, checked, pushed)
        moved = await self._move_labels(
            transport,
            state,
            pushed.number,
            checked,
            expected_digest=pushed.digest,
            note=label_note,
            evidence_run_id=evidence_run_id,
        )
        return _write.SkillPublication(version=pushed, labels=moved)

    async def _read_state(
        self, transport: Any, name: str, *, required: bool
    ) -> Optional[_write._SkillState]:
        matches: list[Any] = []
        page = 1
        while True:
            data = await transport.acall(
                _write.OP_LIST, query=_write._list_query(name, page), options=_write._READ_OPTIONS
            )
            items, last = _write._list_page(data, page)
            matches.extend(item for item in items if _write._exact(item, name))
            if last:
                return _write._single(matches, name, required=required)
            page += 1

    async def _move_labels(
        self,
        transport: Any,
        state: _write._SkillState,
        version: int,
        labels: tuple[str, ...],
        *,
        expected_digest: Optional[str],
        note: str,
        evidence_run_id: Optional[str],
    ) -> _write.SkillLabels:
        unchanged, protected, direct = _write._classify(state, version, labels)
        if protected:
            raise _write.ProtectedLabelError(
                skill_id=state.skill_id,
                labels=protected,
                release_revision=state.release_revision,
            )
        revision = state.release_revision
        applied: list[str] = []
        for label in direct:
            body = _write._label_body(
                version,
                revision,
                state.labels.get(label),
                expected_digest=expected_digest,
                note=note,
                evidence_run_id=evidence_run_id,
            )
            try:
                data = await transport.acall(
                    _write.OP_SET_LABEL,
                    path={"skill_id": state.skill_id, "label": label},
                    body=body,
                    options=_write._WRITE_OPTIONS,
                )
                revision = _write._label_revision(data, label, version)
            except Exception as exc:
                if not applied:
                    raise
                raise _write._partial(
                    exc, state, version, applied, label, revision, sent=exc is not transport.stopped
                ) from exc
            applied.append(label)
        return _write.SkillLabels(
            skill_id=state.skill_id,
            version=version,
            applied=tuple(applied),
            unchanged=unchanged,
            release_revision=revision,
        )
