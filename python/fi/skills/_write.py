"""Pure helpers for skill writes: local validation, raw response checks, results and errors.

Nothing here performs I/O. Responses are read as raw JSON (no model coercion), so a
string or a bool is never taken for a version number or a release revision.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Mapping, Optional, Sequence

from fi.platform import (
    APIError,
    FutureAGIError,
    RequestOptions,
    ResponseValidationError,
)
from fi.platform import _operations as operations

# Matches the server's default protected labels for a new skill (default_protected_labels); change both together.
DEFAULT_PROTECTED_ON_NEW_SKILL = frozenset({"production"})

MAX_NAME = 64
MAX_LABELS = 20
MAX_TAGS = 20
MAX_NOTE = 2000
MAX_LABEL_NOTE = 500
MAX_SAFE_INT = 2**53 - 1  # the largest integer both SDKs read exactly
MAX_FRONTMATTER_BYTES = 64 * 1024
LIST_PAGE_SIZE = 100

RELEASE_POINTER = (
    "Protected labels move through a release request: open Skills"
    " \N{SINGLE RIGHT-POINTING ANGLE QUOTATION MARK} Reviews in the app."
)

_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_TAG = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII
)

# Writes are never retried by the transport: a replayed PUT or POST would come back
# as a conflict (or a second write) instead of the original outcome. No call on the
# write path follows a redirect: a 3xx answer is an APIError, never a second request.
_WRITE_OPTIONS = RequestOptions(max_retries=0, follow_redirects=False)
_READ_OPTIONS = RequestOptions(follow_redirects=False)


def _raw(op: operations.Operation) -> operations.Operation:
    # The body comes back exactly as sent; `_unwrap` checks the envelope's status first.
    # NaN or Infinity in a body makes it a non-JSON response (an APIError), as in TypeScript.
    return replace(op, unwrap=None, auto_unwrap=False, strict_json=True)


OP_LIST = _raw(operations.OP_SKILLS_LIST)
OP_PUBLISH = _raw(operations.OP_SKILLS_PUBLISH)
OP_SET_LABEL = _raw(operations.OP_SKILLS_SET_LABEL)


# --- results -------------------------------------------------------------------------


@dataclass(frozen=True)
class SkillVersion:
    """A pushed skill version. `unchanged` is True when identical files were pushed again."""

    skill_id: str
    name: str
    number: int
    digest: str
    unchanged: bool
    release_revision: int


@dataclass(frozen=True)
class SkillLabels:
    """Labels pointed at `version`: `applied` were moved, `unchanged` already pointed there."""

    skill_id: str
    version: int
    applied: tuple[str, ...]
    unchanged: tuple[str, ...]
    release_revision: int


@dataclass(frozen=True)
class SkillPublication:
    version: SkillVersion
    labels: SkillLabels


# --- errors --------------------------------------------------------------------------


def _quoted(labels: Sequence[str]) -> str:
    return ", ".join(f"'{label}'" for label in labels) or "none"


class ProtectedLabelError(FutureAGIError):
    """A requested label is protected; no label was changed.

    Protected labels move only through a release request. `skill_id` and
    `release_revision` are None when the skill does not exist yet (the label is
    protected by default on a new skill, and nothing was written). `version` is set only
    when `publish` had already created that version, without labels, before the refusal.
    """

    def __init__(
        self,
        *,
        skill_id: Optional[str],
        labels: tuple[str, ...],
        release_revision: Optional[int],
        version: Optional[int] = None,
    ) -> None:
        message = (
            f"Label(s) {_quoted(labels)} are protected on this skill and can be moved only"
            " through a reviewed release request. No label was changed."
        )
        if version is not None:
            message += (
                f" Version {version} was created without labels; tags sent with the push"
                " were applied."
            )
        if skill_id is None:
            message += (
                " To start, push with create_version / createVersion (no labels), then"
                " request the release."
            )
        message += " " + RELEASE_POINTER
        super().__init__(message)
        self.skill_id = skill_id
        self.labels = labels
        self.release_revision = release_revision
        self.version = version


class StaleReleaseRevisionError(FutureAGIError):
    """The skill's release revision is not the one the caller expected; nothing was written."""

    def __init__(self, *, expected: int, current: int) -> None:
        super().__init__(
            f"The skill's release revision is {current}, not the expected {expected}."
            " Nothing was written."
        )
        self.expected = expected
        self.current = current


