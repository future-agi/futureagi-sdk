"""The inputs an eval template takes.

A template lists its inputs as required keys, except a code evaluator: its inputs are the
parameters of its ``evaluate`` (or ``main``) function. The runner fills a parameter that has
no value with ``None``, so a missing input gives a score and not an error.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field, replace
from typing import Any, FrozenSet, Iterable, List, Mapping, Optional, Tuple, Union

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
_JS_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
_JS_STRING = re.compile(r""""(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""", re.DOTALL)
_JS_TEMPLATE = re.compile(r"(?:\\.|\$(?!\{)|[^`\\$])*(?:`|\$\{)", re.DOTALL)  # up to its end or to the next expression
_JS_REGEX = re.compile(r"/(?![*/])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/")
_JS_WORD = re.compile(r"[\w$]+")
# A "/" after one of these, or at the start, begins a regular expression. After anything else it divides.
_JS_BEFORE_REGEX = frozenset([*"([{,;=:?!&|+-*%<>~^", "", "return", "typeof", "case", "in", "of", "delete", "void", "throw", "else", "do"])
_JS_PARAMETER =re.compile(r"([A-Za-z_$][\w$]*)\s*(?:=\s*(\S.*))?", re.DOTALL)


@dataclass(frozen=True)
class EvalInputs:
    """What is known about the inputs of an evaluator. ``names`` has all of them, in order."""

    names: Tuple[str, ...] = ()
    # Without a value for one of these the score is certainly wrong.
    required: FrozenSet[str] = frozenset()
    # The evaluator may or may not work without these.
    unsure: FrozenSet[str] = frozenset()
    # The template itself lists these as optional, or the code does not use them.
    optional: FrozenSet[str] = frozenset()
    # The code may read inputs under names that are not listed here.
    any_name: bool = False
    # Parameters with a text, number or boolean as default. They are not in ``names``.
    settings: Mapping[str, Any] = field(default_factory=dict)
    # The code uses ``row_context``, which it gets only with ``data_injection``.
    reads_row: bool = False
    # The only names the function can be called with; the runner fails on any other. None: every name, or not known.
    accepted: Optional[FrozenSet[str]] = None
    # The code compares these with None, so it expects that they can be missing. They are in ``unsure`` too.
    may_be_none: FrozenSet[str] = frozenset()
    readable: bool = True
    # A JavaScript function takes its own default for a setting without a value. The runner gives Python code None.
    own_defaults: bool = False

    def settings_without(self, *given: Iterable[str]) -> Mapping[str, Any]:
        """The settings that would run with ``None``, and their defaults, when only ``given`` have a value."""
        return {} if self.own_defaults else {key: value for key, value in self.settings.items() if not any(key in names for names in given)}

    def takes(self, key: str, whole_row: bool = False) -> bool:
        """Whether a value for ``key`` can be sent. With ``whole_row`` the runner fills the context by itself."""
        if whole_row and (key in _NOT_INPUTS or not self.readable):
            return False
        return self.accepted is None or key in self.accepted

    def not_listed(self, mapping: Mapping[str, Any]) -> List[str]:
        """The keys of ``mapping`` that the code gets, but does not list. They may be misspelt."""
        if not self.names and not self.settings:
            return []
        others = [key for key in mapping if key not in {*self.names, *self.settings, *_NOT_INPUTS}]
        # Code that uses ``**kwargs`` may read another name, so that is only doubtful while an input is left out.
        left_out = any(key not in mapping and key not in self.optional for key in self.names)
        return others if left_out or not self.any_name else []


_UNREADABLE = EvalInputs(any_name=True, readable=False)
# The ``eval_type_id`` of evaluators with a prompt. They read its variables, which they declare as required keys.
PROMPT_EVALUATORS = ("CustomPromptEvaluator", "AgentEvaluator", "DeterministicEvaluator")
NO_INPUTS = EvalInputs(accepted=frozenset())


def _is_setting(name: str, default: Any) -> bool:
    """A parameter such as ``max_words=100`` is a setting of the evaluator, not a value of the row."""
    return name not in _STANDARD_INPUTS and isinstance(default, (bool, int, float, str))


def _literal(node: Union[ast.expr, str]) -> Any:
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None


