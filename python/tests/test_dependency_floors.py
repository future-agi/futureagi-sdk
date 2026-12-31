"""Verify workspace packaging hygiene and minimum dependency constraints."""

from __future__ import annotations

import json
from importlib.metadata import requires
from pathlib import Path

import pytest
from packaging.requirements import Requirement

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


@pytest.mark.parametrize(
    ("package", "version", "accepted"),
    [
        # A company that fixes the versions of 2024 can install the SDK.
        ("requests", "2.32.2", True),
        ("urllib3", "2.2.0", True),
        ("idna", "3.7", True),
        ("anyio", "4.0.0", True),
        # The first certifi without the certificate authority of GHSA-6q48-6c7w-9gw2.
        ("certifi", "2026.7.22", False),
        ("certifi", "2026.10.18", True),
    ],
)
def test_python_dependency_minimums(package, version, accepted):
    needed = [r.specifier for r in map(Requirement, requires("futureagi")) if r.name == package]
    assert needed
    assert all(specifier.contains(version) for specifier in needed) == accepted


@pytest.mark.parametrize("extra", ["otel", "gateway-otel"])
def test_tracing_extras_allow_the_opentelemetry_of_agent_learning_kit(extra):
    needed = {
        requirement.name: requirement.specifier
        for requirement in map(Requirement, requires("futureagi"))
        if requirement.marker and requirement.marker.evaluate({"extra": extra})
        and not requirement.marker.evaluate({"extra": ""})
    }
    assert set(needed) == {"opentelemetry-api", "opentelemetry-sdk"}
    assert all(specifier.contains("1.42.1") for specifier in needed.values())