class SkillNotFoundError(FutureAGIError):
    """No single skill has exactly this name (`matches` is how many did); nothing was written."""

    def __init__(self, *, skill_name: str, matches: int) -> None:
        if matches == 0:
            message = f"No skill is named '{skill_name}'. Nothing was written."
        else:
            message = f"{matches} skills are named '{skill_name}'. Nothing was written."
        super().__init__(message)
        self.skill_name = skill_name
        self.matches = matches


class SkillMismatchError(FutureAGIError):
    """The push landed on another skill than the one named; no label was moved.

    `unchanged` is True when the push returned an existing version instead of creating
    one.
    """

    def __init__(
        self,
        *,
        expected_name: str,
        skill_id: str,
        skill_name: str,
        version: int,
        unchanged: bool = False,
    ) -> None:
        outcome = (
            f"the push returned existing version {version}"
            if unchanged
            else f"version {version} was created"
        )
        super().__init__(
            f"The files were pushed to skill '{skill_name}' ({skill_id}), not"
            f" '{expected_name}'; {outcome} and tags sent with the push were applied."
            " No label was moved."
        )
        self.expected_name = expected_name
        self.skill_id = skill_id
        self.skill_name = skill_name
        self.version = version
        self.unchanged = unchanged


class PartialLabelUpdateError(FutureAGIError):
    """Some labels moved before a later label write failed; the cause is `__cause__`.

    `applied` lists the labels that did move; labels after `failed_label` were not tried.
    `outcome_unknown` is False only when the server answered the write of
    `failed_label` with a 3xx or 4xx status, or when the SDK stopped before sending it
    (the client's scope or the request's query changed), which means it was not
    applied. Otherwise
    (no answer, a 5xx, a 2xx that could not be read, or a failure status in the body)
    it may have been applied: read the skill before retrying. `release_revision` is the
    revision after the last confirmed write.
    """

    def __init__(
        self,
        *,
        skill_id: str,
        version: int,
        applied: tuple[str, ...],
        failed_label: str,
        release_revision: int,
        outcome_unknown: bool = False,
    ) -> None:
        if outcome_unknown:
            message = (
                f"The outcome of moving label '{failed_label}' is unknown; labels already"
                f" moved: {_quoted(applied)}. Read the skill before retrying."
            )
        else:
            message = (
                f"Moving label '{failed_label}' failed; labels already moved:"
                f" {_quoted(applied)}. Later labels were not tried."
            )
        super().__init__(message)
        self.skill_id = skill_id
        self.version = version
        self.applied = applied
        self.failed_label = failed_label
        self.release_revision = release_revision
        self.outcome_unknown = outcome_unknown


# --- local validation (ValueError, before any request) ---------------------------------
#
# Messages name the argument (and index) and the expected format; they never repeat the
# rejected value, which may be file content passed in the wrong place.


