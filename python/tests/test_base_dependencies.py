"""Keep unused sdist-only dependencies out of futureagi base requirements.

Guard against rouge-score re-entering installed base requirements, pyproject.toml,
or shipped Python source files.
"""

from __future__ import annotations

import ast
import os
import re
import tokenize
from importlib import metadata
from pathlib import Path


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def test_pyproject_base_dependencies_exclude_rouge_score():
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    content = pyproject.read_text(encoding="utf-8")
    in_deps = False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_deps = stripped == "[tool.poetry.dependencies]"
            continue
        if not in_deps or not stripped or stripped.startswith("#"):
            continue
        key = stripped.split("=", 1)[0].strip().strip("\x27\"")
        assert _normalize_name(key) != "rouge-score", (
            "rouge-score must not be declared in [tool.poetry.dependencies]"
        )


def test_installed_base_requirements_exclude_rouge_score():
    try:
        requirements = metadata.requires("futureagi")
    except metadata.PackageNotFoundError as exc:
        raise AssertionError(
            "futureagi must be installed to check its base dependencies; "
            "run python -m pip install -e ./python before running this test."
        ) from exc
    assert requirements, "Installed futureagi metadata lists no requirements"

    rouge_requirements = []
    base_checked = 0
    for requirement in requirements:
        name_and_specifier, _, marker = requirement.partition(";")
        if re.search(r"\bextra\b", marker, flags=re.IGNORECASE):
            continue
        base_checked += 1
        match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", name_and_specifier)
        assert match is not None, f"Cannot read requirement name: {requirement!r}"
        if _normalize_name(match.group(1)) == "rouge-score":
            rouge_requirements.append(requirement)

    assert base_checked, "Installed futureagi metadata lists no base requirements"
    assert not rouge_requirements, (
        f"rouge-score must not be a base dependency of futureagi: {rouge_requirements}. "
        "Reinstall futureagi if the installed metadata is stale."
    )


def _is_rouge_module(name: str) -> bool:
    return name == "rouge_score" or name.startswith("rouge_score.")


def _rouge_import_lines(tree: ast.AST) -> list[int]:
    importlib_names = {"importlib"}
    import_module_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib":
                    importlib_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        import_module_names.add(alias.asname or alias.name)

    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(_is_rouge_module(alias.name) for alias in node.names):
                lines.add(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and _is_rouge_module(node.module or ""):
                lines.add(node.lineno)
        elif isinstance(node, ast.Call):
            function = node.func
            qualified = (
                isinstance(function, ast.Attribute)
                and function.attr == "import_module"
                and isinstance(function.value, ast.Name)
                and function.value.id in importlib_names
            )
            unqualified = (
                isinstance(function, ast.Name)
                and function.id in import_module_names
            )
            if not (qualified or unqualified):
                continue
            module_name = node.args[0] if node.args else next(
                (keyword.value for keyword in node.keywords if keyword.arg == "name"),
                None,
            )
            if (
                isinstance(module_name, ast.Constant)
                and isinstance(module_name.value, str)
                and _is_rouge_module(module_name.value)
            ):
                lines.add(node.lineno)
    return sorted(lines)


def _raise_walk_error(error: OSError) -> None:
    raise error


def test_shipped_source_does_not_import_rouge_score():
    package_root = Path(__file__).resolve().parents[1] / "fi"
    assert package_root.is_dir(), "Expected the repository python/fi source directory"
    excluded = {("evals",), ("integrations", "otel")}
    violations = []
    scanned = 0
    for directory, subdirectories, filenames in os.walk(
        package_root, onerror=_raise_walk_error
    ):
        directory_path = Path(directory)
        subdirectories[:] = sorted(
            name for name in subdirectories
            if (directory_path / name).relative_to(package_root).parts not in excluded
        )
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            source_path = directory_path / filename
            relative_path = source_path.relative_to(package_root)
            with tokenize.open(source_path) as source:
                tree = ast.parse(source.read(), filename=str(relative_path))
            scanned += 1
            violations.extend(
                f"fi/{relative_path.as_posix()}:{line}"
                for line in _rouge_import_lines(tree)
            )

    assert scanned, "No shipped Python source files were checked"
    assert not violations, "Shipped source imports rouge_score:\n" + "\n".join(violations)
