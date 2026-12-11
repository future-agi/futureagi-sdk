"""Public-read boundary; instrumentation exceptions never alter consumption."""
from __future__ import annotations

import sys
from collections.abc import Mapping
from time import time_ns

from . import _agent_name, _otel, _status
from ._files_read import (
    FILES_READ_PREFIX,
    ORDINAL,
    UNMANAGED,
    checked_files_read,
    files_read_attrs,
    version_paths,
)
from ._identity import (
    LocalModificationError,
    context_attrs,
    error_type,
    identity_attrs,
    linked_attrs,
    linked_mount,
    selector_attrs,
    verified_links,
)
from ._registry import registry

_EMPTY_CARRIER = _otel.carrier({})
_VERSION = "fi.skill.version_id"


def _immutable_inventory(manifest):
    """True only when neither the file list nor the identity digest can change."""
    from fi.context.snapshot import FileMetadata, SnapshotIdentity, SnapshotManifest
    return (type(manifest) is SnapshotManifest and type(manifest.identity) is SnapshotIdentity
            and type(manifest.files) is tuple
            and all(type(item) is FileMetadata for item in manifest.files))


def _manifest_verified(manifest):
    """files_read only for a manifest that hashes to its identity digest.

    The result is cached only for an immutable inventory. A caller-owned file list,
    such as a list given to the public constructor, is verified again on each read,
    so a later change to it cannot shift an ordinal under the verified digest.
    """
    from fi.context.snapshot import manifest_digest
    if not _immutable_inventory(manifest):
        return manifest_digest(manifest.files) == manifest.identity.digest
    verified = getattr(manifest, "_telemetry_manifest_verified", None)
    if verified is None:
        verified = manifest_digest(manifest.files) == manifest.identity.digest
        try:
            object.__setattr__(manifest, "_telemetry_manifest_verified", verified)
        except (AttributeError, TypeError):
            pass  # Not cacheable: recompute on the next read.
    return verified


def _rank(key):
    """Write priority under a span attribute limit: version identity, then file evidence."""
    if key == _VERSION:
        return 0
    if key.startswith(FILES_READ_PREFIX):
        return 1
    return 2 if key.startswith("fi.skill.") else 3


def _retained_ordinals(span, written):
    """The written ordinals the span kept together with the written version identity.

    A span without readable attributes is trusted. A span whose provider limits the
    attribute count may have dropped them; those ordinals stay unreported.
    """
    ordinals = written.get(ORDINAL, ())
    stored = getattr(span, "attributes", None)
    if not ordinals or not isinstance(stored, Mapping):
        return ordinals
    value = stored.get(ORDINAL)
    if (stored.get(_VERSION) != written.get(_VERSION)
            or not isinstance(value, (tuple, list)) or tuple(value) != tuple(ordinals)):
        return ()
    return ordinals


def _unmanaged_recorded(span, written):
    """True when the span kept the written unmanaged_count together with the version identity.

    A span without readable attributes is trusted. A span whose provider limits the
    attribute count may have dropped it; those paths stay uncounted.
    """
    count = written.get(UNMANAGED)
    stored = getattr(span, "attributes", None)
    if count is None:
        return False
    if not isinstance(stored, Mapping):
        return True
    return stored.get(_VERSION) == written.get(_VERSION) and stored.get(UNMANAGED) == count


def _scope_attrs(state, span, *, linked_context=None):
    attrs = {}
    context = sys.modules.get("opentelemetry.context")
    value = context.get_value(_otel.CARRIER_KEY) if context else None
    if _otel._scope.get() is None and value and value.get("v") == 1:
        attrs.update(_otel.allowlisted(value.get("attrs", {})))
        if "fi.context.version_id" in state.attrs:
            # A verified context replaces its entire identity. Do not recover a
            # prior context's optional receipt or selector from an older carrier.
            attrs = {k: v for k, v in attrs.items() if not k.startswith(("fi.context.", "fi.skills."))}
    attrs.update(_otel.allowlisted(state.attrs))
    if linked_context is not None:
        # Build evidence for the actual file source, not the prior selection.
        # A linked read does not itself change the trace's standing context.
        attrs = {k: v for k, v in attrs.items() if not k.startswith(("fi.context.", "fi.skills."))}
        attrs.update(context_attrs(linked_context))
        if _agent_name.NAME not in attrs or state.agent_source == "context":
            attrs[_agent_name.NAME] = linked_context.identity.name
    existing = getattr(span, "attributes", None) or {}
    for key in (_agent_name.NAME, "gen_ai.agent.id"):
        if key in existing and not (key == _agent_name.NAME and _agent_name.automatic(span)):
            attrs[key] = existing[key]
    return attrs