def _uses(tree: ast.AST, name: str, context: type) -> bool:
    return any(isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, context) for node in ast.walk(tree))


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _bound_otherwise(tree: ast.Module, name: str) -> bool:
    """Whether the module binds ``name`` other than by a function at its top level."""
    if _uses(tree, name, ast.Store):
        return True
    nodes: List[ast.AST] = [node for node in tree.body if not isinstance(node, _FUNCTIONS)]
    while nodes:
        node = nodes.pop()
        bound = (node.asname or node.name) if isinstance(node, ast.alias) else getattr(node, "name", None)
        if bound == name:
            return True
        if not isinstance(node, (*_FUNCTIONS, ast.ClassDef, ast.Lambda)):  # these have names of their own
            nodes.extend(ast.iter_child_nodes(node))
    return False


def _compares_with_none(function: ast.AST, name: str) -> bool:
    """Whether ``function`` has ``name is None``, ``name == None`` or one of their opposites."""
    for node in ast.walk(function):
        if isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.Is, ast.IsNot, ast.Eq, ast.NotEq)):
            sides = [node.left, node.comparators[0]]
            if (any(isinstance(side, ast.Name) and side.id == name for side in sides)
                    and any(isinstance(side, ast.Constant) and side.value is None for side in sides)):
                return True
    return False


def _python_inputs(code: str) -> EvalInputs:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return _UNREADABLE
    functions = {node.name: node for node in tree.body if isinstance(node, _FUNCTIONS)}
    # The runner calls evaluate, and main only when nothing is bound to that name.
    called = next((name for name in _ENTRY_FUNCTIONS if name in functions or _bound_otherwise(tree, name)), None)
    entry = functions.get(called)
    # A decorator or another binding of the name may change what is called.
    if entry is None or entry.decorator_list or _bound_otherwise(tree, called):
        return _UNREADABLE
    args = entry.args
    positional = [*args.posonlyargs, *args.args]
    defaults: List[Optional[ast.expr]] = [None] * (len(positional) - len(args.defaults))
    parameters = [*zip(positional, [*defaults, *args.defaults]), *zip(args.kwonlyargs, args.kw_defaults)]
    names, required, settings, unused, may_be_none = [], set(), {}, set(), set()
    for arg, default in parameters:
        if arg.arg in _NOT_INPUTS:
            continue
        if default is not None and _is_setting(arg.arg, _literal(default)):
            settings[arg.arg] = _literal(default)
            continue
        names.append(arg.arg)
        # The runner passes None for a missing standard input, and an error for any other one.
        if arg.arg in _STANDARD_INPUTS and not _uses(entry, arg.arg, ast.Load):
            unused.add(arg.arg)
        elif arg.arg in _STANDARD_INPUTS and _compares_with_none(entry, arg.arg):
            may_be_none.add(arg.arg)
        elif default is None:
            required.add(arg.arg)
    any_name = args.kwarg is not None and _uses(entry, args.kwarg.arg, ast.Load)
    accepted = None if args.kwarg else frozenset(arg.arg for arg, _ in parameters)
    return EvalInputs(
        tuple(names), frozenset(required), frozenset(may_be_none), frozenset(unused), any_name, settings,
        accepted=accepted, may_be_none=frozenset(may_be_none),
    )


def _without_javascript_comments(code: str) -> str:
    """``code`` without comments. ``//`` in a string, a template or a regular expression is none, as in "https://..."."""
    kept: List[str] = []
    before = ""  # the last word or sign
    open_braces: List[int] = []  # in each template expression that is not closed yet
    at = 0
    while at < len(code):
        char = code[at]
        comment = _JS_COMMENT.match(code, at)
        if comment:
            kept.append(" ")
            at = comment.end()
            continue
        in_template = char == "`" or (char == "}" and open_braces and not open_braces[-1])
        if in_template:
            if char == "}":
                open_braces.pop()
            found = _JS_TEMPLATE.match(code, at + 1)
            if found and found[0].endswith("${"):
                open_braces.append(0)
        elif char in "\"'":
            found = _JS_STRING.match(code, at)
        elif char == "/" and before in _JS_BEFORE_REGEX:
            found = _JS_REGEX.match(code, at) or re.compile("/").match(code, at)
        else:
            found = _JS_WORD.match(code, at) or re.compile(".", re.DOTALL).match(code, at)
            if open_braces and char in "{}":
                open_braces[-1] += 1 if char == "{" else -1
        if not found:
            return code  # not closed: every name counts as used
        kept.append(code[at:found.end()])
        if not char.isspace():
            before = "{" if in_template and found[0].endswith("${") else found[0]
        at = found.end()
    return "".join(kept)


