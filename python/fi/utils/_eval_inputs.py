"""The inputs an eval template takes.

A template lists its inputs as required keys, except a code evaluator: its inputs are the
parameters of its ``evaluate`` (or ``main``) function. The runner fills a parameter that has
no value with ``None``, so a missing input gives a score and not an error.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field, replace
from typing import Any, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

_ENTRY_FUNCTIONS = ("evaluate", "main")
_STANDARD_INPUTS = frozenset({"input", "output", "expected"})
# Parameters for what is around the inputs. The runner fills ``context`` by itself, and only with the inputs. It gives
# the others only to an evaluator that asks for them with ``data_injection``.
_CONTEXTS = frozenset({"context", "row_context", "span_context", "trace_context", "session_context", "call_context"})
_NOT_INPUTS = _CONTEXTS | {"self", "cls"}
_ROW_FLAGS = (
    "full_row", "fullRow", "dataset_row", "datasetRow", "span_context", "spanContext", "trace_context", "traceContext",
    "session_context", "sessionContext", "call_context", "callContext",
)
_JS_ENTRY = re.compile(r"function\s+(?:evaluate|main)\s*\(\s*(?:\{([^{}]*)\}\s*)?\)")
_JS_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
_JS_STRING = re.compile(r""""(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""", re.DOTALL)
_JS_TEMPLATE = re.compile(r"(?:\\.|\$(?!\{)|[^`\\$])*(?:`|\$\{)", re.DOTALL)  # up to its end or to the next expression
_JS_REGEX = re.compile(r"/(?![*/])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/")
_JS_WORD = re.compile(r"[\w$]+")
# A "/" after one of these, or at the start, begins a regular expression. After anything else it divides.
_JS_BEFORE_REGEX = frozenset([*"([{,;=:?!&|+-*%<>~^", "", "return", "typeof", "case", "in", "of", "delete", "void", "throw", "else", "do"])
_JS_PARAMETER = re.compile(r"([A-Za-z_$][\w$]*)\s*(?:=\s*(\S.*))?", re.DOTALL)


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
    # The names that it reads there, and whether it has a default for each: ``kwargs.get("limit", 5)``. None: not known.
    others: Optional[Mapping[str, bool]] = field(default_factory=dict)
    # Parameters with a text, number or boolean as default. They are not in ``names``.
    settings: Mapping[str, Any] = field(default_factory=dict)
    # The names of ``_CONTEXTS`` that the code uses.
    contexts: FrozenSet[str] = frozenset()
    # Those of ``names`` that have a default other than None, such as ``labels=["a"]``. None there: it cannot be read.
    with_default: Mapping[str, Any] = field(default_factory=dict)
    # The defaults that a name has in any version of the evaluator, also a name that is an input in this one.
    other_defaults: Mapping[str, Tuple[Any, ...]] = field(default_factory=dict)
    # The only names the function can be called with; the runner fails on any other. None: every name, or not known.
    accepted: Optional[FrozenSet[str]] = None
    # The code compares these with None, so it expects that they can be missing. They are in ``unsure`` too.
    may_be_none: FrozenSet[str] = frozenset()
    readable: bool = True
    # The platform does not wait for an ``async def``. It scores the coroutine, which counts as true.
    is_async: bool = False
    # A JavaScript function takes its own default for a setting without a value. The runner gives Python code None.
    own_defaults: bool = False

    @property
    def reads_row(self) -> bool:
        return not self.contexts.isdisjoint(("context", "row_context"))

    @property
    def lost_defaults(self) -> FrozenSet[str]:
        """Python code gets None for these when they have no value, and not its default."""
        return frozenset() if self.own_defaults else frozenset(self.with_default)

    def without_value(self, *given: Iterable[str]) -> List[str]:
        """The inputs that have no value when only ``given`` have one, except those the code can do without."""
        return [key for key in self.names if key not in self.optional and not any(key in names for names in given)]

    def settings_without(self, *given: Iterable[str]) -> Mapping[str, Any]:
        """The settings that would run with ``None``, and their defaults, when only ``given`` have a value."""
        return {} if self.own_defaults else {key: value for key, value in self.settings.items() if not any(key in names for names in given)}

    def kept_settings(self, params: Mapping[str, Any], *chosen: Iterable[str], every_value: bool = False) -> Mapping[str, Any]:
        """The values in ``params`` that nobody can have meant for this code: not in ``chosen``, and the default of
        another version of the evaluator, or None where Python code has a default. ``every_value`` counts any other one."""
        kept = {}
        for key, default in self.settings.items():
            if key not in params or any(key in names for names in chosen) or same_value(params[key], default):
                continue
            is_old_default = any(same_value(params[key], old) for old in self.other_defaults.get(key, ()))
            if not self.own_defaults if params[key] is None else (every_value and default is not None) or is_old_default:
                kept[key] = params[key]
        return kept

    def takes(self, key: str, whole_row: bool = False) -> bool:
        """Whether a value for ``key`` can be sent. With ``whole_row`` the runner fills the context by itself."""
        if whole_row and (key in _NOT_INPUTS or not self.readable):
            return False
        return self.accepted is None or key in self.accepted

    def former_settings(self, params: Mapping[str, Any], evaluator_settings: Mapping[str, Any], *chosen: Iterable[str]) -> List[str]:
        """The inputs that were settings in another version, and that the platform would still give the default of that
        time: from ``params``, or because it still lists them in ``evaluator_settings``."""
        read = [key for key, has_default in (self.others or {}).items() if not has_default]
        return [
            key for key in (*self.names, *read)
            if (key in params or key in evaluator_settings) and not any(key in names for names in chosen)
            and (params.get(key) is None or any(same_value(params[key], old) for old in self.other_defaults.get(key, ())))
        ]

    def former_defaults(self, params: Mapping[str, Any], *chosen: Iterable[str]) -> Mapping[str, Any]:
        """The defaults of another version in ``params`` that the code may read from ``**kwargs``, where it has a default of
        its own, or where nothing tells which names it reads."""
        may_read = self.other_defaults.keys() - {*self.names, *self.settings} if self.others is None else [
            key for key, has_default in self.others.items() if has_default]
        return {
            key: params[key] for key in sorted(may_read)
            if params.get(key) is not None and not any(key in names for names in chosen)
            and any(same_value(params[key], old) for old in self.other_defaults.get(key, ()))
        }

    def as_text_note(self, name: str, mapping: Mapping[str, Any]) -> Optional[str]:
        """The parameters that expect no text and get a cell of a column, which is one."""
        keys = [key for key, default in {**self.settings, **self.with_default}.items()
                if key in mapping and default is not None and not isinstance(default, str)]
        return (f'Eval template {name!r} gets the mapped value of {quoted(keys)} as text: "false" counts as true, "5" is no number '
                'and "[1]" no list.') if keys else None

    def unlisted(self, keys: Iterable[str]) -> List[str]:
        return [key for key in keys if key not in {*self.names, *self.settings, *_NOT_INPUTS, *(self.others or ())}]

    def not_listed(self, keys: Iterable[str], given: Iterable[str]) -> List[str]:
        """Those of ``keys`` that the code gets, but does not list. They may be misspelt. ``given`` has all with a value."""
        # Code that uses ``context`` finds all of the mapping there.
        if "context" in self.contexts or not self.names and not self.settings:
            return []
        # Code that uses all of its ``**kwargs`` may read another name, so that is only doubtful while an input is left out.
        return self.unlisted(keys) if self.without_value(given) or self.others is not None else []


