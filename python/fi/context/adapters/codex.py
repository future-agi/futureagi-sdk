"""Project-scoped Codex materialization; native discovery remains unqualified.

No host process, hooks, settings, package scripts or model calls are executed.
Only explicitly managed instruction outputs and native skill files are written.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote, unquote, urlsplit

from ..lock import InstallationError, collision_key, validate_path

PROFILE_VERSION = "1"


@dataclass(frozen=True)
class Profile:
    id: Literal["codex", "claude-code"]
    skills_directory: str
    import_file: str | None
    version: str = PROFILE_VERSION
    qualification: str = "preview"


PROFILE = Profile("codex", ".agents/skills", None)


def managed_block(context_id: str, body: bytes) -> bytes:
    return (
        f"<!-- futureagi:context:{context_id}:begin -->\n".encode()
        + body
        + (b"" if body.endswith(b"\n") else b"\n")
        + f"<!-- futureagi:context:{context_id}:end -->\n".encode()
    )


def split_managed(content: bytes, context_id: str) -> tuple[bytes, bytes, bytes]:
    begin = f"<!-- futureagi:context:{context_id}:begin -->\n".encode()
    end = f"<!-- futureagi:context:{context_id}:end -->\n".encode()
    if (
        content.count(begin) != 1
        or content.count(end) != 1
        or content.count(b"<!-- futureagi:context:") != 2
    ):
        raise InstallationError(
            "local_modifications",
            "Managed instruction boundaries are missing, duplicated, or edited.",
        )
    start = content.index(begin)
    stop = content.index(end) + len(end)
    if stop <= start:
        raise InstallationError(
            "local_modifications", "Managed instruction boundaries are out of order."
        )
    return content[:start], content[start:stop], content[stop:]


def require_utf8_local(content: bytes) -> None:
    """Review diffs and campaign exports decode text; never record bytes they cannot show."""
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        raise InstallationError(
            "runtime_incompatible",
            "Existing project instructions (AGENTS.md or CLAUDE.md) are not UTF-8 text; re-save them as UTF-8 and plan again.",
            7,
        ) from None


def preserve_local(
    content: bytes | None, block: bytes, *, adopt: bool
) -> tuple[bytes, bytes, bool]:
    if content is None:
        return block, b"", False
    if b"<!-- futureagi:context:" in content:
        raise InstallationError(
            "unmanaged_collision",
            "Preexisting managed-looking instructions require their original ownership lock.",
        )
    if not adopt:
        raise InstallationError(
            "unmanaged_collision",
            "Existing project instructions require an explicit local-segment adoption plan.",
        )
    require_utf8_local(content)
    # Put the managed block first, preserving every preexisting local byte exactly.
    return block + content, content, True


def check_supporting_path(path: str) -> None:
    """Reject imported host-control names even when those names do not yet exist."""
    validate_path(path, source=True)
    parts = [collision_key(part) for part in path.split("/")]
    forbidden = {
        ".git",
        ".github",
        ".claude",
        ".codex",
        ".cursor",
        ".gemini",
        ".vscode",
        ".agents",
        ".mcp.json",
        "node_modules",
    }
    names = {
        "agents.md",
        "agents.override.md",
        "claude.md",
        "claude.local.md",
        "gemini.md",
        "package.json",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "makefile",
        "dockerfile",
        "compose.yml",
        "docker-compose.yml",
        ".env",
        ".gitmodules",
    }
    if any(part in forbidden or part in names for part in parts):
        raise InstallationError(
            "destination_forbidden",
            "Supporting content includes a host-control or alternate instruction path.",
            7,
        )


def _header_nodes(line: str) -> tuple[str, ...]:
    """Text where a YAML node can open on one frontmatter line.

    Anchors (&), aliases (*) and tags (!) are syntax only where a node opens:
    the line content after block indicators ("- ", "? ", ": ") and a mapping
    value. Elsewhere in a plain or quoted scalar they are ordinary text.
    Only space and tab are YAML whitespace: a plain key may start with any
    other character, including a Unicode space such as U+00A0 or U+3000.
    """
    content = re.sub(r"^ *(?:[-?:](?: +|$))*", "", line)
    key = re.match(
        r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^ \t#&*!\[{][^\n]*?) *:(?: +|$)""",
        content,
    )
    return (content, content[key.end() :]) if key else (content,)


