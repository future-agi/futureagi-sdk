"""declare_skill(installed=...) re-verifies an installed skill against disk on every call."""
import base64
import gc
import json
import logging
import os
import warnings
from pathlib import Path

import pytest
from fi.context.lock import manifest_digest
from fi.skills import InstalledSkill, installed
from fi.telemetry import declare_skill

VECTORS = json.loads((Path(__file__).parent / "vectors/ownership_v1.json").read_text())["vectors"]
DEBUG_LINE = "futureagi: telemetry bridge unavailable"


def write_project(root, vector):
    root = root.resolve()
    files = dict(vector["files"])
    if vector["receipt"] is not None:
        files[".futureagi/skills/ownership.json"] = base64.b64encode(vector["receipt"].encode()).decode()
    if vector["lock"] is not None:
        files[".futureagi-skills.lock.json"] = base64.b64encode(vector["lock"].encode()).decode()
    for path, content in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(content))
    return root


def loads(exporter):
    return [s for s in exporter.get_finished_spans() if s.name == "skill.load"]


def debug_lines(caplog):
    return [r for r in caplog.records if r.name == "futureagi.telemetry" and r.getMessage() == DEBUG_LINE]


@pytest.mark.parametrize("vector", VECTORS, ids=lambda v: v["name"])
def test_ownership_vectors(tracing, tmp_path, vector):
    tracer, exporter, _ = tracing
    project = write_project(tmp_path, vector)
    with tracer.start_as_current_span("request"):
        declare_skill(installed=(project, vector["skill"]))
    expected = vector["expected"]
    if expected["outcome"] == "none":
        assert loads(exporter) == []
        return
    (load,) = loads(exporter)
    attrs = load.attributes
    assert attrs["fi.skill.load.via"] == "lock"
    assert attrs["fi.skill.name"] == "refund"
    if expected["outcome"] == "local_modification":
        assert load.status.status_code.name == "ERROR"
        assert attrs["error.type"] == "local_modification"
        assert not {"fi.skill.id", "fi.skill.version_id", "fi.skill.digest", "fi.skill.version",
                    "fi.skill.load.evidence"} & set(attrs)
        return
    identity = expected["identity"]
    assert load.status.status_code.name == "UNSET"
    assert "error.type" not in attrs
    assert attrs["fi.skill.id"] == identity["skill_id"]
    assert attrs["fi.skill.version_id"] == identity["version_id"]
    assert attrs["fi.skill.digest"] == identity["digest"]
    assert attrs["fi.skill.version"] == identity["version"]
    assert attrs["fi.skill.load.evidence"] == "declared"
    assert attrs["fi.skill.load.cached"] is True
    assert attrs["fi.skill.load.root_file"] is True
    assert attrs["fi.skill.files"] == identity["files"]
    assert attrs["fi.skill.bytes"] == identity["bytes"]
    requested = identity["requested"]
    if "label" in requested:
        assert attrs["fi.skill.requested_label"] == requested["label"]
        assert "fi.skill.requested_version" not in attrs
    else:
        assert attrs["fi.skill.requested_version"] == requested["version"]
        assert "fi.skill.requested_label" not in attrs


@pytest.mark.parametrize("vector", [v for v in VECTORS if v["expected"]["outcome"] == "identity"], ids=lambda v: v["name"])
def test_identity_vectors_are_self_consistent(vector):
    # The expected digest is the installer's bundle digest of the skill's own files.
    prefix = next(p for p in (".claude/skills/refund/", ".agents/skills/refund/") if any(k.startswith(p) for k in vector["files"]))
    files = {k[len(prefix):]: base64.b64decode(v) for k, v in vector["files"].items() if k.startswith(prefix)}
    assert manifest_digest(files) == vector["expected"]["identity"]["digest"]


def test_handle_forms_are_equivalent(tracing, tmp_path):
    tracer, exporter, _ = tracing
    vector = next(v for v in VECTORS if v["name"] == "claude-code-match")
    project = write_project(tmp_path, vector)
    handle = installed(project, "refund")
    assert handle == InstalledSkill(str(project), "refund")
    for call in (lambda: declare_skill(handle), lambda: declare_skill(installed=handle),
                 lambda: declare_skill(installed=(str(project), "refund"))):
        exporter.clear()
        with tracer.start_as_current_span("request"):
            call()
        assert [s.attributes["fi.skill.version_id"] for s in loads(exporter)] == [vector["expected"]["identity"]["version_id"]]


def test_each_call_rechecks_the_files(tracing, tmp_path):
    tracer, exporter, _ = tracing
    vector = next(v for v in VECTORS if v["name"] == "claude-code-match")
    project = write_project(tmp_path, vector)
    with tracer.start_as_current_span("request"):
        declare_skill(installed=(project, "refund"))
        (project / ".claude/skills/refund/reference/policy.md").write_bytes(b"Edited after install.\n")
        declare_skill(installed=(project, "refund"))
    first, second = loads(exporter)
    assert first.status.status_code.name == "UNSET" and first.attributes["fi.skill.load.evidence"] == "declared"
    assert second.status.status_code.name == "ERROR" and second.attributes["error.type"] == "local_modification"


