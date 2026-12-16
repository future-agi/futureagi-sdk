from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from fi.context.journal import SKILLS_OWNERSHIP
from fi.context.lock import (
    CONTEXT_LOCK,
    InstallationError,
    Lease,
    Selector,
    SkillIdentity,
    SourceBundle,
    canonical_json,
    manifest_digest,
    parse_lock,
)
from fi.context.materialize import validate_bundle
from fi.skills.installer import (
    SkillBundle,
    SkillOwnership,
    apply_skill_plan,
    plan_install_skill,
    verify_skills,
)
from test_materializer import apply, bundle, plan


@pytest.mark.parametrize(
    "mount",
    ["skills/refunds", "skills/refunds//", "skills/Refunds/", "skills/refunds/extra/"],
)
def test_descriptor_mount_is_exact_not_silently_normalized(mount):
    source = bundle()
    files = dict(source.files)
    descriptor = json.loads(files[".futureagi/context.json"])
    descriptor["links"][0]["mount"] = mount
    files[".futureagi/context.json"] = canonical_json(descriptor)
    source = SourceBundle(
        identity=source.identity.model_copy(update={"digest": manifest_digest(files)}),
        lease=source.lease,
        files=files,
    )
    with pytest.raises(InstallationError) as failure:
        validate_bundle(source)
    assert failure.value.code == "integrity_failure"


def test_compiled_file_limit_includes_descriptor_and_root():
    valid = bundle(
        linked=False, extra={f"references/{i}.md": b"Reference" for i in range(998)}
    )
    assert len(valid.files) == 1000
    validate_bundle(valid)
    with pytest.raises(ValueError):
        bundle(
            linked=False, extra={f"references/{i}.md": b"Reference" for i in range(999)}
        )


def test_context_install_accepts_1000_files_and_keeps_legacy_lock_compatible(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    legacy_project = tmp_path / "legacy"
    legacy_project.mkdir()
    apply(plan(bundle(linked=False), legacy_project))
    legacy_lock = parse_lock((legacy_project / CONTEXT_LOCK).read_bytes())
    assert legacy_lock.schema_version == 1
    assert len(legacy_lock.files) == 2

    large_project = tmp_path / "large"
    large_project.mkdir()
    large = bundle(
        linked=False, extra={f"references/{i}.md": b"Ref" for i in range(998)}
    )
    apply(plan(large, large_project))
    loaded = parse_lock((large_project / CONTEXT_LOCK).read_bytes())
    assert loaded.schema_version == 1
    assert len(loaded.files) == 1000


def _skill_bundle(
    extra_count: int, *, name: str = "refunds", number: int = 5
) -> SkillBundle:
    files = {
        "SKILL.md": (
            f"---\nname: {name}\ndescription: Use for policy requests.\n---\n"
            "Policy version 1.\n"
        ).encode(),
    }
    for i in range(extra_count):
        files[f"references/{i}.md"] = b"Supporting policy"
    return SkillBundle(
        identity=SkillIdentity(
            origin="https://registry.example.invalid",
            organization_id=str(UUID(int=1)),
            workspace_id=str(UUID(int=2)),
            skill_id=str(UUID(int=number)),
            name=name,
            version=1,
            version_id=str(UUID(int=number * 100 + 1)),
            digest=manifest_digest(files),
            requested=Selector(label="production"),
        ),
        lease=Lease(
            resolution_id="synthetic-leaf-lease",
            resolution_expires_at=(
                datetime.now(timezone.utc) + timedelta(minutes=10)
            ).isoformat(),
        ),
        files=files,
    )


def test_skill_install_accepts_1000_files_rejects_1001_and_reads_legacy_ownership(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    legacy_project = tmp_path / "legacy-skill"
    legacy_project.mkdir()
    apply_skill_plan(
        plan_install_skill(
            _skill_bundle(1),
            project=legacy_project,
            profile="codex",
            allow_preview=True,
        ),
        authorize=lambda _auth: None,
        quiescent=True,
    )
    legacy_ownership = SkillOwnership.model_validate_json(
        (legacy_project / SKILLS_OWNERSHIP).read_bytes()
    )
    assert legacy_ownership.schema_version == 1
    assert len(legacy_ownership.skills[0].files) == 2

    large_project = tmp_path / "large-skill"
    large_project.mkdir()
    apply_skill_plan(
        plan_install_skill(
            _skill_bundle(999),
            project=large_project,
            profile="codex",
            allow_preview=True,
        ),
        authorize=lambda _auth: None,
        quiescent=True,
    )
    large_ownership = SkillOwnership.model_validate_json(
        (large_project / SKILLS_OWNERSHIP).read_bytes()
    )
    assert large_ownership.schema_version == 1
    assert len(large_ownership.skills[0].files) == 1000
    assert verify_skills(project=large_project)["differences"] == []

    with pytest.raises(ValueError):
        _skill_bundle(1000)


@pytest.mark.parametrize(
    "paths",
    [
        ("references/A.md", "references/a.md"),
        ("references/é.md", "references/é.md"),
        ("references/item", "references/item/nested.md"),
    ],
)
def test_cross_platform_path_collisions_fail_before_materialization(paths):
    with pytest.raises(InstallationError) as failure:
        bundle(linked=False, extra={p: b"Reference" for p in paths})
    assert failure.value.code == "path_collision"