def _emit(name, attrs, provider, start, *, failed=False, retained=None, counted=None):
    """Emit one load span; True when it was recording.

    When ``retained`` is a list, the ordinals the span actually kept are appended.
    When ``counted`` is a list, True is appended if the span kept unmanaged_count.
    """
    if provider is None:
        return False
    files_read = checked_files_read(attrs)
    if files_read is None:
        # Malformed files_read: no span, so nothing is recorded as reported.
        return False
    trace = sys.modules["opentelemetry.trace"]
    tracer = provider.get_tracer("futureagi.context" if name == "context.load" else "futureagi.skills")
    # On a skill.load with file evidence, the version identity and that evidence
    # have priority over optional attributes at the cap. Every other load keeps
    # identity fields first, in sorted order.
    prioritized = name == "skill.load" and bool(files_read)
    if prioritized:
        order = sorted(attrs, key=lambda key: (_rank(key), key))
    else:
        order = sorted(attrs, key=lambda key: (not key.startswith("fi.skill."), key))
    bounded = {}
    for key in order:
        value = attrs[key]
        # OTel accepts homogeneous arrays and numbers as attributes. The
        # agent identity fields on a load are strings, regardless of which
        # host or scope supplied them. Reject one bad field, not the receipt.
        if key in files_read:
            value = files_read[key]
        elif (key in (_agent_name.NAME, "gen_ai.agent.id")
              and not isinstance(value, str)):
            continue
        elif isinstance(value, str):
            value = value.encode("utf-8", errors="replace")[:256].decode("utf-8", errors="ignore")
        elif isinstance(value, (tuple, list)):
            items = value[:32]
            if not all(isinstance(item, str) for item in items):
                continue
            value = tuple(item.encode("utf-8", errors="replace")[:256].decode("utf-8", errors="ignore") for item in items)
        elif type(value) not in (bool, int, float):
            continue
        bounded[key] = value
        if len(bounded) == 64:
            break
    # The complete selected view is already in bounded. Prevent an on-start
    # processor from backfilling omitted fields from a previous context.
    context = sys.modules["opentelemetry.context"]
    parent = context.set_value(_otel.CARRIER_KEY, _EMPTY_CARRIER)
    # At its attribute count limit the OTel SDK evicts the oldest attribute, so on a
    # prioritized load the highest-priority keys are written last.
    # _retained_ordinals checks the result.
    ordered = dict(reversed(list(bounded.items()))) if prioritized else bounded
    span = tracer.start_span(name, context=parent, kind=trace.SpanKind.INTERNAL, attributes=ordered, start_time=start)
    try:
        if not span.is_recording():
            return False
        if retained is not None:
            retained.extend(_retained_ordinals(span, bounded))
        if counted is not None and _unmanaged_recorded(span, bounded):
            counted.append(True)
        if failed:
            span.set_status(trace.Status(trace.StatusCode.ERROR))
    finally:
        span.end()
    return True


def _enrich(state, current, mode, *, reset_skills=False):
    if mode != "on":
        return
    if _otel._scope.get() is not None:
        # The active span can be an ancestor shared by concurrent explicit scopes.
        _otel.publish(state)
        return
    existing = getattr(current, "attributes", None) or {}
    if not _otel.retire_absent_receipt(current, existing, state.attrs):
        return
    if reset_skills and "fi.skills.count" in existing:
        # OTel cannot delete an attribute. Clear the former context's skill
        # list on the already-enriched span, not on unrelated future children.
        for key in ("fi.skills.version_ids", "fi.skills.ids", "fi.skills.refs"):
            current.set_attribute(key, ())
        current.set_attribute("fi.skills.count", 0)
        if "fi.skills.truncated" in existing:
            current.set_attribute("fi.skills.truncated", False)
    for key, value in state.attrs.items():
        if key.startswith("gen_ai.agent.") and key in existing and not (
            key == "gen_ai.agent.name" and _agent_name.automatic(current)
        ):
            continue
        if key == _agent_name.NAME and state.agent_source == "context":
            _agent_name.write_inherited_name(current, value)
        else:
            current.set_attribute(key, value)