# What may follow a complete node on its line: spaces, then nothing or a
# comment after a space.
_TRAILER = re.compile(r"(?: +#.*| *)")
# The only block scalar header followed: "|" or ">" with an optional chomping
# indicator and no indentation indicator.
_BLOCK_SCALAR = re.compile(r"[|>][+-]?(?: +#.*| *)")
# "<<" that is a merge key where a key can open: at the end of a line, or
# before a flow indicator or a comment (see check_skill_frontmatter).
_BARE_MERGE_KEY = re.compile(r"<<\s*(?:$|[,\]}#])")


def _quote_end(text: str) -> int:
    """Length of the quoted scalar that opens text, or -1 when it does not close on this line.

    text[0] is the quote. In double quotes a backslash escapes the next
    character; in single quotes '' is a quote. It matches the futureagi CLI's
    quoteEnd.
    """
    quote = text[0]
    i = 1
    while i < len(text):
        c = text[i]
        if quote == '"' and c == "\\":
            i += 1
        elif quote == "'" and c == "'" and text[i + 1 : i + 2] == "'":
            i += 1
        elif c == quote:
            return i + 1
        i += 1
    return -1


# Where _flow_closes stands between two characters of a flow collection.
_FLOW_NODE_START = 0  # after "[", "{" or ",", or a spaced "?" or ":" there: a quote opens a quoted scalar
_FLOW_PLAIN = 1  # inside a plain scalar: a quote is text
_FLOW_AFTER_NODE = 2  # after a quoted scalar or a nested collection closed
_FLOW_UNSURE = 3  # after a ":" or "?" that YAML parsers may read differently


def _flow_closes(text: str) -> bool:
    """Whether the flow collection that opens at text[0] closes on this line in a simple form.

    The checker follows the form exactly, and nothing may come after the
    collection but spaces and a comment. Only these steps are followed:
    brackets that nest and match; a comma; a quoted scalar that opens where a
    node starts and closes on this line; a quote inside a plain scalar
    (text); a spaced "?" or ":" where a node starts; and a spaced ":" after a
    quoted scalar or a nested collection. A ":" or "?" anywhere else,
    including a spaced one after plain text, is unsure, and a quote after it
    does not close. Any "#" inside the collection, a tab, or text right after
    a quoted scalar or a nested collection does not close either. It matches
    the futureagi CLI's flowCloses.
    """
    stack: list[str] = []
    at = _FLOW_NODE_START
    i = 0
    while i < len(text):
        if i > 0 and not stack:
            return _TRAILER.fullmatch(text[i:]) is not None
        c = text[i]
        if c in "[{":
            stack.append(c)
            at = _FLOW_NODE_START
        elif c in "]}":
            if not stack or (c == "]") != (stack[-1] == "["):
                return False
            stack.pop()
            at = _FLOW_AFTER_NODE
        elif c == ",":
            at = _FLOW_NODE_START
        elif c in "\"'":
            if at == _FLOW_NODE_START:
                n = _quote_end(text[i:])
                if n < 0:
                    return False
                i += n - 1
                at = _FLOW_AFTER_NODE
            elif at != _FLOW_PLAIN:
                return False
        elif c in ":?":
            spaced = text[i + 1 : i + 2] == " "
            if spaced and (
                at == _FLOW_NODE_START or (c == ":" and at == _FLOW_AFTER_NODE)
            ):
                at = _FLOW_NODE_START
            else:
                at = _FLOW_UNSURE
        elif c == " ":
            pass
        elif c in "#\t":
            return False
        else:
            if at == _FLOW_AFTER_NODE:
                return False
            at = _FLOW_PLAIN
        i += 1
    return not stack


