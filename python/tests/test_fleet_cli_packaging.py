"""Packaging, export, and CLI entry-point tests for `fi.fleet` and `futureagi-py`."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    import tomli as tomllib  # type: ignore[no-redef]


PYTHON_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PYTHON_ROOT.parent


def test_pyproject_declares_futureagi_cli_script_and_valid_extras():
    pyproject = tomllib.loads((PYTHON_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = pyproject["tool"]["poetry"]["scripts"]
    # Not "futureagi": that command belongs to the npm package @future-agi/cli.
    assert scripts == {"futureagi-py": "fi._cli.main:main"}

    declared_extras = set(pyproject["tool"]["poetry"]["extras"].keys())
    # Every `futureagi[extra]` reference in root and python READMEs must exist in pyproject.toml.
    for readme_path in (REPO_ROOT / "README.md", PYTHON_ROOT / "README.md"):
        text = readme_path.read_text(encoding="utf-8")
        referenced = set(re.findall(r"futureagi\[([a-zA-Z0-9_-]+)\]", text))
        unknown = referenced - declared_extras
        assert not unknown, f"{readme_path} references undeclared extras: {sorted(unknown)}"


def test_help_hints_and_docs_name_the_command_that_the_package_installs():
    files = [
        *(PYTHON_ROOT / "fi").rglob("*.py"),
        *(REPO_ROOT / "docs").glob("*.md"),
        REPO_ROOT / "README.md",
        PYTHON_ROOT / "README.md",
    ]
    old_name = re.compile(r"\bfutureagi (?:sandbox|evals|experiments|--help|--version)|bin/futureagi\b(?!-py)")
    assert [str(path) for path in files if old_name.search(path.read_text(encoding="utf-8"))] == []


def test_fi_fleet_and_fleet_client_exports():
    import fi
    import fi.fleet as fleet_mod
    from fi import AsyncFleetClient, FleetClient
    from fi.fleet import (
        AsyncFleetClient as FleetAsyncClient,
        FleetClient as FleetSyncClient,
        FleetMode,
    )

    assert fi.fleet is fleet_mod
    assert FleetClient is FleetSyncClient
    assert AsyncFleetClient is FleetAsyncClient
    assert "FleetClient" in fi.__all__
    assert "fleet" in fi.__all__
    assert FleetMode is not None


def test_futureagi_cli_entry_point_and_subcommands(capsys):
    from fi._cli.main import build_parser, main

    parser = build_parser()
    assert parser.prog == "futureagi-py"

    rc = main([])
    captured = capsys.readouterr()
    assert rc == 0
    assert "sandbox" in captured.out
    assert "evals" in captured.out


def test_futureagi_cli_module_invocation():
    proc = subprocess.run(
        [sys.executable, "-m", "fi._cli", "--help"],
        env={"PYTHONPATH": str(PYTHON_ROOT), "PATH": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("usage: futureagi-py ")
    assert "sandbox" in proc.stdout
    assert "evals" in proc.stdout