def load_context(snapshot, state, current, provider, start, mode, *, enrich=True):
    attrs = context_attrs(snapshot)
    version = snapshot.identity.version_id
    changed = state.attrs.get("fi.context.version_id") != version
    state.select_context(attrs, snapshot.identity.name)
    if version not in state.history.contexts:
        attrs = {**_scope_attrs(state, current), **attrs}
        attrs["fi.context.linked_skill_version_ids"] = tuple(link["version_id"] for link in verified_links(snapshot))
        if _emit("context.load", attrs, provider, start):
            state.history.contexts.add(version)
    if enrich:
        _enrich(state, current, mode, reset_skills=changed)


class Read:
    def __init__(self, snapshot, path=None, *, via=None, evidence="delivered", cached=False):
        self.snapshot, self.path = snapshot, path
        self.via, self.evidence, self.cached = via, evidence, cached
        self.active = False
        self.token = None

    def __enter__(self):
        try:
            if _otel.mode() == "off" or _otel._suppressed.get():
                return self
            self.current = _otel.current()
            self.provider, _ = _otel.select_provider()
            _otel.install(self.provider)
            _status.first_load()
            if self.current is None or not self.current.is_recording():
                return self
            self.scope = _otel._scope.get()
            self.start = time_ns()
            self.active = True
            # Applies to read_all and adapter reads alike. Private verification
            # or nested public reads cannot accidentally become delivered loads.
            self.token = _otel._suppressed.set(True)
        except Exception:
            _otel.debug_failure()
        return self

    def success(self, result):
        if not self.active or _otel.mode() == "off":
            return
        try:
            snapshot = self.snapshot
            if self.path is None and snapshot.identity.kind == "agent_context":
                links = verified_links(result)
                object.__setattr__(snapshot, "_telemetry_links", links)
            self._record()
        except Exception:
            _otel.debug_failure()

    def _record(self, error=None):
        snapshot = self.snapshot
        if _otel.mode() == "off":
            return
        owner = self.scope or registry.owner(self.current.get_span_context().trace_id)
        with owner.lock:
            mode = _otel.mode()
            if mode == "off":
                return
            state = owner.view(mode)
            if mode == "on":
                _otel.install(self.provider)
            linked_context = None
            mount = ""
            if snapshot.identity.kind == "agent_context" and self.path in (None, "AGENTS.md") and error is None:
                load_context(snapshot, state, self.current, self.provider, self.start, mode)
                return
            if snapshot.identity.kind == "skill":
                skill = identity_attrs(snapshot.identity, "fi.skill")
                requested = snapshot.manifest.requested
                root = self.path in (None, "SKILL.md")
                via = self.via or ("sdk.read_all" if self.path is None else "sdk.read_file")
            else:
                linked = linked_attrs(snapshot, self.path or "")
                if linked is None:
                    # A manifest has no closure identities. Never infer a child
                    # UUID or digest from its mount name or unverified content.
                    if error is None or self.path not in (None, "AGENTS.md"):
                        return
                    skill = {"fi.skill.name": snapshot.identity.name}
                    requested, root = snapshot.manifest.requested, True
                else:
                    skill, requested, root = linked
                    mount = linked_mount(snapshot, self.path)
                    linked_context = snapshot
                    skill["fi.skill.via_context.version_id"] = snapshot.identity.version_id
                via = self.via or "context.read"
            attrs = _scope_attrs(state, self.current, linked_context=linked_context)
            attrs.update(selector_attrs(requested))
            attrs["fi.skill.load.via"] = via
            if error is not None:
                kind = error_type(error)
                attrs.update({"fi.skill.name": skill["fi.skill.name"], "error.type": kind})
                key = (skill["fi.skill.name"], tuple(sorted(requested.items())), kind)
                if key in state.history.failures:
                    return
                if _emit("skill.load", attrs, self.provider, self.start, failed=True):
                    state.history.failures.add(key)
                return
            key = (skill["fi.skill.version_id"], self.evidence)
            attrs.update(skill)
            attrs.update({"fi.skill.load.evidence": self.evidence, "fi.skill.load.cached": self.cached,
                          "fi.skill.load.root_file": root})
            if snapshot.identity.kind == "skill":
                attrs["fi.skill.files"] = len(snapshot.manifest.files)
                attrs["fi.skill.bytes"] = sum(item.size_bytes for item in snapshot.manifest.files)
            if self.evidence == "declared":
                if (key not in state.history.loads
                        and _emit("skill.load", attrs, self.provider, self.start)):
                    state.history.loads.add(key)
                    _status.recorded(attrs, self.evidence)
            elif not _manifest_verified(snapshot.manifest):
                # A manifest that does not hash to its identity digest does not tie
                # this file to the version: record no load, and neither add the
                # version to the skill list nor enrich the trace with it.
                return
            else:
                history = state.history
                recorded = history.files_read.get(key, 0)
                seen = history.files_unmanaged.get(key, frozenset())
                version = version_paths(snapshot.manifest.files, mount)
                reads = version if self.path is None else (self.path[len(mount):],)
                built = files_read_attrs(version, reads, recorded, seen)
                checked = None if built is None else checked_files_read(built.attrs)
                # Only the checked files_read keys are written, and the recorded bits come
                # from the checked ordinals, so a builder result can add nothing else.
                # A repeated read with nothing new still updates the skill list below.
                retained = []
                counted = []
                if (checked and set(built.attrs) <= set(checked)
                        and _emit("skill.load", {**attrs, **checked}, self.provider, self.start,
                                  retained=retained, counted=counted)):
                    kept = set(retained)
                    bits = 0
                    for ordinal in checked.get(ORDINAL, ()):
                        if ordinal in kept:
                            bits |= 1 << ordinal
                    if bits:
                        history.files_read[key] = recorded | bits
                    # Mark unmanaged paths seen only when the span kept unmanaged_count.
                    if built.new_unmanaged and counted:
                        history.files_unmanaged[key] = seen | built.new_unmanaged
                    _status.recorded(attrs, self.evidence)
            if mode == "on":
                state.add_skill(attrs)
                _enrich(state, self.current, mode)

    def __exit__(self, exc_type, error, tb):
        try:
            if self.active and error is not None and isinstance(error, Exception):
                self._record(error)
        except Exception:
            _otel.debug_failure()
        finally:
            if self.token is not None:
                _otel._suppressed.reset(self.token)
        return False


