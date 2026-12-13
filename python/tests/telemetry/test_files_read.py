"""files_read: ordinals of managed files per read batch, never paths."""
import getpass
import hashlib
import json
import os
import re
import sys
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import time_ns
from types import SimpleNamespace

import pytest
from conftest import SKILL_ID, VERSION_ID, Source, digest
from fi.context.client import ContextSnapshot, SnapshotClient
from fi.context.snapshot import (
    FileMetadata,
    ResolutionLease,
    SnapshotIdentity,
    SnapshotManifest,
    manifest_digest,
)
from fi.telemetry import _files_read, _hooks, configure, declare_skill
from fi.telemetry._registry import Registry, registry

VECTORS = Path(__file__).resolve().parent / "vectors" / "files_read_v1.json"
TS_VECTORS = (Path(__file__).resolve().parents[3] / "typescript/futureagi/src/__tests__"
              / "telemetry/vectors/files_read_v1.json")
FIXTURE = json.loads(VECTORS.read_text(encoding="utf-8"))
SDK_VECTORS = [item for item in FIXTURE["vectors"] if item["kind"] == "sdk"]
INVALID = FIXTURE["invalid_files_read"]
FUZZ = FIXTURE["privacy_fuzz"]
CORPUS = ["SKILL.md"] + [
    f"{folder}/{owner}/{customer}-notes{ext}"
    for folder in FUZZ["dirs"] for owner in FUZZ["owners"]
    for customer in FUZZ["customers"] for ext in FUZZ["extensions"]
]
PREFIX = _files_read.FILES_READ_PREFIX
ORDINAL = _files_read.ORDINAL
DROPPED = _files_read.DROPPED
UNMANAGED = _files_read.UNMANAGED
BILLING_ID = "55555555-5555-4555-8555-555555555555"
BILLING_VERSION = "66666666-6666-4666-8666-666666666666"


def vector(name):
    return next(item for item in FIXTURE["vectors"] if item["name"] == name)


def reads_of(step, version):
    if "batch" in step:
        return step["batch"]
    return version if step.get("read_all") else [step["read_file"]]


def as_lists(attrs):
    return {key: list(value) if isinstance(value, tuple) else value
            for key, value in attrs.items()}


