"""CLI scope and project selection regressions; HTTP is mocked at its boundary."""
from __future__ import annotations

import json
import subprocess
import sys
from uuid import UUID

import httpx
import pytest
from fi.context import __main__ as cli
from fi.context.campaigns import target_plan
from fi.context.lock import CONTEXT_LOCK, parse_lock
from fi.context.materialize import inspect_plan, plan_remove, verify
from fi.platform import Client
from fi.skills.__main__ import main as skills_main
from test_materializer import apply, bundle, plan


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    path = tmp_path / "repo"
    path.mkdir()
    return path


@pytest.mark.parametrize("command", ["verify", "update", "remove"])
@pytest.mark.parametrize("caller_lock", [False, True])
def test_default_lock_follows_project(project, tmp_path, monkeypatch, capsys, command, caller_lock):
    source = bundle()
    apply(plan(source, project))
    monkeypatch.chdir(tmp_path)
    if caller_lock:
        # A caller's unrelated lock must never participate in project selection.
        (tmp_path / CONTEXT_LOCK).write_text("not this project's lock")
    monkeypatch.setattr(cli.Registry, "__init__", lambda self: None)
    monkeypatch.setattr(cli.Registry, "check_scope", lambda self, identity: None)
    monkeypatch.setattr(cli.Registry, "resolve", lambda self, *a, **kw: source)
    monkeypatch.setattr(cli.Registry, "close", lambda self: None)
    args = [command, "--project", str(project)]
    if command == "update":
        args += ["--check"]
    elif command == "remove":
        args += ["--plan", str(tmp_path / "remove.json")]
    assert cli.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    if command == "verify":
        assert result["verified"]
    elif command == "update":
        assert result["update_available"] is False
    else:
        assert (tmp_path / "remove.json").is_file()