def _installed_snapshot(handle):
    """A snapshot-shaped view of an installed skill, and whether its files changed on disk."""
    from types import SimpleNamespace

    from fi.context.snapshot import SnapshotIdentity
    from fi.skills._installed import verify_installed
    checked = verify_installed(handle)
    if checked is None:
        return None, False
    owned, changed = checked
    identity = owned.identity
    return SimpleNamespace(
        identity=SnapshotIdentity("skill", identity.skill_id, identity.name, identity.version,
                                  identity.version_id, identity.digest),
        manifest=SimpleNamespace(requested=identity.requested.wire(), files=tuple(owned.files)),
    ), changed


def declare_skill(snapshot_or_lock_entry=None, *, installed=None):
    """Record a ``declared`` skill load for a snapshot, a lock entry or an installed skill.

    ``installed`` is ``fi.skills.installed(project, name)`` or a ``(project, name)`` pair. The
    installed files are checked against the ownership receipt and the full bundle digest on
    each call. A skill whose files changed records a failed load (``local_modification``) with
    no identity. Unsupported input is never raised into the application.
    """
    if _otel.mode() == "off":
        return
    try:
        from types import SimpleNamespace

        from fi.context.materialize import LockedLink
        from fi.context.snapshot import SnapshotIdentity
        from fi.skills import _installed
        snapshot = snapshot_or_lock_entry
        if isinstance(snapshot, _installed.InstalledSkill):
            if installed is not None:
                raise TypeError("Pass the installed skill once")
            snapshot, installed = None, snapshot
        if installed is not None:
            if snapshot is not None:
                raise TypeError("Pass a snapshot, a lock entry or installed=, not both")
            if not isinstance(installed, _installed.InstalledSkill):
                if not isinstance(installed, tuple) or len(installed) != 2:
                    raise TypeError("installed= takes fi.skills.installed(project, name) or (project, name)")
                installed = _installed.installed(*installed)
            snapshot, changed = _installed_snapshot(installed)
            if snapshot is None:
                return
            try:
                with Read(snapshot, via="lock", evidence="declared", cached=True) as read:
                    if changed:
                        raise LocalModificationError()
                    read.success(snapshot)
            except LocalModificationError:
                pass
            return
        via = "explicit"
        if isinstance(snapshot, LockedLink):
            link = snapshot
            snapshot = SimpleNamespace(
                identity=SnapshotIdentity("skill", link.skill_id, link.mount.split("/")[1],
                                          link.version, link.version_id, link.digest),
                manifest=SimpleNamespace(requested=link.requested.model_dump(exclude_none=True), files=()),
            )
            via = "lock"
        if snapshot.identity.kind != "skill":
            return
        with Read(snapshot, via=via, evidence="declared", cached=True) as read:
            read.success(snapshot)
    except Exception:
        _otel.debug_failure()