def canonical(attrs):
    found = {key: value for key, value in as_lists(attrs).items()
             if key.startswith(PREFIX)}
    return json.dumps(found, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def loads(exporter):
    return [span for span in exporter.get_finished_spans() if span.name == "skill.load"]


def ordinals(span):
    return list(span.attributes[ORDINAL])


def history(span):
    return registry.owner(span.get_span_context().trace_id).history


def lease():
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    return ResolutionLease("synthetic-lease-never-export", expires)


def metadata_of(texts):
    items = []
    for path, text in texts.items():
        data = text.encode()
        items.append(FileMetadata(path, hashlib.sha256(data).hexdigest(), len(data)))
    return tuple(items)


def snapshot_of(paths, *, digest_override=None):
    texts = {path: f"synthetic file {i}" for i, path in enumerate(paths)}
    metadata = metadata_of(texts)
    identity = SnapshotIdentity("skill", SKILL_ID, "refund", 3, VERSION_ID,
                                digest_override or manifest_digest(metadata))
    source = Source()
    source.files = texts
    manifest = SnapshotManifest(identity, {"label": "production"}, lease(), metadata)
    return ContextSnapshot(manifest, source), texts


def context_of(child_paths):
    """A context whose verified link skills/refund/ holds child_paths, plus 2 files."""
    child = {path: f"synthetic file {i}" for i, path in enumerate(child_paths)}
    source = Source("agent_context")
    descriptor = json.loads(source.files[".futureagi/context.json"])
    descriptor["links"][0]["digest"] = digest(child)
    source.files = {"skills/refund/" + path: text for path, text in child.items()}
    source.files["AGENTS.md"] = "Support agent"
    source.files[".futureagi/context.json"] = json.dumps(
        descriptor, sort_keys=True, separators=(",", ":"))
    metadata = metadata_of(source.files)
    identity = SnapshotIdentity("agent_context", source.id, source.name, 3,
                                source.version_id, manifest_digest(metadata))
    manifest = SnapshotManifest(identity, {"label": "production"}, lease(), metadata)
    return ContextSnapshot(manifest, source)


class TwoLinkSource(Source):
    """Two linked skills; resolve serves the files in reverse sorted order."""

    def __init__(self):
        super().__init__("agent_context")
        children = [
            ("skills/billing/", BILLING_ID, BILLING_VERSION,
             {"SKILL.md": "Billing instructions", "z.md": "Billing notes"}),
            ("skills/refund/", SKILL_ID, VERSION_ID,
             {"A.md": "Appendix", "SKILL.md": "Refund instructions",
              "reference/policy.md": "Supporting policy"}),
        ]
        descriptor = json.loads(self.files[".futureagi/context.json"])
        links, files = [], {"AGENTS.md": "Support agent"}
        for mount, skill_id, version_id, child in children:
            link = {"mount": mount, "skill_id": skill_id, "version_id": version_id}
            link.update(version=3, digest=digest(child), requested={"version": 3})
            links.append(link)
            files.update({mount + path: text for path, text in child.items()})
        descriptor["links"] = links
        files[".futureagi/context.json"] = json.dumps(
            descriptor, sort_keys=True, separators=(",", ":"))
        self.files = files

    def resolve(self, **kwargs):
        page = super().resolve(**kwargs)
        page["files"] = page["files"][::-1]
        return page


def assert_no_path(exporter, size):
    banned = ["/", "\\", "-notes", os.path.expanduser("~"), *FUZZ["extensions"]]
    banned += [word for key in ("dirs", "owners", "customers") for word in FUZZ[key]]
    user = getpass.getuser()
    if len(user) >= 3 and not re.fullmatch(r"[0-9a-fA-F]+", user):
        banned.append(user)
    banned = [word.lower() for word in banned]
    seen = []
    for span in exporter.get_finished_spans():
        for key, value in span.attributes.items():
            for item in value if isinstance(value, tuple) else (value,):
                if isinstance(item, str):
                    assert not [word for word in banned if word in item.lower()], key
            if key.startswith(PREFIX):
                assert key in (DROPPED, ORDINAL, UNMANAGED)
            if key == ORDINAL:
                assert all(type(item) is int and 0 <= item < size for item in value)
                seen.extend(value)
            elif key in (DROPPED, UNMANAGED):
                assert type(value) is int
    assert len(seen) == len(set(seen))
    assert set(seen) == set(range(size))


def test_fixture_constants():
    text = VECTORS.read_text(encoding="utf-8")
    assert FIXTURE["max_entries"] == _files_read.FILES_READ_MAX == 32
    assert re.search(r"[0-9a-f]{64}", text) is None
    assert "sha256" not in text


@pytest.mark.parametrize("item", FIXTURE["vectors"], ids=lambda item: item["name"])
def test_files_read_builder_vectors(item):
    files = [SimpleNamespace(path=path) for path in item["files"]]
    version = _files_read.version_paths(files)
    recorded, seen = 0, frozenset()
    for step in item["steps"]:
        reads = reads_of(step, version)
        built = _files_read.files_read_attrs(version, reads, recorded, seen)
        if step["expect"] is None:
            assert built is None
            continue
        assert as_lists(built.attrs) == step["expect"]["attributes"]
        assert canonical(built.attrs) == step["expect"]["canonical"]
        recorded |= built.kept_bits
        seen |= built.new_unmanaged


@pytest.mark.parametrize("item", SDK_VECTORS, ids=lambda item: item["name"])
def test_files_read_vectors(tracing, item):
    tracer, exporter, _ = tracing
    snapshot, texts = snapshot_of(item["files"])
    with tracer.start_as_current_span("request"):
        for step in item["steps"]:
            before = len(loads(exporter))
            if step.get("read_all"):
                snapshot.read_all()
            else:
                path = step["read_file"]
                assert snapshot.read_file(path) == texts[path]
            new = loads(exporter)[before:]
            expect = step["expect"]
            if expect is None:
                assert new == []
                continue
            (span,) = new
            attrs, sdk = span.attributes, expect["sdk"]
            assert canonical(attrs) == expect["canonical"]
            assert attrs["fi.skill.load.via"] == sdk["via"]
            assert attrs["fi.skill.load.root_file"] is sdk["root_file"]
            assert attrs["fi.skill.version_id"] == VERSION_ID
    for span in exporter.get_finished_spans():
        if span.name != "skill.load":
            assert not [key for key in span.attributes if key.startswith(PREFIX)]


def test_files_read_vector_copies_identical():
    if not TS_VECTORS.exists():
        pytest.skip("The TypeScript copy is not in this checkout")
    assert TS_VECTORS.read_bytes() == VECTORS.read_bytes()


@pytest.mark.parametrize("i", range(len(INVALID)))
def test_checked_files_read_rejects_invalid(tracing, i):
    _, exporter, provider = tracing
    entry = INVALID[i]
    assert _files_read.checked_files_read(entry) is None
    identity = {"fi.skill.name": "refund", "fi.skill.version_id": VERSION_ID}
    emitted = _hooks._emit("skill.load", {**identity, **entry}, provider, time_ns())
    assert emitted is False
    assert not exporter.get_finished_spans()
    assert _files_read.checked_files_read({}) == {}
    shapes = [{ORDINAL: (0,)}, {ORDINAL: tuple(range(32)), DROPPED: 6}, {UNMANAGED: 2}]
    for shape in shapes:
        assert _files_read.checked_files_read(shape) == shape


@pytest.mark.parametrize(
    "malformed",
    [
        _files_read.Built({ORDINAL: ("0",)}, 1, frozenset()),
        _files_read.Built(
            {"fi.skill.files_read_path": "private/customer-notes.md", ORDINAL: (0,)},
            1,
            frozenset(),
        ),
        _files_read.Built({"fi.skill.name": "customer-notes", ORDINAL: (0,)}, 1, frozenset()),
    ],
    ids=["bad-ordinal-type", "unprefixed-extra-key", "overriding-key"],
)
def test_malformed_builder_result_records_nothing(tracing, monkeypatch, malformed):
    tracer, exporter, _ = tracing
    snapshot, texts = snapshot_of(["SKILL.md", "reference/policy.md"])
    with tracer.start_as_current_span("request") as request:
        with monkeypatch.context() as patch:
            patch.setattr(_hooks, "files_read_attrs", lambda *args: malformed)
            assert snapshot.read_file("SKILL.md") == texts["SKILL.md"]
        assert loads(exporter) == []
        assert history(request).files_read == {}
        snapshot.read_file("SKILL.md")
    (span,) = loads(exporter)
    assert ordinals(span) == [0]
    assert "customer" not in json.dumps(dict(span.attributes), default=str)


def test_recorded_bits_come_from_the_checked_ordinals(tracing, monkeypatch):
    tracer, exporter, _ = tracing
    snapshot, _texts = snapshot_of(["SKILL.md", "reference/policy.md"])
    huge = _files_read.Built({ORDINAL: (0,)}, 1 << 4096, frozenset())
    with tracer.start_as_current_span("request") as request:
        with monkeypatch.context() as patch:
            patch.setattr(_hooks, "files_read_attrs", lambda *args: huge)
            snapshot.read_file("SKILL.md")
        assert list(history(request).files_read.values()) == [1]


def test_max_files_mirrors_the_snapshot_limit():
    from fi.context import snapshot as context_snapshot

    assert _files_read.MAX_FILES == context_snapshot.MAX_FILES


def test_builder_rejects_malformed_input():
    build, valid = _files_read.files_read_attrs, _files_read.valid_ordinals
    assert build(("a", "b"), ["b"]).attrs == {ORDINAL: (1,)}
    assert build(("b", "a"), ["a"]) is None
    assert build(("a", "a"), ["a"]) is None
    assert build((), ["a"]) is None
    assert build(tuple(f"f{i:04d}" for i in range(1001)), ["f0000"]) is None
    assert build(("a",), [1]) is None
    assert build(("a",), ["a"], -1) is None
    assert valid((0,), 4)
    assert not valid((4,), 4)
    for bad in [(True,), (-1,), (1, 1), tuple(range(33)), [0], ("0",)]:
        assert not valid(bad, 200)


def test_ordinal_999_of_a_1000_file_skill_is_exported(tracing):
    tracer, exporter, _ = tracing
    paths = ["SKILL.md"] + [f"ref/f{i:03d}.md" for i in range(999)]
    snapshot, texts = snapshot_of(paths)
    with tracer.start_as_current_span("request"):
        assert snapshot.read_file("ref/f998.md") == texts["ref/f998.md"]
    (span,) = loads(exporter)
    assert ordinals(span) == [999]
    assert DROPPED not in span.attributes


@pytest.mark.parametrize("name", ["version_paths", "files_read_attrs"])
def test_builder_failure_keeps_bytes(tracing, monkeypatch, caplog, name):
    tracer, exporter, _ = tracing

    def broken(*args):
        raise RuntimeError("builder-secret")

    snapshot, texts = snapshot_of(["SKILL.md", "reference/policy.md"])
    with caplog.at_level("DEBUG", logger="futureagi.telemetry"):
        with tracer.start_as_current_span("request") as request:
            with monkeypatch.context() as patch:
                patch.setattr(_hooks, name, broken)
                assert snapshot.read_file("SKILL.md") == texts["SKILL.md"]
            assert loads(exporter) == []
            assert history(request).files_read == {}
            snapshot.read_file("SKILL.md")
    assert not [record for record in caplog.records
                if "builder-secret" in record.getMessage()]
    assert "builder-secret" not in caplog.text
    (span,) = loads(exporter)
    assert ordinals(span) == [0]


@pytest.mark.parametrize("order", ["singles_first", "read_all_first"])
def test_no_path_in_any_attribute_fuzzed(tracing, order):
    tracer, exporter, _ = tracing
    snapshot, _ = snapshot_of(CORPUS)
    version = sorted(CORPUS)
    with tracer.start_as_current_span("request"):
        if order == "read_all_first":
            snapshot.read_all()
            (first,) = loads(exporter)
            assert ordinals(first) == list(range(32))
            assert first.attributes[DROPPED] == 89
        for path in CORPUS:
            before = len(loads(exporter))
            snapshot.read_file(path)
            reported = order == "read_all_first" and version.index(path) < 32
            assert len(loads(exporter)) - before == (0 if reported else 1)
        if order == "singles_first":
            before = len(loads(exporter))
            snapshot.read_all()
            assert len(loads(exporter)) == before
    assert len(loads(exporter)) == (90 if order == "read_all_first" else 121)
    assert_no_path(exporter, len(CORPUS))


def test_no_path_fuzzed_linked_context(tracing):
    tracer, exporter, _ = tracing
    context = context_of(CORPUS)
    assert len(context.manifest.files) == 123
    with tracer.start_as_current_span("request"):
        context.read_all()
        for path in CORPUS:
            context.read_file("skills/refund/" + path)
    spans = exporter.get_finished_spans()
    assert len([span for span in spans if span.name == "context.load"]) == 1
    assert [len(ordinals(span)) for span in loads(exporter)] == [1] * len(CORPUS)
    assert_no_path(exporter, len(CORPUS))


def test_no_path_fuzzed_deepagents(tracing):
    pytest.importorskip("deepagents")
    from fi.context.adapters.deepagents import ReadOnlyContextBackend
    tracer, exporter, _ = tracing
    verified = context_of(CORPUS).read_all(trace=False)
    backend = ReadOnlyContextBackend(verified, authorize=lambda *args: None)
    paths = ["/skills/refund/" + path for path in CORPUS]
    with tracer.start_as_current_span("request"):
        for path in paths[:60]:
            backend.read(path)
        backend.download_files(paths[60:])
    assert [len(ordinals(span)) for span in loads(exporter)] == [1] * len(CORPUS)
    assert_no_path(exporter, len(CORPUS))


def test_unmanaged_builder_yields_only_count():
    item = vector("unmanaged_only_builder")
    files = [SimpleNamespace(path=path) for path in item["files"]]
    version = _files_read.version_paths(files)
    built = _files_read.files_read_attrs(version, item["steps"][0]["batch"])
    assert built.attrs == {UNMANAGED: 2}
    text = canonical(built.attrs)
    for word in ("private", "customer", "notes", "outside", "/"):
        assert word not in text


def test_unmanaged_sdk_read_is_failure_without_files_read(tracing):
    tracer, exporter, _ = tracing
    snapshot, _ = snapshot_of(vector("unmanaged_only_builder")["files"])
    with tracer.start_as_current_span("request"):
        with pytest.raises(KeyError):
            snapshot.read_file("private/customer-notes.md")
    (span,) = loads(exporter)
    assert span.status.status_code.name == "ERROR"
    assert span.attributes["error.type"] == "not_found"
    assert not [key for key in span.attributes if key.startswith(PREFIX)]
    assert "customer" not in str(span.attributes)


def test_over_limit_read_all_yields_32_and_dropped_count(tracing):
    tracer, exporter, _ = tracing
    snapshot, _ = snapshot_of(vector("over_limit_read_all")["files"])
    with tracer.start_as_current_span("request"):
        snapshot.read_all()
    (span,) = loads(exporter)
    assert ordinals(span) == list(range(32))
    assert all(type(item) is int for item in span.attributes[ORDINAL])
    assert span.attributes[DROPPED] == 6
    assert UNMANAGED not in span.attributes


def test_declared_and_failed_loads_have_no_files_read(tracing, make_snapshot):
    from fi.context.materialize import LockedLink
    from fi.context.snapshot import SnapshotIntegrityError
    from fi.telemetry._identity import verified_links
    tracer, exporter, _ = tracing
    snapshot, source = make_snapshot()
    context, _ = make_snapshot("agent_context")
    entry = LockedLink.model_validate(verified_links(context.read_all(trace=False))[0])
    with tracer.start_as_current_span("declared"):
        declare_skill(snapshot)
    with tracer.start_as_current_span("locked"):
        declare_skill(entry)
    source.corrupt = True
    with tracer.start_as_current_span("failed"):
        with pytest.raises(SnapshotIntegrityError):
            snapshot.read_file("SKILL.md")
    spans = loads(exporter)
    assert [span.attributes["fi.skill.load.via"] for span in spans] == [
        "explicit", "lock", "sdk.read_file"]
    assert spans[2].attributes["error.type"] == "integrity"
    for span in spans:
        assert not [key for key in span.attributes if key.startswith(PREFIX)]


def test_linked_unsorted_manifest_two_links(tracing):
    tracer, exporter, _ = tracing
    source = TwoLinkSource()
    context = SnapshotClient(source, kind="agent_context").resolve("support")
    served = [item.path for item in context.manifest.files]
    assert served == sorted(source.files, reverse=True)
    expected = [
        ("skills/refund/SKILL.md", [1], True, VERSION_ID),
        ("skills/refund/A.md", [0], False, VERSION_ID),
        ("skills/billing/z.md", [1], False, BILLING_VERSION),
        ("skills/billing/SKILL.md", [0], True, BILLING_VERSION),
    ]
    with tracer.start_as_current_span("request"):
        context.read_all()
        context.read_file("AGENTS.md")
        context.read_file(".futureagi/context.json")
        for path, *_ in expected:
            context.read_file(path)
    spans = loads(exporter)
    assert len(spans) == len(expected)
    for span, (_, ordinal, root, version_id) in zip(spans, expected):
        assert ordinals(span) == ordinal
        assert span.attributes["fi.skill.load.root_file"] is root
        assert span.attributes["fi.skill.version_id"] == version_id


def test_download_files_one_batch_per_path(tracing):
    pytest.importorskip("deepagents")
    from fi.context.adapters.deepagents import ReadOnlyContextBackend
    tracer, exporter, _ = tracing
    context = SnapshotClient(TwoLinkSource(), kind="agent_context").resolve("support")
    verified = context.read_all(trace=False)
    backend = ReadOnlyContextBackend(verified, authorize=lambda *args: None)
    refund = ["/skills/refund/reference/policy.md", "/skills/refund/A.md"]
    with tracer.start_as_current_span("request"):
        backend.download_files(refund)
        assert [ordinals(span) for span in loads(exporter)] == [[2], [0]]
        backend.download_files(refund)
        assert len(loads(exporter)) == 2
        backend.download_files(["/skills/billing/z.md", "/skills/billing/z.md"])
    assert [ordinals(span) for span in loads(exporter)] == [[2], [0], [1]]


async def test_async_reads_report_each_file(tracing):
    from fi.context.client import AsyncSnapshotClient

    class AsyncSource(Source):
        async def resolve(self, **kwargs):
            return super().resolve(**kwargs)

        async def chunk(self, *args, **kwargs):
            return super().chunk(*args, **kwargs)

    tracer, exporter, _ = tracing
    snapshot = await AsyncSnapshotClient(AsyncSource(), kind="skill").resolve("refund")
    with tracer.start_as_current_span("request"):
        await snapshot.read_file("reference/policy.md")
        await snapshot.read_file("SKILL.md")
        await snapshot.read_all()
    assert [ordinals(span) for span in loads(exporter)] == [[1], [0]]


def test_load_only_shares_files_read_history(tracing, make_snapshot):
    tracer, exporter, provider = tracing
    snapshot, _ = make_snapshot()
    configure(skills_tracing="load_only", tracer_provider=provider)
    with tracer.start_as_current_span("request"):
        snapshot.read_file("reference/policy.md")
        assert [ordinals(span) for span in loads(exporter)] == [[1]]
        configure(skills_tracing="on", tracer_provider=provider)
        snapshot.read_file("reference/policy.md")
        assert len(loads(exporter)) == 1
        snapshot.read_file("SKILL.md")
    assert [ordinals(span) for span in loads(exporter)] == [[1], [0]]


def test_unverified_manifest_emits_nothing(tracing):
    tracer, exporter, _ = tracing
    paths = ["SKILL.md", "reference/policy.md"]
    unverified, texts = snapshot_of(paths, digest_override="sha256:" + "0" * 64)
    verified, _ = snapshot_of(paths)
    with tracer.start_as_current_span("request") as request:
        assert unverified.read_file("SKILL.md") == texts["SKILL.md"]
        assert loads(exporter) == []
        assert history(request).files_read == {}
        verified.read_file("SKILL.md")
    (span,) = loads(exporter)
    assert ordinals(span) == [0]


def test_files_read_history_is_one_bitmask(tracing):
    tracer, exporter, _ = tracing
    paths = ["SKILL.md"] + [f"ref/f{i:03d}.md" for i in range(199)]
    snapshot, _ = snapshot_of(paths)
    with tracer.start_as_current_span("request") as request:
        for path in paths:
            snapshot.read_file(path)
    assert len(loads(exporter)) == 200
    state = history(request)
    assert state.files_read == {(VERSION_ID, "delivered"): (1 << 200) - 1}
    assert state.loads == set()
    assert sys.getsizeof(state.files_read[(VERSION_ID, "delivered")]) <= 64

    traces = Registry()
    owners = [traces.owner(i) for i in range(4096)]
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for i, owner in enumerate(owners):
            owner.history.files_read[(VERSION_ID, "delivered")] = (1 << 200) - 1 - i
        growth = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    assert growth < 4 * 1024 * 1024


def test_traceai_pair_keeps_32_ordinals(pair, monkeypatch):
    tracer, exporter = pair
    monkeypatch.delenv("FI_SKILLS_TRACING", raising=False)
    snapshot, _ = snapshot_of(vector("over_limit_read_all")["files"])
    with tracer.start_as_current_span("request"):
        snapshot.read_all()
    (span,) = loads(exporter)
    assert ordinals(span) == list(range(32))
    assert all(type(item) is int for item in span.attributes[ORDINAL])
    assert span.attributes[DROPPED] == 6
    for other in exporter.get_finished_spans():
        if other.name != "skill.load":
            assert not [key for key in other.attributes if key.startswith(PREFIX)]