_UNREADABLE = EvalInputs(any_name=True, others=None, readable=False)
# The ``eval_type_id`` of evaluators with a prompt. They read its variables, which they declare as required keys.
PROMPT_EVALUATORS = ("CustomPromptEvaluator", "AgentEvaluator", "DeterministicEvaluator")
NO_INPUTS = EvalInputs(accepted=frozenset())


def _is_setting(name: str, default: Any) -> bool:
    """A parameter such as ``max_words=100`` is a setting of the evaluator, not a value of the row."""
    return name not in _STANDARD_INPUTS and isinstance(default, (bool, int, float, str))


def same_value(a: Any, b: Any) -> bool:
    return a == b and isinstance(a, bool) == isinstance(b, bool)  # True == 1 in Python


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


def _text_of(node: Any) -> Optional[str]:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _read_from(function: ast.AST, kwargs: str) -> Optional[Mapping[str, bool]]:
    """The names that ``function`` reads from its ``**kwargs``, each with whether it has a default there, as in
    ``kwargs.get("limit", 5)``. None when it uses them in another way, so that it may read any name."""
    names: dict = {}
    known = 0
    for node in ast.walk(function):
        holder, key, has_default = None, None, False
        if isinstance(node, ast.Subscript):
            holder, key = node.value, node.slice
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "pop") and node.args:
            holder, key = node.func.value, node.args[0]
            has_default = len(node.args) > 1 and not (isinstance(node.args[1], ast.Constant) and node.args[1].value is None)
        elif isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            holder, key = node.comparators[0], node.left
        name = _text_of(key)
        if name is not None and isinstance(holder, ast.Name) and holder.id == kwargs:
            known += 1
            names[name] = names.get(name, True) and has_default
    uses = sum(isinstance(node, ast.Name) and node.id == kwargs for node in ast.walk(function))
    return names if known == uses else None


