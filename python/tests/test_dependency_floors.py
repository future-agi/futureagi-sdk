"""Verify workspace packaging hygiene and minimum dependency constraints."""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_typescript_workspace_is_private_and_drops_retired_package():
    root_pkg = json.loads((REPO_ROOT / "typescript" / "package.json").read_text(encoding="utf-8"))
    assert root_pkg.get("private") is True
    deps = root_pkg.get("dependencies", {})
    assert "@future-agi/ai-evaluation" not in deps

    workspace_yaml = (REPO_ROOT / "typescript" / "pnpm-workspace.yaml").read_text(encoding="utf-8")
    assert "ai-evaluation" not in workspace_yaml
    assert "futureagi" in workspace_yaml


def test_typescript_sdk_dependency_floors():
    sdk_pkg = json.loads(
        (REPO_ROOT / "typescript" / "futureagi" / "package.json").read_text(encoding="utf-8")
    )
    deps = sdk_pkg["dependencies"]
    assert deps["axios"] == "^1.20.0"
    assert deps["uuid"] == "^11.1.1"


def test_python_pyproject_declares_updated_floors():
    pyproject = (REPO_ROOT / "python" / "pyproject.toml").read_text(encoding="utf-8")
    for expected in (
        "certifi = \">=2026.10.18\"",
        "idna = \">=3.15\"",
        "version = \">=2.33.0\", python = \">=3.10\"",
        "version = \">=2.8.0\", python = \">=3.10\"",
        "version = \">=4.14.2,<5.0\", python = \">=3.10\"",
        "version = \">=1.45.2\", python = \">=3.10\", optional = true",
    ):
        assert expected in pyproject, f"Missing constraint {expected!r} in python/pyproject.toml"