def _line_latches(nodes: tuple[str, ...]) -> bool:
    """Whether a header line may leave YAML state that later lines depend on and the checker does not follow.

    That is a flow collection that does not close by _flow_closes, a quoted
    scalar that does not close on the line (or, as the last node, has more
    than a comment after it), or a block scalar header other than
    _BLOCK_SCALAR. A block scalar's body is checked line by line like any
    other line, so it can only latch, never unlatch. It matches the futureagi
    CLI's lineLatches.
    """
    for i, node in enumerate(nodes):
        if not node:
            continue
        if node[0] in "[{":
            if not _flow_closes(node):
                return True
        elif node[0] in "\"'":
            n = _quote_end(node)
            last = i == len(nodes) - 1
            if n < 0 or (last and _TRAILER.fullmatch(node[n:]) is None):
                return True
        elif node[0] in "|>":
            if _BLOCK_SCALAR.fullmatch(node) is None:
                return True
    return False


def check_skill_frontmatter(raw: bytes) -> None:
    """Conservative portable subset; unknown YAML/control semantics fail closed.

    This is not a general YAML rewriter. Quoted keys, aliases, tags, merge keys,
    flow mappings and host extensions need separate qualification, not a guess.
    On a line where a flow collection opens, and on every line after the header
    latches (_line_latches), any &, * or ! after whitespace or a flow indicator
    is refused. Only LF and CRLF may end a line of the header.

    The only state carried from one line to the next is the latch, and it is
    never cleared. Each line is checked on its own; a line leaves the header
    unlatched only when _line_latches finds nothing it does not follow, so no
    line can end an earlier line's flow collection or quoted scalar. Once
    latched, every later line gets the check a line inside a flow collection
    gets. It matches the futureagi CLI's checkFrontmatter.
    """
    advanced = InstallationError(
        "runtime_incompatible",
        "Advanced YAML/control semantics are not qualified for installation.",
        7,
    )
    text = raw.decode("utf-8")
    lines = text.splitlines()
    breaks = [
        part[len(line) :]
        for part, line in zip(text.splitlines(keepends=True), lines)
    ]
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise InstallationError(
            "runtime_incompatible", "A skill lacks portable frontmatter.", 7
        )
    end = lines[1:].index("---")
    # A lone CR, U+0085, U+2028 or U+2029 ends a line for some YAML parsers and
    # not for others, and for a host that splits frontmatter at LF only it may
    # not end the delimiter line either.
    if any(b not in ("\n", "\r\n", "") for b in breaks[: end + 2]):
        raise advanced
    header = lines[1 : end + 1]
    if len("\n".join(header).encode()) > 16384:
        raise InstallationError(
            "runtime_incompatible", "Skill frontmatter exceeds its limit.", 7
        )
    allowed = {"name", "description", "license", "compatibility", "metadata"}
    seen: set[str] = set()
    latched = False
    # The column of the key whose value is a block scalar header or a plain
    # scalar, while the lines after it may continue that value; -1 otherwise.
    scalar_col = -1
    for line in header:
        # A line of spaces and tabs is blank. A line of other Unicode spaces is
        # content to YAML; it has no indicator, so it is skipped only before
        # the header latches.
        if not line.strip(" \t") or (not latched and not line.strip()):
            continue
        # Only space and tab separate a comment: after a Unicode space, "#"
        # starts a plain scalar that YAML can read as a key. After the header
        # latches a "#" line is still checked, as it may be quoted text.
        comment = line.lstrip(" \t").startswith("#")
        if comment and not latched:
            continue
        nodes = _header_nodes(line)
        flow = any(node.startswith(("[", "{")) for node in nodes)
        # "<<" before a ":" is a merge key anywhere on a line. Where a key can
        # open, "<<" is also one at the end of a line (an explicit "? <<" key,
        # or a key whose ":" is on a later line) or before a flow indicator or
        # a comment: at the start of the line content after block indicators,
        # unless the line is a block scalar body line or a plain scalar's
        # continuation line, and anywhere on a line in a flow collection or
        # after the header latches. In plain text elsewhere, such as "Shift
        # with <<, >> and mask.", it is not a key. It matches the futureagi
        # CLI's mergeKey and bareMergeKey.
        # A line indented deeper than the key of a block scalar header or a
        # plain value is scalar text, where "<<" cannot open a key.
        in_scalar = scalar_col >= 0 and len(line) - len(line.lstrip(" ")) > scalar_col
        merge = (
            re.search(r"<<\s*:", line)
            or (not in_scalar and _BARE_MERGE_KEY.match(nodes[0]))
            or ((latched or flow) and _BARE_MERGE_KEY.search(line))
        )
        if (
            "\t" in line
            or merge
            or any(node.startswith(("&", "*", "!")) for node in nodes)
            or ((latched or flow) and re.search(r"(^|[\s\[{,:?])[&*!]", line))
        ):
            raise advanced
        if not in_scalar:
            scalar_col = -1
            value = nodes[-1]
            if len(nodes) == 2 and value and value[0] not in "\"'[{#":
                scalar_col = len(line) - len(nodes[0])
        latched = latched or _line_latches(nodes)
        if comment or line.startswith(" "):
            continue
        # Only a space separates a value from its key: YAML reads no other.
        match = re.fullmatch(r"([a-z][a-z-]*):(?: .*)?", line)
        if match is None or match[1] not in allowed or match[1] in seen:
            raise InstallationError(
                "runtime_incompatible",
                "Host extensions or nonportable frontmatter require manual integration.",
                7,
            )
        seen.add(match[1])
    if not {"name", "description"}.issubset(seen):
        raise InstallationError(
            "runtime_incompatible", "Skill name and description are required.", 7
        )