def _read_from_rest(code: str, rest: str) -> Optional[Mapping[str, bool]]:
    """The same for ``...rest`` in JavaScript: ``rest.limit ?? 5``."""
    names: dict = {}
    known = 0
    word = rf"(?<![\w$.]){re.escape(rest)}(?![\w$])"
    for match in re.finditer(rf"""{word}(?:\??\.([A-Za-z_$][\w$]*)|\[\s*["']([^"'\\]*)["']\s*\])(?!\s*\()(?:\s*(\?\?|\|\|))?""", code):
        known += 1
        name = match[1] or match[2]
        names[name] = names.get(name, True) and match[3] is not None
    return names if known == len(re.findall(word, code)) else None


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
    names, required, settings, unused, may_be_none, with_default = [], set(), {}, set(), set(), {}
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
        elif not (isinstance(default, ast.Constant) and default.value is None):
            with_default[arg.arg] = _literal(default)
    others = _read_from(entry, args.kwarg.arg) if args.kwarg else {}
    taken = frozenset(arg.arg for arg, _ in parameters)
    contexts = {name for name in _CONTEXTS & taken if _uses(entry, name, ast.Load)}
    # As in context["row"]["row_context"], or in a helper that gets all of **kwargs.
    contexts.update(name for name in map(_text_of, ast.walk(tree)) if name in _CONTEXTS and name != "context")
    return EvalInputs(
        tuple(names), frozenset(required), frozenset(may_be_none), frozenset(unused), settings=settings,
        is_async=isinstance(entry, ast.AsyncFunctionDef), with_default=with_default, accepted=None if args.kwarg else taken, may_be_none=frozenset(may_be_none),
        **_beyond(others, contexts),
    )


def _beyond(others: Optional[Mapping[str, bool]], contexts: Iterable[str]) -> Mapping[str, Any]:
    """The fields for the names in ``others`` that are inputs, and for those that are contexts."""
    more = None if others is None else {name: has_default for name, has_default in others.items() if name not in _CONTEXTS - {"context"}}
    return {
        "others": more, "any_name": more is None or bool(more),
        "contexts": frozenset(contexts) | {name for name in others or () if name in _CONTEXTS - {"context"}},
    }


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
    body = _without_javascript_comments(code)
    entry = None
    for called in _ENTRY_FUNCTIONS:  # main counts only when nothing is bound to evaluate
        if re.search(rf"(?<![\w$.]){called}\s*=(?!=)", body):
            return _UNREADABLE
        functions = [*re.finditer(rf"(?<![\w$.])function\s+{called}\b", body)]
        if functions:
            entry = _JS_ENTRY.match(body, functions[-1].start())  # of two, JavaScript takes the last one
            break
    if entry is None:
        return _UNREADABLE
    after = body[entry.end():]
    names: List[str] = []
    contexts = {name for name in _CONTEXTS - {"context"} if re.search(rf"\b{name}\b", after)}
    unsure = set()
    unused = set()
    may_be_none = set()
    with_default = {}
    settings = {}
    others: Optional[Mapping[str, bool]] = {}
    for part in (entry[1] or "").split(","):
        part = part.strip()
        if part.startswith("..."):
            others = _read_from_rest(after, part[3:].strip())
        elif part:
            parameter = _JS_PARAMETER.fullmatch(part)
            if parameter is None:
                return _UNREADABLE
            name, default = parameter.groups()
            is_setting = default not in (None, "null", "undefined") and name not in _STANDARD_INPUTS
            if name in _NOT_INPUTS:
                if name == "context" and re.search(r"(?<![\w$.])context(?![\w$])", after):
                    contexts.add(name)
                continue
            if is_setting:
                # A number or a quoted text is written the same way in Python. Any other default is only known to be there.
                settings[name] = default == "true" if default in ("true", "false") else _literal(default)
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
                elif default not in ("null", "undefined"):
                    with_default[name] = _literal(default)
    return EvalInputs(
        tuple(names), unsure=frozenset(unsure), optional=frozenset(unused), settings=settings,
        may_be_none=frozenset(may_be_none), with_default=with_default, own_defaults=True, **_beyond(others, contexts),
    )


def code_inputs(code: str, language: Optional[str]) -> EvalInputs:
    """Read the inputs of a code evaluator from its code."""
    read = _javascript_inputs if str(language or "python").lower() == "javascript" else _python_inputs
    inputs = read(code)
    return inputs if inputs.readable else replace(inputs, contexts=frozenset(name for name in _CONTEXTS - {"context"} if name in code))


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


def with_other_defaults(
    inputs: EvalInputs, versions: Sequence[Any], evaluator_settings: Mapping[str, Any], language: Optional[str], own_code: bool = False
) -> EvalInputs:
    """``inputs`` with the defaults that its settings have in ``versions``, and those that the server fills in.

    A version that the platform made from the code of a call has no schema of its settings. It is not one of the
    evaluator, so its defaults do not count. A function ``main`` never has a schema.
    """
    known = [evaluator_settings]
    for version in versions:
        saved = _mapping(_mapping(version).get("config_snapshot"))
        schema = _mapping(saved.get("function_params_schema"))
        known.append({key: _mapping(setting).get("default") for key, setting in schema.items()})
        if not schema and not re.search(r"\bevaluate\b", str(saved.get("code"))):
            known.append(version_inputs(version, "", language).settings)
    # Code that does not say which names it reads may read each of them. In the only version of an evaluator they are its own.
    may_read = {key for some in known for key in some} if versions or own_code else ()
    names = {*inputs.names, *inputs.settings, *(may_read if inputs.others is None else inputs.others)}
    return replace(inputs, other_defaults={key: tuple(some[key] for some in known if key in some) for key in names})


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