def _javascript_inputs(code: str) -> EvalInputs:
    """Read ``function evaluate({ output, expected, ...rest })``. Nothing there marks an input as required."""
    entry = _JS_ENTRY.search(code)
    if entry is None:
        return _UNREADABLE
    names: List[str] = []
    unsure = set()
    unused = set()
    may_be_none = set()
    settings = {}
    any_name = False
    body = _without_javascript_comments(code)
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
            if name in _NOT_INPUTS:
                continue
            if is_setting:
                # A number or a quoted text is written the same way in Python.
                value = default == "true" if default in ("true", "false") else _literal(default)
                if _is_setting(name, value):
                    settings[name] = value
                continue
            names.append(name)
            if name in _STANDARD_INPUTS and len(re.findall(rf"\b{name}\b", body)) == 1:
                unused.add(name)
            else:
                # The runner leaves a missing input undefined, which is not === null.
                if name in _STANDARD_INPUTS and re.search(rf"(?<![.\w$]){name}\s*(?:[!=]=\s*null|[!=]==?\s*undefined)\b", body):
                    may_be_none.add(name)
                if default is None or name in may_be_none:
                    unsure.add(name)
    return EvalInputs(
        tuple(names), unsure=frozenset(unsure), optional=frozenset(unused), any_name=any_name, settings=settings,
        may_be_none=frozenset(may_be_none), own_defaults=True,
    )


def code_inputs(code: str, language: Optional[str]) -> EvalInputs:
    """Read the inputs of a code evaluator from its code."""
    read = _javascript_inputs if str(language or "python").lower() == "javascript" else _python_inputs
    return replace(read(code), reads_row="row_context" in code)


def declared_inputs(template: Any) -> Optional[EvalInputs]:
    """The inputs a template lists itself, or None when it lists none."""
    config = template.config or {}
    keys = template.required_keys or config.get("required_keys") or config.get("requiredKeys") or []
    if not keys:
        return None
    optional = frozenset(config.get("optional_keys") or config.get("optionalKeys") or [])
    needed = frozenset(keys) - optional
    # The variables in the prompt of a user's own evaluator count as required keys, but the prompt
    # may handle a missing one ("{% if context %}"), and the server runs it without them.
    if template.owner == "system":
        return EvalInputs(tuple(keys), required=needed, optional=optional)
    return EvalInputs(tuple(keys), unsure=needed, optional=optional)


def running_version(versions: Iterable[Any], pin: Any = None) -> Optional[Mapping[str, Any]]:
    """The version the runner uses: the pinned one, else the default, else the newest."""
    kept = [v for v in versions if isinstance(v, Mapping) and not v.get("deleted", False)]
    return (
        next((v for v in kept if pin and str(v.get("id")) == str(pin)), None)
        or next((v for v in kept if v.get("is_default")), None)
        or max(kept, key=lambda v: int(v.get("version_number") or 0), default=None)
    )


def version_inputs(version: Optional[Mapping[str, Any]], code: str, language: Optional[str]) -> EvalInputs:
    """The inputs of the code of ``version``, or of ``code`` when the version does not carry its own."""
    saved = _mapping(_mapping(version).get("config_snapshot"))
    return code_inputs(saved["code"], saved.get("language")) if saved.get("code") else code_inputs(code, language)


def gets_whole_row(template_config: Any, binding_config: Any) -> bool:
    """Whether the run hands the evaluator the row itself (``data_injection``), so it needs no mapping."""
    for config in (_mapping(_mapping(binding_config).get("run_config")), _mapping(binding_config), _mapping(template_config)):
        chosen = config.get("data_injection")
        if chosen is not None:
            return any(_mapping(chosen).get(flag) for flag in _ROW_FLAGS)
    return False


def given_params(config: Any) -> FrozenSet[str]:
    """The inputs that have one value for all rows: ``config={"params": {...}}``."""
    return frozenset(key for key, value in _mapping(_mapping(config).get("params")).items() if value is not None)


def quoted(names: Iterable[str]) -> str:
    return ", ".join(map(repr, names))


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}