# An inline !`command` on one line. Between the "!" and the backtick it allows
# space, tab and the Unicode spaces U+00A0, U+1680, U+2000-U+200A, U+202F,
# U+205F and U+3000, spelled out as escapes so the futureagi CLI's shellSubst
# reads exactly the same set.
_SHELL_SUBST = re.compile(
    r"![ \t\U000000a0\U00001680\U00002000-\U0000200a\U0000202f\U0000205f\U00003000]*`"
)
# The text Claude Code runs as a multi-line command wherever it appears, not
# only at the start of a line. Any SKILL.md that contains it is refused for
# Claude Code, so prose that only shows the syntax (in a heading, a table, an
# HTML comment) is refused on purpose. It matches the futureagi CLI's
# shellFenceMark.
_SHELL_FENCE_MARK = "```!"
# The indent, blockquote or list markers and the opener of a code fence. Only
# the opener is matched by the regex; the rest of the line is checked in
# _is_shell_fence_line, so a long run of backticks is read in linear time.
_SHELL_FENCE_OPEN = re.compile(r"(?:[ \t>]|[-+*][ \t]|[0-9]{1,9}[.)][ \t])*(`{3,}|~{3,})")


def _is_shell_fence_line(line: str) -> bool:
    """Whether a line opens a code fence with "!" in its info string.

    The second layer after the literal ```! check. To be safe, a "!" anywhere
    in the info string counts, so no whitespace class is needed (a U+00A0
    before the "!" is refused too), and a fence such as "```js // hi!" is
    refused on purpose. A backtick fence's info string has no backtick, so
    "```x``` then!" (an inline code span) is not a fence. Any indent,
    blockquote or list marker may come before the fence. A "~~~!" fence is
    refused too, although the host does not run it. It matches the futureagi
    CLI's shellFence, ^prefix(?:`{3,}[^`]*!|~{3,}.*!).
    """
    opener = _SHELL_FENCE_OPEN.match(line)
    if opener is None:
        return False
    rest = line[opener.end() :]
    if "!" not in rest:
        return False
    return opener[1][0] == "~" or "`" not in rest[: rest.index("!")]


def _has_shell_fence(text: str) -> bool:
    """Whether a line of text opens a code fence with "!" in its info string.

    Lines are split as str.splitlines does, so any line break a Markdown
    reader may use starts a line here too. It matches the futureagi CLI's
    hasShellFence.
    """
    return any(_is_shell_fence_line(line) for line in text.splitlines())


