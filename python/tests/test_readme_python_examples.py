"""The PyPI long description (python/README.md) must hold runnable Python.

Every ```python fence must parse as Python, and the Prompt Workbench and Knowledge Base examples must call methods
that exist with the arguments the published signatures accept. The README is the package's PyPI page
(pyproject.toml `readme`), so an example that only works in another language or against an older signature ships
broken to every user who copies it.
"""

import ast
import inspect
import re
from pathlib import Path

import pytest

from fi.kb.client import KnowledgeBase
from fi.kb.types import KnowledgeBaseConfig
from fi.prompt import Prompt

README = Path(__file__).resolve().parents[1] / "README.md"
FENCE = re.compile(r"^```python\n(.*?)^```", re.S | re.M)


def _python_fences():
    return FENCE.findall(README.read_text(encoding="utf-8"))


def test_readme_has_python_fences():
    assert len(_python_fences()) >= 3


@pytest.mark.parametrize("index", range(len(FENCE.findall(README.read_text(encoding="utf-8")))))
def test_every_python_fence_parses(index):
    src = _python_fences()[index]
    # Top-level await is allowed (notebook style); JavaScript syntax such as `import X from "y"` is not.
    compile(src, f"README.md python fence {index}", "exec", flags=ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)


def _calls(attr, receivers=None):
    """Call nodes in the README fences of the form `<receiver>.<attr>(...)`; `receivers` limits the receiver
    variable names (the README's Prompt/KB objects are `client`, `selected`, `kb_client` and the class `Prompt`;
    `dataset.create()` and `openai.chat.completions.create()` are other APIs)."""
    out = []
    for src in _python_fences():
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == attr):
                continue
            recv = node.func.value
            if receivers is None or (isinstance(recv, ast.Name) and recv.id in receivers):
                out.append(node)
    return out


def _bind(func, call, skip_self=True):
    """Bind the README call's argument SHAPE (positional count + keyword names) to the real signature."""
    sig = inspect.signature(func)
    params = list(sig.parameters.values())
    if skip_self and params and params[0].name in ("self", "cls"):
        sig = sig.replace(parameters=params[1:])
    args = [object()] * len(call.args)
    kwargs = {kw.arg: object() for kw in call.keywords if kw.arg is not None}
    sig.bind(*args, **kwargs)


@pytest.mark.parametrize(
    "owner, attr, receivers",
    [
        (Prompt, "create", {"client"}),
        (Prompt, "commit_current_version", {"client"}),
        (Prompt, "assign_label", {"client"}),
        (Prompt, "compile", {"client", "selected"}),
        (KnowledgeBase, "create_kb", {"kb_client"}),
        (KnowledgeBase, "update_kb", {"kb_client"}),
        (KnowledgeBase, "delete_files_from_kb", {"kb_client"}),
        (KnowledgeBase, "delete_kb", {"kb_client"}),
    ],
)
def test_readme_calls_match_published_signatures(owner, attr, receivers):
    calls = _calls(attr, receivers)
    assert calls, f"README no longer shows {owner.__name__}.{attr}; update this test"
    for call in calls:
        _bind(getattr(owner, attr), call)


def test_get_template_by_name_is_called_with_its_python_name():
    calls = _calls("get_template_by_name", {"Prompt"})
    assert calls
    for call in calls:
        _bind(Prompt.get_template_by_name.__func__, call)


# KnowledgeBase uploads accept these extensions only (fi/kb/client.py raises UnsupportedFileType otherwise).
KB_FILE_TYPES = {"pdf", "docx", "txt", "rtf"}


@pytest.mark.parametrize("attr", ["create_kb", "update_kb"])
def test_readme_kb_example_files_are_supported_types(attr):
    calls = _calls(attr, {"kb_client"})
    assert calls
    for call in calls:
        for kw in call.keywords:
            if kw.arg == "file_paths" and isinstance(kw.value, ast.List):
                for elt in kw.value.elts:
                    assert isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    assert elt.value.rsplit(".", 1)[-1].lower() in KB_FILE_TYPES, elt.value


@pytest.mark.parametrize("js_name", ["open", "commitCurrentVersion", "getTemplateByName", "labels"])
def test_no_javascript_style_prompt_methods(js_name):
    assert not _calls(js_name, {"client", "selected", "Prompt"}), f"README calls JavaScript-style `.{js_name}(...)`, which the Python SDK does not have"


def test_readme_kb_config_attributes_exist():
    valid_fields = set(KnowledgeBaseConfig.model_fields)
    attrs = []
    for src in _python_fences():
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "kb"
                and isinstance(node.value.value, ast.Name)
                and node.value.value.id == "kb"
            ):
                attrs.append(node.attr)
    assert attrs, "README no longer accesses kb.kb.<attr>; update this test"
    for attr in attrs:
        assert attr in valid_fields, f"README reads kb.kb.{attr}, not in {sorted(valid_fields)}"