def _int_in(value: object, low: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= MAX_SAFE_INT


def _plain_str(value: object, argument: str) -> str:
    # Exactly the built-in str: a subclass could check as one text and send another.
    if type(value) is not str:
        raise ValueError(f"{argument} must be a plain str")
    return value


def _check_name(name: object) -> str:
    _plain_str(name, "name")
    if len(name) > MAX_NAME or not _NAME.fullmatch(name):
        raise ValueError(
            "name must be lowercase letters and digits separated by single hyphens,"
            f" at most {MAX_NAME} characters"
        )
    return name


def _check_labels(labels: object, *, allow_empty: bool = False) -> tuple[str, ...]:
    if isinstance(labels, (str, bytes)) or not isinstance(labels, Sequence):
        raise ValueError("labels must be a list of label names")
    out = tuple(labels)
    if not out and not allow_empty:
        raise ValueError("labels must name at least one label")
    if len(out) > MAX_LABELS:
        raise ValueError(f"at most {MAX_LABELS} labels can be set at once")
    for index, label in enumerate(out):
        _plain_str(label, f"labels[{index}]")
        if not _LABEL.fullmatch(label) or label == "latest":
            raise ValueError(
                f"labels[{index}] is not a valid label: use 1-40 lowercase letters, digits"
                " or hyphens, starting with a letter or digit; 'latest' is reserved"
            )
    if len(set(out)) != len(out):
        raise ValueError("labels must not repeat")
    return out


def _check_version(version: object) -> int:
    if not _int_in(version, 1):
        raise ValueError(f"version must be an integer from 1 to {MAX_SAFE_INT}")
    return version


def _check_revision(value: object) -> Optional[int]:
    if value is None:
        return None
    if not _int_in(value, 0):
        raise ValueError(f"expected_release_revision must be an integer from 0 to {MAX_SAFE_INT}")
    return value


def _check_digest(value: object) -> Optional[str]:
    if value is None:
        return None
    _plain_str(value, "expected_digest")
    if not _DIGEST.fullmatch(value):
        raise ValueError("expected_digest must look like 'sha256:' followed by 64 hex digits")
    return value


def _check_note(value: object, limit: int, field: str) -> str:
    # None is refused: only leaving the argument out gives the empty default.
    _plain_str(value, field)
    if len(value) > limit:
        raise ValueError(f"{field} must be a string of at most {limit} characters")
    return value


def _check_evidence(value: object) -> Optional[str]:
    if value is None:
        return None
    _plain_str(value, "evidence_run_id")
    if not _UUID.fullmatch(value):
        raise ValueError(
            "evidence_run_id must be a UUID written as 8-4-4-4-12 hexadecimal digits"
        )
    return value


def _check_bool(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be True or False")
    return value


def _check_tags(tags: object) -> Optional[list[str]]:
    if tags is None:
        return None
    if isinstance(tags, (str, bytes)) or not isinstance(tags, Sequence):
        raise ValueError("tags must be a list of tag names or None")
    out = list(tags)
    if len(out) > MAX_TAGS:
        raise ValueError(f"at most {MAX_TAGS} tags are allowed")
    for index, tag in enumerate(out):
        _plain_str(tag, f"tags[{index}]")
        if not _TAG.fullmatch(tag):
            raise ValueError(
                f"tags[{index}] is not a valid tag: use 1-40 lowercase letters, digits, dots,"
                " underscores or hyphens, starting with a letter or digit"
            )
    return out


def _check_files(files: object) -> list[dict[str, str]]:
    if isinstance(files, (str, bytes)) or not isinstance(files, Sequence):
        raise ValueError("files must be a non-empty list of {'path', 'content'} items")
    items = list(files)
    if not items:
        raise ValueError("files must be a non-empty list of {'path', 'content'} items")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, Mapping) or set(item.keys()) != {"path", "content"}:
            raise ValueError(f"files[{index}] must be exactly {{'path': str, 'content': str}}")
        # Each field is read once, so the value checked is the value sent.
        path, content = item["path"], item["content"]
        _plain_str(path, f"files[{index}].path")
        if not path:
            raise ValueError(f"files[{index}].path must not be empty")
        _plain_str(content, f"files[{index}].content")
        if path in seen:
            raise ValueError(f"files[{index}].path repeats an earlier path")
        seen.add(path)
        out.append({"path": path, "content": content})
    return out


# --- SKILL.md frontmatter name (fails closed) ------------------------------------------

_UNREADABLE = (
    "SKILL.md must start with a '---' frontmatter block that has exactly one top-level"
    " 'name' key equal to the skill name"
)
_TOO_LARGE = "SKILL.md frontmatter is larger than 64 KiB"
# YAML separation whitespace: the only characters trimmed around keys and values.
_SEPARATION = " \t"
# Whitespace as JavaScript's \s defines it, plus the unit separator U+001F (U+001C-U+001E
# are refused as line breaks). Never trimmed: used only to refuse a name key padded with
# it, so both SDKs refuse the same keys.
_UNICODE_SPACE = "\t\n\x0b\x0c\x1f\r \xa0" + "".join(
    chr(code)
    for code in (0x1680, *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF)
)
_FENCE = re.compile(r"---[ \t]*")
# Line breaks a YAML parser or a line split may honour beyond CR and LF.
_OTHER_BREAKS = re.compile("[\\x0b\\x0c\\x1c-\\x1e\\x85" + chr(0x2028) + chr(0x2029) + "]")
_INDENTED_OR_ITEM = re.compile(r"[ \t]|-(?:[ \t]|$)")
# Leading spaces and tabs, then any sequence indicators ('-' and the spaces after it).
_ITEM_PREFIX = re.compile(r"\A[ \t]*(?:-(?:[ \t]+|$))*")
# The first characters of a quoted scalar, a flow collection or a tag or an anchor.
_VALUE_OPENERS = ('"', "'", "[", "{", "!", "&")
# A column-0 line starting with one of these is not a plain key: flow, explicit,
# anchored, aliased, tagged, block-scalar, directive or reserved.
_KEY_UNREADABLE = frozenset(":?{}[],&*!|>%@`<")
_VALUE_DOUBLE = re.compile(r'"([^"\\]*)"[ \t]*(?:#.*)?')
_VALUE_SINGLE = re.compile(r"'([^']*)'[ \t]*(?:#.*)?")
_ENDS_DOUBLE = re.compile(r'"(?:[^"\\]|\\.)*"[ \t]*(?:#.*)?')
_ENDS_SINGLE = re.compile(r"'(?:[^']|'')*'[ \t]*(?:#.*)?")
_ONLY_COMMENT = re.compile(r"[ \t]*(?:#.*)?")
# Complete plain scalars YAML reads as null, a boolean, an integer or a float. A name is
# refused only when it matches one of these whole (0xford and 123-456 stay names).
_NOT_A_STRING = re.compile(
    r"~|null|true|false|yes|no|on|off"
    r"|[-+]?(?:[0-9][0-9_]*|0x[0-9a-f_]+|0o[0-7_]+|0b[01_]+)"
    r"|[-+]?(?:[0-9][0-9_]*(?:\.[0-9_]*)?|\.[0-9_]+)(?:e[-+]?[0-9]+)?"
    r"|[-+]?\.inf|\.nan",
    re.IGNORECASE | re.ASCII,
)


def _key(line: str) -> Optional[tuple[str, str]]:
    """A column-0 key and the text after its colon, or None when the line is not a plain
    `key: value` line. One scan: the key ends at its closing quote or its first colon.

    Refused (None): a quoted key holding a backslash or a '' escape, a colon not followed
    by a space, a tab or the line end, and a `name` key padded with any whitespace
    (`name :`, `"name" :`, a non-breaking space): the colon must follow name, "name" or
    'name' immediately.
    """
    first = line[0]
    if first in ('"', "'"):
        close = line.find(first, 1)
        if close < 0:
            return None
        key = line[1:close]
        if "\\" in key or (first == "'" and line[close + 1:close + 2] == "'"):
            return None
        after = line[close + 1:]
        colon = len(after) - len(after.lstrip(_SEPARATION))
        if after[colon:colon + 1] != ":":
            return None
        padded = colon > 0
        rest = after[colon + 1:]
    else:
        if first in _KEY_UNREADABLE or first in _UNICODE_SPACE:
            return None
        colon = line.find(":")
        if colon < 0:
            return None
        raw = line[:colon]
        if " #" in raw or "\t#" in raw:  # YAML reads the rest of the line as a comment
            return None
        key = raw.rstrip(_SEPARATION)
        padded = len(key) != len(raw)
        rest = line[colon + 1:]
    if rest and rest[0] not in _SEPARATION:
        return None
    if key.strip(_UNICODE_SPACE) == "name" and (padded or key != "name"):
        return None
    return key, rest


def _strip_comment(value: str) -> str:
    """`value` without a trailing comment (YAML needs a space or a tab before '#')."""
    for index in range(1, len(value)):
        if value[index] == "#" and value[index - 1] in _SEPARATION:
            return value[:index]
    return value


def _name_value(rest: str) -> Optional[str]:
    """The value of a single-line `name:` entry as YAML reads it, or None when it may read
    as something else (null, a boolean or a number)."""
    value = rest.strip(_SEPARATION)
    for pattern in (_VALUE_DOUBLE, _VALUE_SINGLE):
        match = pattern.fullmatch(value)
        if match:
            return match.group(1)
    if value.startswith("#"):
        return None
    plain = _strip_comment(value).rstrip(_SEPARATION)
    if not plain or _NOT_A_STRING.fullmatch(plain):
        return None
    return plain


def _ends_on_line(rest: str) -> bool:
    """False when a value starts with a tag or an anchor (fail closed, even when the
    value ends on this line), or opens a quoted scalar or a flow collection that this
    line does not close."""
    value = rest.strip(_SEPARATION)
    if value.startswith(("!", "&")):  # a node property: its value may span later lines
        return False
    if value.startswith('"'):
        return bool(_ENDS_DOUBLE.fullmatch(value))
    if value.startswith("'"):
        return bool(_ENDS_SINGLE.fullmatch(value))
    if not value.startswith(("[", "{")):
        return True
    depth = 0
    quote: Optional[str] = None
    i = 0
    while i < len(value):
        ch = value[i]
        if quote is not None:
            if quote == '"' and ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch in ("[", "{"):
            depth += 1
        elif ch in ("]", "}"):
            depth -= 1
            if depth == 0:
                return bool(_ONLY_COMMENT.fullmatch(value[i + 1:]))
        i += 1
    return False


def _frontmatter_lines(text: str) -> list[str]:
    """The lines of the frontmatter block, opening and closing fence included.

    The text is read line by line from its start (past one byte order mark), with CRLF
    and CR read as LF, and only up to the closing fence: the body is never split or
    copied. A first line that is not a fence raises `_UNREADABLE` before any size check,
    however long it is. After the opening fence, the UTF-8 size of the lines joined by LF
    is counted as they are read, and reading stops with `_TOO_LARGE` as soon as it passes
    64 KiB, terminated or not.
    """
    start = 1 if text.startswith(chr(0xFEFF)) else 0  # byte order mark
    lines: list[str] = []
    size = -1  # no LF before the opening fence
    while True:
        # A line longer than the limit in characters is longer in bytes too.
        stop = min(len(text), start + MAX_FRONTMATTER_BYTES + 1)
        for brk in ("\n", "\r"):
            found = text.find(brk, start, stop)
            if found >= 0:
                stop = found
        line = text[start:stop]
        # Fence first: a long first line that is not a fence means no frontmatter.
        if not lines and not _FENCE.fullmatch(line):
            raise ValueError(_UNREADABLE)
        size += 1 + len(line.encode("utf-8", "surrogatepass"))
        if size > MAX_FRONTMATTER_BYTES:
            raise ValueError(_TOO_LARGE)
        lines.append(line)
        if len(lines) > 1 and _FENCE.fullmatch(line):
            return lines
        if stop >= len(text):  # no closing fence
            raise ValueError(_UNREADABLE)
        start = stop + (2 if text.startswith("\r\n", stop) else 1)


def _frontmatter_name(files: Sequence[Mapping[str, str]]) -> str:
    """The `name` in SKILL.md's frontmatter. Fails closed: anything not plainly readable
    as exactly one top-level `name:` key holding a skill name raises ValueError.

    One leading byte order mark is dropped and CRLF or CR become LF. The block, from the
    opening through the closing fence line joined by LF, may be at most 64 KiB as UTF-8;
    reading stops there, so a larger block is refused whether or not it is terminated,
    and the body after the closing fence is never read. Only spaces and tabs are
    trimmed. Refused: no fenced block, an unterminated block, a larger block, any other
    line break in the block, content before the first column-0 key, a column-0 line that is not a plain key (explicit, tagged, anchored, aliased or
    flow keys, quoted keys with a backslash), a `name` key padded with any whitespace or
    not followed immediately by its colon, a top-level value that starts with a tag
    or an anchor (even one that ends on its line, such as `description: !!str x`) or
    continues past its line in quotes or brackets, a top-level key with no value on its
    line whose next content line (indented, or a column-0 '- ' item) starts, past any
    '- ' indicators, with a tag or an anchor (even when that line closes the value), or
    with a quote or a bracket that line does not close (so a quoted nested key such as
    `"x-key": v` there is refused too), zero or several `name` keys, a name continued
    on a later indented line, or a name YAML reads as null, a boolean or a number.
    """
    skill = [item["content"] for item in files if item["path"] == "SKILL.md"]
    if len(skill) != 1:
        raise ValueError("files must contain exactly one SKILL.md")
    lines = _frontmatter_lines(skill[0])
    end = len(lines) - 1
    if any(_OTHER_BREAKS.search(line) for line in lines):
        raise ValueError(_UNREADABLE)
    values: list[Optional[str]] = []
    keyed = False
    after_name = False  # the next line that is not blank or a comment may continue the name
    pending = False  # the last top-level key had no value on its own line
    for i in range(1, end):
        line = lines[i]
        trimmed = line.strip(_SEPARATION)
        if trimmed == "" or trimmed.startswith("#"):
            continue
        if after_name:
            after_name = False
            if line[0] in _SEPARATION:  # YAML would continue the name onto this line
                raise ValueError(_UNREADABLE)
        if pending:
            pending = False
            # An indented or '- ' item line here holds the key's value. Past any '- '
            # indicators, a quote or a bracket this line does not close, a tag or an
            # anchor may run on over later lines, so it is refused like one opened on
            # the key's line.
            if _INDENTED_OR_ITEM.match(line):
                held = _ITEM_PREFIX.sub("", line, count=1)
                if held.startswith(_VALUE_OPENERS) and not _ends_on_line(held):
                    raise ValueError(_UNREADABLE)
        if _INDENTED_OR_ITEM.match(line):
            if not keyed:  # content before the first column-0 key
                raise ValueError(_UNREADABLE)
            continue
        entry = _key(line)
        if entry is None or not _ends_on_line(entry[1]):
            raise ValueError(_UNREADABLE)
        keyed = True
        pending = bool(_ONLY_COMMENT.fullmatch(entry[1]))
        if entry[0] != "name":  # exactly name, "name" or 'name': the key is never trimmed
            continue
        values.append(_name_value(entry[1]))
        after_name = True
    if len(values) != 1:
        raise ValueError(_UNREADABLE)
    value = values[0]
    if value is None or len(value) > MAX_NAME or not _NAME.fullmatch(value):
        raise ValueError(_UNREADABLE)
    return value


# --- request bodies ------------------------------------------------------------------


def _push_body(
    files: Any,
    *,
    note: Any,
    tags: Any,
    acknowledge_warnings: Any,
    expected_digest: Any,
    expected_release_revision: Optional[int] = None,
    evidence_run_id: Optional[str] = None,
) -> dict[str, Any]:
    """The publish body. Labels are always empty: a push never moves a label.

    Keys, in order: files, note, labels, acknowledge_warnings, then tags,
    expected_digest, expected_release_revision and evidence_run_id when present.
    """
    body: dict[str, Any] = {
        "files": _check_files(files),
        "note": _check_note(note, MAX_NOTE, "note"),
        "labels": [],
        "acknowledge_warnings": _check_bool(acknowledge_warnings, "acknowledge_warnings"),
    }
    checked_tags = _check_tags(tags)
    if checked_tags is not None:
        body["tags"] = checked_tags
    digest = _check_digest(expected_digest)
    if digest is not None:
        body["expected_digest"] = digest
    revision = _check_revision(expected_release_revision)
    if revision is not None:
        body["expected_release_revision"] = revision
    evidence = _check_evidence(evidence_run_id)
    if evidence is not None:
        body["evidence_run_id"] = evidence
    return body


def _label_body(
    version: int,
    release_revision: int,
    expected_version: Optional[int],
    *,
    expected_digest: Optional[str],
    note: str,
    evidence_run_id: Optional[str],
) -> dict[str, Any]:
    # expected_version None is sent as JSON null: "this label must not exist yet".
    body: dict[str, Any] = {
        "version": version,
        "expected_release_revision": release_revision,
        "expected_version": expected_version,
    }
    if expected_digest is not None:
        body["expected_digest"] = expected_digest
    if note:
        body["note"] = note
    if evidence_run_id is not None:
        body["evidence_run_id"] = evidence_run_id
    return body


def _list_query(name: str, page: int) -> dict[str, Any]:
    return {"search": name, "sort": "name", "page_size": LIST_PAGE_SIZE, "page": page}


# --- raw response checks (ResponseValidationError, data=None) ---------------------------


_BAD_RETURNED_NAME = "push skill name is not a valid skill name"


def _invalid(op_id: str, message: str) -> ResponseValidationError:
    return ResponseValidationError(op_id, ValueError(message), None)


def _is_text(value: object) -> bool:
    return isinstance(value, str) and value != ""


def _wire_int(value: object, low: int) -> Optional[int]:
    """A JSON number read as an integer from `low` to MAX_SAFE_INT, else None.

    One rule for both SDKs (TypeScript cannot see how a number was spelled): a number is
    an integer when its value is integral and safe, so 5.0 reads as 5. A bool is never
    a number.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not value.is_integer():
            return None
        value = int(value)
    elif not isinstance(value, int):
        return None
    return value if low <= value <= MAX_SAFE_INT else None


def _unwrap(data: object, op_id: str, what: str) -> Any:
    """The result inside a `{status, result}` envelope. A body with a `status` that is
    not exactly true is a failure, whatever else it holds."""
    if isinstance(data, dict):
        if "status" in data and data["status"] is not True:
            raise _invalid(op_id, f"{what} answered with a failure status")
        if "result" in data:
            return data["result"]
    return data


@dataclass(frozen=True)
class _SkillState:
    skill_id: str
    name: str
    release_revision: int
    protected: frozenset[str]
    labels: Mapping[str, int]
    latest_version: Optional[int]


def _check_skill_id(skill_id: object, op_id: str, missing: str) -> str:
    if not _is_text(skill_id):
        raise _invalid(op_id, missing)
    # The id goes into label-write URLs: only the contract's UUID form is accepted.
    if not _UUID.fullmatch(skill_id):
        raise _invalid(op_id, "skill id is not a UUID")
    return skill_id


def _state(item: object, op_id: str) -> _SkillState:
    if not isinstance(item, dict):
        raise _invalid(op_id, "skill is not an object")
    skill_id = _check_skill_id(item.get("id"), op_id, "skill id is missing")
    name = item.get("name")
    if not _is_text(name):
        raise _invalid(op_id, "skill name is missing")
    revision = _wire_int(item.get("release_revision"), 0)
    if revision is None:
        raise _invalid(op_id, "skill release_revision is missing or not an integer")
    protected = item.get("protected_label_names")
    if not isinstance(protected, list) or not all(_is_text(x) for x in protected):
        raise _invalid(op_id, "skill protected_label_names is missing or not a list of names")
    labels = item.get("labels")
    if not isinstance(labels, list):
        raise _invalid(op_id, "skill labels is missing or not a list")
    pointers: dict[str, int] = {}
    for entry in labels:
        if not isinstance(entry, dict):
            raise _invalid(op_id, "skill label is not an object")
        label, version = entry.get("name"), _wire_int(entry.get("version"), 1)
        if not _is_text(label) or version is None or label in pointers:
            raise _invalid(op_id, "skill label has no valid name and version")
        pointers[label] = version
    # Only an explicit null is accepted; a missing key is refused like any other field.
    if "latest_version" not in item:
        raise _invalid(op_id, "skill latest_version is not null or an integer")
    latest = item["latest_version"]
    if latest is not None:
        latest = _wire_int(latest, 1)
        if latest is None:
            raise _invalid(op_id, "skill latest_version is not null or an integer")
    return _SkillState(
        skill_id=skill_id,
        name=name,
        release_revision=revision,
        protected=frozenset(protected),
        labels=pointers,
        latest_version=latest,
    )


def _list_page(data: object, page: int) -> tuple[list[Any], bool]:
    """The items of one list page and whether it is the last page. A page that is not
    plainly readable, or is not the page asked for, fails closed rather than looking like
    "no skill"."""
    op_id = OP_LIST.id
    data = _unwrap(data, op_id, "skill list")
    if not isinstance(data, dict):
        raise _invalid(op_id, "skill list page is not an object")
    items = data.get("results")
    if not isinstance(items, list):
        raise _invalid(op_id, "skill list page has no results list")
    total = _wire_int(data.get("total_pages"), 0)
    if total is None:
        raise _invalid(op_id, "skill list page has no valid total_pages")
    number = _wire_int(data.get("page"), 0)
    if number is None:
        raise _invalid(op_id, "skill list page has no valid page number")
    if number != page:
        raise _invalid(op_id, f"skills list returned page {number} for page {page}")
    if items and page > total:
        raise _invalid(op_id, "skill list page is past total_pages")
    if not items and page < total:
        raise _invalid(op_id, "skill list page is empty before total_pages")
    return items, page >= total or not items


def _exact(item: object, name: str) -> bool:
    """Whether a list item is the skill named exactly `name` (search also matches others)."""
    if not isinstance(item, dict) or not isinstance(item.get("name"), str):
        raise _invalid(OP_LIST.id, "skill list item has no name")
    return item["name"] == name


def _single(matches: list[Any], name: str, *, required: bool) -> Optional[_SkillState]:
    if len(matches) == 1:
        return _state(matches[0], OP_LIST.id)
    if not matches and not required:
        return None
    raise SkillNotFoundError(skill_name=name, matches=len(matches))


def _push_result(data: object) -> Any:
    """The push result inside its envelope; call before `_pushed`."""
    return _unwrap(data, OP_PUBLISH.id, "push")


def _pushed(data: object) -> SkillVersion:
    """The pushed version. Only the push fields are checked here; `publish` also reads
    the whole pushed skill with `_pushed_state`."""
    op_id = OP_PUBLISH.id
    if not isinstance(data, dict):
        raise _invalid(op_id, "push result is not an object")
    unchanged, version = data.get("unchanged"), data.get("version")
    revision = _wire_int(data.get("release_revision"), 0)
    if revision is None:
        raise _invalid(op_id, "push release_revision is missing or not an integer")
    if not isinstance(unchanged, bool):
        raise _invalid(op_id, "push unchanged is missing or not a boolean")
    if not isinstance(version, dict):
        raise _invalid(op_id, "push version is missing")
    number, digest = _wire_int(version.get("number"), 1), version.get("digest")
    if number is None:
        raise _invalid(op_id, "push version number is missing or not an integer")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise _invalid(op_id, "push version digest is missing or malformed")
    skill = data.get("skill")
    if not isinstance(skill, dict):
        raise _invalid(op_id, "push skill is missing")
    skill_id = _check_skill_id(skill.get("id"), op_id, "push skill id is missing")
    name = skill.get("name")
    if not _is_text(name):
        raise _invalid(op_id, "push skill name is missing")
    # Checked with the requested name's grammar before any message can quote it.
    if len(name) > MAX_NAME or not _NAME.fullmatch(name):
        raise _invalid(op_id, _BAD_RETURNED_NAME)
    return SkillVersion(
        skill_id=skill_id,
        name=name,
        number=number,
        digest=digest,
        unchanged=unchanged,
        release_revision=revision,
    )


def _pushed_state(data: Any) -> _SkillState:
    """The full state of the pushed skill; call after `_pushed` accepted `data`."""
    return _state(data["skill"], OP_PUBLISH.id)


def _label_revision(data: object, label: str, version: int) -> int:
    op_id = OP_SET_LABEL.id
    data = _unwrap(data, op_id, "label write")
    if not isinstance(data, dict):
        raise _invalid(op_id, "label result is not an object")
    if data.get("name") != label or _wire_int(data.get("version"), 1) != version:
        raise _invalid(op_id, "label result does not name the requested label and version")
    revision = _wire_int(data.get("release_revision"), 0)
    if revision is None:
        raise _invalid(op_id, "label release_revision is missing or not an integer")
    return revision


# --- decisions -----------------------------------------------------------------------


def _classify(
    state: _SkillState, version: int, labels: Sequence[str]
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """(unchanged, protected, direct), each in input order. A label already at `version`
    is unchanged even when protected: nothing is written for it."""
    unchanged = tuple(label for label in labels if state.labels.get(label) == version)
    protected = tuple(
        label for label in labels if label not in unchanged and label in state.protected
    )
    direct = tuple(
        label for label in labels if label not in unchanged and label not in protected
    )
    return unchanged, protected, direct


def _check_expected_revision(state: _SkillState, expected: Optional[int]) -> None:
    if expected is not None and expected != state.release_revision:
        raise StaleReleaseRevisionError(expected=expected, current=state.release_revision)


def _check_before_push(
    state: Optional[_SkillState],
    labels: tuple[str, ...],
    expected_release_revision: Optional[int],
) -> None:
    """Refusals `publish` makes from its pre-read, before anything is pushed.

    A skill that does not exist yet refuses the labels a new skill protects by default.
    An existing skill refuses every requested label it protects, whatever version the
    label points at: `publish` never reports a protected label as unchanged.
    """
    if state is None:
        refused = tuple(label for label in labels if label in DEFAULT_PROTECTED_ON_NEW_SKILL)
        if refused:
            raise ProtectedLabelError(skill_id=None, labels=refused, release_revision=None)
        return
    _check_expected_revision(state, expected_release_revision)
    refused = tuple(label for label in labels if label in state.protected)
    if refused:
        raise ProtectedLabelError(
            skill_id=state.skill_id,
            labels=refused,
            release_revision=state.release_revision,
        )


def _check_after_push(state: _SkillState, labels: tuple[str, ...], pushed: SkillVersion) -> None:
    """`publish`'s backstop against the pushed skill, before any label write.

    Every requested label the pushed skill protects is refused, even one already at the
    pushed version (protection is checked before "unchanged"). `version` is the pushed
    number when the push created it, and None when the push returned an existing version
    unchanged.
    """
    refused = tuple(label for label in labels if label in state.protected)
    if refused:
        raise ProtectedLabelError(
            skill_id=state.skill_id,
            labels=refused,
            release_revision=state.release_revision,
            version=None if pushed.unchanged else pushed.number,
        )


def _check_bound(
    before: Optional[_SkillState], state: _SkillState, name: str, pushed: SkillVersion
) -> None:
    if state.name != name or (before is not None and state.skill_id != before.skill_id):
        raise SkillMismatchError(
            expected_name=name,
            skill_id=state.skill_id,
            skill_name=state.name,
            version=pushed.number,
            unchanged=pushed.unchanged,
        )


def _outcome_unknown(exc: Exception, *, sent: bool = True) -> bool:
    # Only a 3xx or 4xx answer from the server, or the SDK's own stop before sending (a
    # scope or query change), says the write was not applied. No answer, a 5xx (possibly
    # sent after the write committed), an unreadable 2xx or a 2xx with a failure status
    # may have been.
    if not sent:
        return False
    if not isinstance(exc, APIError):
        return True
    return exc.status_code < 300 or exc.status_code >= 500


def _partial(
    exc: Exception,
    state: _SkillState,
    version: int,
    applied: list[str],
    label: str,
    release_revision: int,
    *,
    sent: bool = True,
) -> PartialLabelUpdateError:
    return PartialLabelUpdateError(
        skill_id=state.skill_id,
        version=version,
        applied=tuple(applied),
        failed_label=label,
        release_revision=release_revision,
        outcome_unknown=_outcome_unknown(exc, sent=sent),
    )