def check_skill_content(raw: bytes, profile: Profile) -> None:
    """Validate the complete skill against the destination's text-only policy.

    Preview opt-in qualifies discovery only, never executable host extensions.
    Inspect raw text, including code fences: Markdown is not an execution boundary
    for the host's shell-substitution preprocessing. An inline substitution opens
    on one line: a "!" that ends a line is not joined to a later backtick. The
    host runs ```! anywhere in the text as a multi-line substitution, so any
    ```! is refused, even in prose that only shows the syntax; a fence line
    with "!" in its info string (including ~~~!, which the host does not run)
    is refused as a second layer.
    """
    check_skill_frontmatter(raw)
    text = raw.decode("utf-8")
    if profile.id == "claude-code" and (
        _SHELL_SUBST.search(text)
        or _SHELL_FENCE_MARK in text
        or _has_shell_fence(text)
    ):
        raise InstallationError(
            "runtime_incompatible",
            "Dynamic shell substitutions require manual integration; the Claude Code profile is text-only.",
            7,
        )


def project_entrypoint(
    raw: bytes, source_paths: set[str], generation: str, skills_directory: str
) -> bytes:
    """Rewrite only simple inline Markdown links with known snapshot targets.

    Code, prose and JSON paths are never guessed. Ambiguous Markdown and literal
    relative-file references needing relocation fail with a manual-integration
    diagnostic rather than a verified-installation claim.
    """
    text = raw.decode("utf-8")
    if b"<!-- futureagi:context:" in raw:
        raise InstallationError(
            "runtime_incompatible",
            "Source instructions contain reserved ownership markers.",
            7,
        )
    relocated_paths = source_paths - {"AGENTS.md"}

    def reject_literal_references(content: str) -> None:
        # Do not parse commands or guess rewrites. Even a reference embedded in
        # prose/JSON must not silently bind to an unrelated project-local file.
        decoded = unquote(content)
        if any(path in decoded for path in relocated_paths):
            raise InstallationError(
                "runtime_incompatible",
                "A literal reference to relocated files requires manual integration.",
                7,
            )

    result: list[str] = []
    fence: str | None = None
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            fence = None if fence == marker else marker if fence is None else fence
            reject_literal_references(line)
            result.append(line)
            continue
        if fence is not None:
            # Relocating a literal path in executable examples would change semantics.
            reject_literal_references(line)
            result.append(line)
            continue
        if re.search(r"^\s*\[[^\]]+\]:", line) or "<a " in line or "<img " in line:
            raise InstallationError(
                "runtime_incompatible",
                "Reference/HTML links are not qualified for relocation.",
                7,
            )
        pieces = re.split(r"(`+[^`]*`+)", line)
        for index, piece in enumerate(pieces):
            if piece.startswith("`"):
                reject_literal_references(piece)
                continue

            def rewrite(match: re.Match[str]) -> str:
                target = match[2]
                parsed = urlsplit(target)
                if parsed.scheme or parsed.netloc or target.startswith("#"):
                    return match[0]
                path = unquote(parsed.path)
                if path.startswith("./"):
                    path = path[2:]
                validate_path(path, source=True)
                if path not in source_paths or parsed.query:
                    raise InstallationError(
                        "runtime_incompatible",
                        "A relative instruction link has no unambiguous snapshot target.",
                        7,
                    )
                destination = (
                    skills_directory + "/" + path[len("skills/") :]
                    if path.startswith("skills/")
                    else generation + "/" + path
                )
                destination = quote(destination, safe="/")
                if parsed.fragment:
                    destination += "#" + parsed.fragment
                return f"{match[1]}({destination})"

            # Titles, whitespace and nested parentheses are deliberately unsupported.
            simple = re.compile(r"(!?\[[^\]\n]*\])\(([^\s()]+)\)")
            if re.search(r"\]\(", simple.sub("", piece)):
                raise InstallationError(
                    "runtime_incompatible",
                    "Complex Markdown links require manual integration.",
                    7,
                )
            reject_literal_references(simple.sub("", piece))
            pieces[index] = simple.sub(rewrite, piece)
        result.append("".join(pieces))
    return "".join(result).encode("utf-8")