@pytest.mark.parametrize("command", ["verify", "remove"])
def test_isolated_cli_from_outside_project(project, tmp_path, command):
    apply(plan(bundle(), project))
    args = [sys.executable, "-I", "-m", "fi.context", command, "--project", str(project)]
    if command == "remove":
        args += ["--plan", str(tmp_path / "remove.json")]
    result = subprocess.run(args, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "error" not in json.loads(result.stdout)


@pytest.mark.parametrize("command", ["verify", "restore"])
@pytest.mark.parametrize("lock_name", [CONTEXT_LOCK, "retained.json"])
def test_explicit_lock_stays_caller_relative(project, tmp_path, monkeypatch, capsys, command, lock_name):
    source = bundle()
    apply(plan(source, project))
    retained = tmp_path / lock_name
    retained.write_bytes((project / CONTEXT_LOCK).read_bytes())
    if command == "verify":
        # External-lock verification must not need the default project lock.
        (project / CONTEXT_LOCK).unlink()
    else:
        # Restore keeps current ownership but resolves the retained older release.
        apply(plan(bundle(version=2), project, operation="update"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.Registry, "__init__", lambda self: None)
    monkeypatch.setattr(cli.Registry, "check_scope", lambda self, identity: None)
    resolved = []
    def resolve(self, name, **kwargs):
        resolved.append((name, kwargs))
        return source
    monkeypatch.setattr(cli.Registry, "resolve", resolve)
    monkeypatch.setattr(cli.Registry, "close", lambda self: None)
    args = [command, "--project", str(project), "--lock", lock_name]
    if command == "restore":
        args += ["--allow-preview", "--plan", str(tmp_path / "restore.json")]
    assert cli.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    if command == "verify":
        assert result["verified"]
    else:
        assert resolved == [(source.identity.name, {"version": source.identity.version})]
        assert (tmp_path / "restore.json").is_file()


def configure(monkeypatch):
    for key, value in {
        "ORIGIN": "https://registry.example.invalid",
        "ORGANIZATION_ID": str(UUID(int=1)),
        "WORKSPACE_ID": str(UUID(int=2)),
        "CREDENTIAL": "synthetic-scoped-credential",
    }.items():
        monkeypatch.setenv("FI_CONTEXT_" + key, value)


@pytest.mark.parametrize("main", [cli.main, skills_main], ids=["context", "skill"])
def test_wrong_organization_is_sent_and_denied_before_plan(project, tmp_path, monkeypatch, capsys, main):
    configure(monkeypatch)
    wrong_org = str(UUID(int=99))
    monkeypatch.setenv("FI_CONTEXT_ORGANIZATION_ID", wrong_org)
    requests = []
    def handle(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Context synthetic-scoped-credential"
        assert request.headers["X-Workspace-Id"] == str(UUID(int=2))
        assert request.headers["X-Organization-Id"] == wrong_org
        return httpx.Response(403, json={"code": "context_scope_mismatch"})
    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        monkeypatch.setattr(cli, "Client", lambda **kwargs: Client(http_client=http, **kwargs))
        output = tmp_path / "plan.json"
        assert main(["plan", "--name", "team-policy", "--client", "codex", "--project", str(project), "--allow-preview", "--out", str(output)]) == 3
    assert len(requests) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "context_scope_mismatch"
    assert not output.exists()
    assert list(project.iterdir()) == []


@pytest.mark.parametrize("main", [cli.main, skills_main], ids=["context", "skill"])
@pytest.mark.parametrize("scope", ["ORGANIZATION_ID", "WORKSPACE_ID"])
@pytest.mark.parametrize("value", ["not-a-uuid", "bad\r\nInjected: value"])
def test_invalid_scope_fails_before_transport(project, tmp_path, monkeypatch, capsys, main, scope, value):
    configure(monkeypatch)
    monkeypatch.setenv("FI_CONTEXT_" + scope, value)
    def unexpected_client(**kwargs):
        pytest.fail("Invalid scope must be rejected before constructing the transport")
    monkeypatch.setattr(cli, "Client", unexpected_client)
    assert main(["plan", "--name", "team-policy", "--client", "codex", "--project", str(project), "--out", str(tmp_path / "plan.json")]) == 3
    output = capsys.readouterr().out
    assert json.loads(output)["error"]["code"] == "configuration_invalid"
    assert value not in output


def test_scope_uuids_are_canonicalized(monkeypatch):
    configure(monkeypatch)
    monkeypatch.setenv("FI_CONTEXT_ORGANIZATION_ID", "{AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA}")
    captured = {}
    monkeypatch.setattr(cli, "Client", lambda **kwargs: captured.update(kwargs))
    registry = cli.Registry()
    assert registry.organization_id == "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    assert captured["default_headers"] == {"X-Organization-Id": registry.organization_id}
    assert captured["workspace_id"] == str(UUID(int=2))


def git(project, *args):
    return subprocess.run(
        ["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def stub_registry(monkeypatch, source):
    monkeypatch.setattr(cli.Registry, "__init__", lambda self: None)
    monkeypatch.setattr(cli.Registry, "check_scope", lambda self, identity: None)
    monkeypatch.setattr(cli.Registry, "resolve", lambda self, *a, **kw: source)
    monkeypatch.setattr(cli.Registry, "authorize", lambda self, auth: None)
    monkeypatch.setattr(cli.Registry, "close", lambda self: None)


def test_restore_applies_and_verifies_the_lock_of_one_reviewed_commit(project, monkeypatch, capsys):
    source = bundle()
    apply(plan(source, project))
    git(project, "init", "-q")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "reviewed")
    reviewed = git(project, "rev-parse", "HEAD")
    reviewed_lock = (project / CONTEXT_LOCK).read_bytes()
    apply(plan(bundle(version=2), project, operation="update"))
    assert (project / CONTEXT_LOCK).read_bytes() != reviewed_lock
    stub_registry(monkeypatch, source)
    args = ["restore", "--project", str(project), "--lock-from-git", reviewed, "--allow-preview"]
    # Without a plan file the restore must state quiescence; nothing is written before that.
    changed = (project / CONTEXT_LOCK).read_bytes()
    assert cli.main([*args, "--apply"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "quiescence_required"
    assert (project / CONTEXT_LOCK).read_bytes() == changed
    assert cli.main([*args, "--apply", "--quiescent"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "restored" and result["verification"]["verified"] is True
    assert parse_lock((project / CONTEXT_LOCK).read_bytes()).version == 1
    assert not list(project.glob("*.plan*"))


@pytest.mark.parametrize("ref", ["main", "--output=x", "abc123", "0" * 40])
def test_restore_from_git_refuses_unvalidated_or_unknown_commits(project, monkeypatch, capsys, ref):
    source = bundle()
    apply(plan(source, project))
    git(project, "init", "-q")
    stub_registry(monkeypatch, source)
    before = (project / CONTEXT_LOCK).read_bytes()
    code = cli.main(["restore", "--project", str(project), f"--lock-from-git={ref}", "--allow-preview", "--apply", "--quiescent"])
    assert code == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] in {"invalid_commit", "input_missing"}
    assert (project / CONTEXT_LOCK).read_bytes() == before


def test_lock_from_git_cannot_be_combined_with_an_explicit_lock(project, capsys):
    assert cli.main(["restore", "--project", str(project), "--lock", "x.json", "--lock-from-git", "0" * 40, "--apply", "--quiescent"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_arguments"


# Windows-1252 curly quotes (0x92) are not valid UTF-8.
CP1252_RULES = b"Team rules \x92quoted\x92\n"
UTF8_RULES = "Règles de l’équipe 🚀\n".encode()


@pytest.mark.parametrize(("profile", "name"), [("codex", "AGENTS.md"), ("claude-code", "AGENTS.md"), ("claude-code", "CLAUDE.md")])
def test_non_utf8_local_instructions_are_adopted_with_their_bytes(project, profile, name):
    (project / name).write_bytes(CP1252_RULES)
    prepared = plan(bundle(), project, profile=profile, adopt_local=True)
    assert encoding_warnings(prepared.review()) == [name]
    diffs = {row["path"]: row["diff"] for row in inspect_plan(prepared, include_diff=True)["diffs"]}
    assert "Team rules ?quoted?" in diffs[name]
    exported = target_plan(prepared, repository_id="1", base_commit="0" * 40, binding_revision=1, campaign_revision=1)
    row = next(row for row in exported["changes"] if row["path"] == name)
    assert "Team rules ?quoted?" in row["diff_preview"]
    apply(prepared)
    assert (project / name).read_bytes().endswith(CP1252_RULES)
    assert verify(project=project)["verified"]


def encoding_warnings(review):
    """The files that the one warning about text encodings names."""
    warnings = [text for text in review["warnings"] if text.startswith("Not UTF-8 text: ")]
    assert len(warnings) <= 1
    return warnings[0].split(": ")[1].split(". ")[0].split(", ") if warnings else []


def test_the_digest_of_a_plan_does_not_depend_on_the_encoding_warning(project):
    """A plan that an earlier release wrote for such a file can still be applied."""
    (project / "AGENTS.md").write_bytes(CP1252_RULES)
    prepared = plan(bundle(), project, adopt_local=True)
    assert not [text for text in prepared.warnings if "UTF-8" in text]


def test_cli_installs_updates_and_removes_next_to_non_utf8_instructions(project, tmp_path, monkeypatch, capsys):
    (project / "AGENTS.md").write_bytes(CP1252_RULES)
    in_project = ["--project", str(project)]

    def run(*args):
        assert cli.main(list(args)) == 0
        return json.loads(capsys.readouterr().out)

    def run_plan(name, *args):
        output = tmp_path / name
        assert encoding_warnings(run(*args, "--plan", str(output))) == ["AGENTS.md"]
        shown = run("inspect", "--plan", str(output), "--diff")
        assert encoding_warnings(shown) == ["AGENTS.md"]
        assert "Team rules ?quoted?" in next(row["diff"] for row in shown["diffs"] if row["path"] == "AGENTS.md")
        run("apply", "--plan", str(output), "--quiescent")

    stub_registry(monkeypatch, bundle())
    run_plan("install.json", "plan", "--name", "team-policy", "--client", "codex", *in_project, "--adopt-local", "--allow-preview")
    assert (project / "AGENTS.md").read_bytes().endswith(CP1252_RULES)
    stub_registry(monkeypatch, bundle(version=2, root=b"# Team instructions\nUse the new policy.\n"))
    run_plan("update.json", "update", *in_project, "--allow-preview")
    assert b"Use the new policy." in (project / "AGENTS.md").read_bytes()
    run_plan("remove.json", "remove", *in_project)
    assert (project / "AGENTS.md").read_bytes() == CP1252_RULES


@pytest.mark.parametrize(("profile", "name"), [("codex", "AGENTS.md"), ("claude-code", "CLAUDE.md")])
def test_non_ascii_utf8_local_instructions_still_plan_diff_export_and_apply(project, tmp_path, capsys, profile, name):
    (project / name).write_bytes(UTF8_RULES)
    prepared = plan(bundle(), project, profile=profile, adopt_local=True)
    diffs = {row["path"]: row["diff"] for row in inspect_plan(prepared, include_diff=True)["diffs"]}
    assert "é" in diffs[name] and "🚀" in diffs[name]
    plan_file = tmp_path / "plan.json"
    plan_file.write_bytes(prepared.to_bytes())
    assert cli.main(["inspect", "--plan", str(plan_file), "--diff"]) == 0
    shown = {row["path"]: row["diff"] for row in json.loads(capsys.readouterr().out)["diffs"]}
    assert shown[name] == diffs[name]
    exported = target_plan(prepared, repository_id="1", base_commit="0" * 40, binding_revision=1, campaign_revision=1)
    row = next(row for row in exported["changes"] if row["path"] == name)
    assert row["ownership"] == "adopted"
    assert "é" in row["diff_preview"] and "🚀" in row["diff_preview"]
    apply(prepared)
    assert (project / name).read_bytes().endswith(UTF8_RULES)


@pytest.mark.parametrize(("prefix", "suffix"), [
    (b"", CP1252_RULES),
    (CP1252_RULES, b""),
    # "é" (C3 A9) split across the managed block: each side alone is not UTF-8, the two joined are.
    (b"Team rules \xc3", b"\xa9quipe\n"),
], ids=["invalid-suffix", "invalid-prefix", "character-split-across-block"])
def test_non_utf8_text_around_the_block_survives_update_restore_and_remove(project, prefix, suffix):
    apply(plan(bundle(), project))
    agents = project / "AGENTS.md"
    agents.write_bytes(prefix + agents.read_bytes() + suffix)
    for make in (
        lambda: plan(bundle(version=2), project, operation="update"),
        lambda: plan(bundle(), project, operation="restore"),
        lambda: plan_remove(project=project),
    ):
        prepared = make()
        assert inspect_plan(prepared, include_diff=True)["diffs"]
        apply(prepared)
        content = agents.read_bytes()
        assert content.startswith(prefix) and content.endswith(suffix)
    assert content == prefix + suffix