def test_handle_reads_nothing_until_used(tmp_path):
    handle = installed(tmp_path / "does-not-exist", "refund")
    assert handle.name == "refund"


@pytest.mark.parametrize("call", [
    lambda project: declare_skill(installed="refund"),
    lambda project: declare_skill(installed=(project,)),
    lambda project: declare_skill(installed=(project, "refund", "extra")),
    lambda project: declare_skill(installed=(project, 3)),
    lambda project: declare_skill(installed=[project, "refund"]),
    lambda project: declare_skill(object()),
    lambda project: declare_skill(),
    lambda project: declare_skill(installed(project, "refund"), installed=(project, "refund")),
], ids=["string", "one-item", "three-items", "non-string-name", "list", "unknown-object", "no-argument", "handle-twice"])
def test_unsupported_input_logs_once_and_records_nothing(tracing, tmp_path, caplog, call):
    tracer, exporter, _ = tracing
    vector = next(v for v in VECTORS if v["name"] == "claude-code-match")
    project = write_project(tmp_path, vector)
    caplog.set_level(logging.DEBUG, logger="futureagi.telemetry")
    with tracer.start_as_current_span("request"):
        assert call(project) is None
        assert call(project) is None
    assert loads(exporter) == []
    assert len(debug_lines(caplog)) == 1


def test_snapshot_and_installed_together_are_refused(tracing, tmp_path, caplog, make_snapshot):
    tracer, exporter, _ = tracing
    snapshot, _ = make_snapshot()
    vector = next(v for v in VECTORS if v["name"] == "claude-code-match")
    project = write_project(tmp_path, vector)
    caplog.set_level(logging.DEBUG, logger="futureagi.telemetry")
    with tracer.start_as_current_span("request"):
        declare_skill(snapshot, installed=(project, "refund"))
    assert loads(exporter) == []
    assert len(debug_lines(caplog)) == 1


def test_lock_without_receipt_logs_once_and_records_nothing(tracing, tmp_path, caplog):
    tracer, exporter, _ = tracing
    project = write_project(tmp_path, next(v for v in VECTORS if v["name"] == "lock-only"))
    caplog.set_level(logging.DEBUG, logger="futureagi.telemetry")
    with tracer.start_as_current_span("request"):
        declare_skill(installed=(project, "refund"))
    assert loads(exporter) == []
    assert len(debug_lines(caplog)) == 1


def test_tracing_off_reads_nothing(tracing, tmp_path, monkeypatch):
    tracer, exporter, _ = tracing
    import fi.skills._installed as module
    monkeypatch.setenv("FI_SKILLS_TRACING", "off")
    monkeypatch.setattr(module, "verify_installed", lambda handle: pytest.fail("verified while tracing is off"))
    project = write_project(tmp_path, next(v for v in VECTORS if v["name"] == "claude-code-match"))
    with tracer.start_as_current_span("request"):
        declare_skill(installed=(project, "refund"))
    assert loads(exporter) == []


def _replace_owned_file(project, path, kind):
    # Identical bytes outside the skill's directory, so only the link itself differs.
    content = path.read_bytes()
    path.unlink()
    if kind == "directory":
        path.mkdir()
    elif kind == "symlink":
        target = project / "elsewhere.md"
        target.write_bytes(content)
        path.symlink_to(target)
    else:
        source = project / "hardlink-source.md"
        source.write_bytes(content)
        os.link(source, path)


@pytest.mark.parametrize("kind", ["directory", "symlink", "hardlink"])
def test_owned_path_that_is_not_a_regular_file_is_a_local_modification(tracing, tmp_path, kind):
    tracer, exporter, _ = tracing
    project = write_project(tmp_path, next(v for v in VECTORS if v["name"] == "claude-code-match"))
    _replace_owned_file(project, project / ".claude/skills/refund/reference/policy.md", kind)
    fds = Path("/proc/self/fd")
    before = len(list(fds.iterdir())) if fds.is_dir() else None
    with tracer.start_as_current_span("request"):
        declare_skill(installed=(project, "refund"))
    (load,) = loads(exporter)
    assert load.status.status_code.name == "ERROR"
    assert load.attributes["error.type"] == "local_modification"
    if before is not None:
        assert len(list(fds.iterdir())) == before


def test_installed_check_leaves_no_unclosed_file(tracing, tmp_path):
    # A ResourceWarning raised by a finalizer is reported, not raised, even under an
    # "error" filter, so record every one and assert there were none.
    tracer, exporter, _ = tracing
    project = write_project(tmp_path, next(v for v in VECTORS if v["name"] == "claude-code-match"))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        with tracer.start_as_current_span("request"):
            declare_skill(installed=(project, "refund"))
        gc.collect()
    assert [str(w.message) for w in caught if issubclass(w.category, ResourceWarning)] == []
    assert len(loads(exporter)) == 1
