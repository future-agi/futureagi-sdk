"""The inputs an eval template takes.

A template lists its inputs as required keys, except a code evaluator: its inputs are the
parameters of its ``evaluate`` (or ``main``) function. The runner fills a parameter that has
no value with ``None``, so a missing input gives a score and not an error.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import Any, FrozenSet, List, Mapping, Optional, Tuple

_ENTRY_FUNCTIONS = ("evaluate", "main")
_STANDARD_INPUTS = frozenset({"input", "output", "expected"})
# Parameters that the runner fills by itself.
_NOT_INPUTS = frozenset({
    "self", "cls", "context", "row_context", "span_context", "trace_context", "session_context", "call_context",
})
_ROW_FLAGS = (
    "full_row", "fullRow", "dataset_row", "datasetRow", "span_context", "spanContext", "trace_context", "traceContext",
    "session_context", "sessionContext", "call_context", "callContext",
)
_JS_ENTRY = re.compile(r"\bfunction\s+(?:evaluate|main)\s*\(\s*(?:\{([^{}]*)\}\s*)?\)")
_JS_PARAMETER = re.compile(r"([A-Za-z_$][\w$]*)\s*(?:=\s*(\S.*))?", re.DOTALL)


@dataclass(frozen=True)
class EvalInputs:
    """``names`` in order, those a mapping may not leave out, and those that need no column at all."""

    names: Tuple[str, ...] = ()
    required: FrozenSet[str] = frozenset()
    optional: FrozenSet[str] = frozenset()
    # The code takes inputs by any name (``**kwargs``), or its signature cannot be read here.
    any_name: bool = False


_UNREADABLE = EvalInputs(any_name=True)


def _is_setting(name: str, default: Any) -> bool:
    """A parameter such as ``max_words=100`` is a setting of the evaluator, not a value of the row."""
    return name not in _STANDARD_INPUTS and isinstance(default, (bool, int, float, str))


def _literal(node: ast.expr) -> Any:
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None


def _python_inputs(code: str) -> EvalInputs:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return _UNREADABLE
    functions = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    entry = next((functions[name] for name in _ENTRY_FUNCTIONS if name in functions), None)
    if entry is None:
        return _UNREADABLE
    args = entry.args
    positional = [*args.posonlyargs, *args.args]
    defaults: List[Optional[ast.expr]] = [None] * (len(positional) - len(args.defaults))
    parameters = [*zip(positional, [*defaults, *args.defaults]), *zip(args.kwonlyargs, args.kw_defaults)]
    names, required = [], set()
    for arg, default in parameters:
        if arg.arg in _NOT_INPUTS or (default is not None and _is_setting(arg.arg, _literal(default))):
            continue
        names.append(arg.arg)
        if default is None:
            required.add(arg.arg)
    return EvalInputs(tuple(names), frozenset(required), any_name=args.kwarg is not None)


def _javascript_inputs(code: str) -> EvalInputs:
    """Read ``function evaluate({ output, expected, ...rest })``; no input there can be marked as required."""
    entry = _JS_ENTRY.search(code)
    if entry is None:
        return _UNREADABLE
    names: List[str] = []
    any_name = False
    for part in (entry[1] or "").split(","):
        part = part.strip()
        if part.startswith("..."):
            any_name = True
        elif part:
            parameter = _JS_PARAMETER.fullmatch(part)
            if parameter is None:
                return _UNREADABLE
            name, default = parameter.groups()
            is_setting = default not in (None, "null", "undefined") and name not in _STANDARD_INPUTS
            if name not in _NOT_INPUTS and not is_setting:
                names.append(name)
    return EvalInputs(tuple(names), any_name=any_name)


def code_inputs(code: str, language: Optional[str]) -> EvalInputs:
    """Read the inputs of a code evaluator from its code."""
    return _javascript_inputs(code) if str(language or "python").lower() == "javascript" else _python_inputs(code)


def declared_inputs(template: Any) -> Optional[EvalInputs]:
    """The inputs a template lists itself, or None when it lists none."""
    config = template.config or {}
    keys = template.required_keys or config.get("required_keys") or config.get("requiredKeys") or []
    if not keys:
        return None
    optional = frozenset(config.get("optional_keys") or config.get("optionalKeys") or [])
    return EvalInputs(tuple(keys), frozenset(keys) - optional, optional)


def gets_whole_row(template_config: Any, binding_config: Any) -> bool:
    """Whether the run hands the evaluator the row itself (``data_injection``), so it needs no mapping."""
    for config in (_mapping(_mapping(binding_config).get("run_config")), _mapping(binding_config), _mapping(template_config)):
        chosen = config.get("data_injection")
        if chosen is not None:
            return any(_mapping(chosen).get(flag) for flag in _ROW_FLAGS)
    return False


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}
