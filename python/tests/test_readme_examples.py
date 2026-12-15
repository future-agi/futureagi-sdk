"""The dataset examples and the requirements line of the READMEs match the code they describe."""

import ast
import inspect
import json
import re
from pathlib import Path

import pytest
from fi.datasets.dataset import Dataset

REPO = Path(__file__).resolve().parents[2]
READMES = [REPO / "README.md", REPO / "python" / "README.md"]
EXAMPLES = REPO / "python" / "examples" / "datasets.py"
FENCE = re.compile(r"^```python[^\n]*\n(.*?)^```", re.DOTALL | re.MULTILINE)


def _add_evaluation_calls(tree):
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_evaluation"
    ]


def _bind(call):
    keywords = {kw.arg: None for kw in call.keywords}
    assert None not in keywords, "add_evaluation(**kwargs) cannot be checked"
    inspect.signature(Dataset.add_evaluation).bind(None, *[None] * len(call.args), **keywords)


@pytest.mark.parametrize("readme", READMES, ids=lambda path: str(path.relative_to(REPO)))
def test_the_readme_dataset_example_parses_and_calls_add_evaluation_as_the_method_takes_it(readme):
    fences = [code for code in FENCE.findall(readme.read_text(encoding="utf-8")) if "add_evaluation(" in code]
    assert len(fences) == 1
    tree = ast.parse(fences[0])  # an indentation error in the example fails here
    calls = _add_evaluation_calls(tree)
    assert len(calls) == 1
    _bind(calls[0])


def test_every_add_evaluation_call_in_the_dataset_examples_binds_to_the_method():
    calls = _add_evaluation_calls(ast.parse(EXAMPLES.read_text(encoding="utf-8")))
    assert len(calls) >= 2
    for call in calls:
        _bind(call)


def test_the_requirements_line_names_the_python_and_node_floors_the_package_declares():
    pyproject = (REPO / "python" / "pyproject.toml").read_text(encoding="utf-8")
    declared = re.search(r'^python = ">(\d+)\.(\d+)"', pyproject, re.MULTILINE)
    assert declared, "python/pyproject.toml no longer declares a strict '>' Python floor; update this test"
    first_allowed = f"{declared.group(1)}.{declared.group(2)}.1"
    engines = json.loads((REPO / "typescript" / "futureagi" / "package.json").read_text(encoding="utf-8"))["engines"]["node"]
    node_major = re.fullmatch(r">=(\d+)(?:\.\d+\.\d+)?", engines).group(1)

    for readme in READMES:
        lines = [line for line in readme.read_text(encoding="utf-8").splitlines() if line.startswith("**Requirements:**")]
        assert len(lines) == 1, readme
        assert (
            f"Python > {declared.group(1)}.{declared.group(2)}" in lines[0]
            or f"Python {first_allowed} or newer" in lines[0]
        ), readme
        assert f"Node.js >= {node_major}" in lines[0], readme
