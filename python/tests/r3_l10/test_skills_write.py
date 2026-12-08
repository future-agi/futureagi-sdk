"""Skill writes at the real shared HTTP transport boundary: refusals, bodies, retries."""

import copy
import enum
import json

import httpx
import pytest
from fi.platform import (
    APIConnectionError,
    APIError,
    ApiKeyAuth,
    AsyncClient,
    Client,
    ConflictError,
    ContextAuth,
    FutureAGIError,
    InternalServerError,
    PermissionDeniedError,
    RateLimitError,
    ResponseValidationError,
)
from fi.skills import (
    AsyncSkillsClient,
    PartialLabelUpdateError,
    ProtectedLabelError,
    SkillMismatchError,
    SkillNotFoundError,
    SkillsClient,
    StaleReleaseRevisionError,
)
from fi.skills._write import _frontmatter_name

SKILL_ID = "11111111-1111-4111-8111-111111111111"
OTHER_ID = "22222222-2222-4222-8222-222222222222"
EVIDENCE = "33333333-3333-4333-8333-333333333333"
OLD_DIGEST = "sha256:" + "a" * 64
NEW_DIGEST = "sha256:" + "b" * 64
LIST = "/model-hub/skills/"
PUBLISH = "/model-hub/skills/publish/"
MOVED = "https://fixture.invalid/model-hub/skills/moved/"  # same origin as the client
MARKER = "Synthetic-Marker-7f3a"
BAD_RETURNED_NAME = "push skill name is not a valid skill name"
OWN_AUTH = "A skill write cannot use an HTTP client with its own authentication."
DEFAULT_IDEMPOTENCY_KEY = (
    "A default Idempotency-Key header cannot be used with skill writes, which are sent once."
)
TOO_LARGE = "SKILL.md frontmatter is larger than 64 KiB"
UNREADABLE = (
    "SKILL.md must start with a '---' frontmatter block that has exactly one top-level"
    " 'name' key equal to the skill name"
)
GET_LIST = ("GET", LIST)
POST_PUBLISH = ("POST", PUBLISH)
ASYNC = pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
POINTER = (
    "Protected labels move through a release request: open Skills"
    " \N{SINGLE RIGHT-POINTING ANGLE QUOTATION MARK} Reviews in the app."
)
DEFAULT_LABELS = {"production": 2, "staging": 2}


def put(label, skill_id=SKILL_ID):
    return ("PUT", f"{LIST}{skill_id}/labels/{label}/")


def skill(
    name="refund",
    *,
    skill_id=SKILL_ID,
    revision=4,
    protected=("production",),
    labels=None,
    latest=2,
):
    """The default skill: production protected, production and staging at 2, latest 2, revision 4."""
    return {
        "id": skill_id,
        "name": name,
        "description": "Use when refunding an order.",
        "tags": [],
        "release_revision": revision,
        "protected_label_names": list(protected),
        "labels": [
            {"name": label, "version": version}
            for label, version in (DEFAULT_LABELS if labels is None else labels).items()
        ],
        "latest_version": latest,
        "created_at": "2026-11-01T00:00:00Z",
        "updated_at": "2026-11-01T00:00:00Z",
    }


def pushed(number=3, *, unchanged=False, digest=NEW_DIGEST, revision=5, **state):
    """The default push result: version 3 (digest b...) created at revision 5."""
    summary = skill(revision=revision, **{"latest": number, **state})
    return {
        "release_revision": revision,
        "unchanged": unchanged,
        "evidence": None,
        "version": {"number": number, "digest": digest},
        "skill": summary,
    }


def files(name="refund"):
    return [
        {
            "path": "SKILL.md",
            "content": f"---\nname: {name}\ndescription: Use when refunding.\n---\nSteps.\n",
        }
    ]


def ok(result):
    return httpx.Response(200, json={"status": True, "result": result})


def refusal(status):
    """A scripted reply that builds a fresh error response for each request."""

    def answer(request):
        return httpx.Response(status, json={"status": False, "code": "synthetic_refusal"})

    return answer


def moved(status):
    """A scripted redirect to a same-origin target that the writes must never request."""

    def answer(request):
        return httpx.Response(status, headers={"location": MOVED})

    return answer


def envelope(status, result):
    """A 200 envelope with the given `status` around a readable result."""

    def answer(request):
        return httpx.Response(200, json={"status": status, "result": result})

    return answer


def literal(text, status=200):
    """A JSON body sent exactly as written (so 5.0 stays 5.0 on the wire)."""

    def answer(request):
        return httpx.Response(status, content=text.encode(), headers={"content-type": "application/json"})

    return answer


def timeout(request):
    raise httpx.ReadTimeout("synthetic timeout", request=request)


def not_json(request):
    return httpx.Response(200, content=b"<html>synthetic</html>", headers={"content-type": "text/html"})


def reply(value, request):
    if callable(value):
        return value(request)
    if isinstance(value, httpx.Response):
        return value
    return ok(value)


class Server:
    """Records every request. Label writes answer with the next revision unless scripted."""

    def __init__(self, pages=None, push=None, puts=None, listing=None):
        self.requests = []
        self.pages = [list(page) for page in (pages if pages is not None else [[skill()]])]
        self.listing = listing
        self.push = list(push) if push is not None else [pushed()]
        self.puts = {label: list(replies) for label, replies in (puts or {}).items()}

    def handle(self, request):
        self.requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == LIST:
            page = int(request.url.params["page"])
            if self.listing is not None:
                return reply(self.listing[page - 1], request)
            return ok({"results": self.pages[page - 1], "total_pages": len(self.pages), "page": page})
        if request.method == "POST" and path == PUBLISH:
            return reply(self.push.pop(0), request)
        if request.method == "PUT" and "/labels/" in path:
            label = path.rstrip("/").rsplit("/", 1)[1]
            if self.puts.get(label):
                return reply(self.puts[label].pop(0), request)
            body = json.loads(request.content)
            return ok(
                {
                    "name": label,
                    "version": body["version"],
                    "version_id": "44444444-4444-4444-8444-444444444444",
                    "updated_at": "2026-11-02T00:00:00Z",
                    "release_revision": body["expected_release_revision"] + 1,
                }
            )
        raise AssertionError(f"unexpected request {request.method} {path}")

    def calls(self):
        return [(request.method, request.url.path) for request in self.requests]

    def bodies(self, method):
        return [json.loads(r.content) for r in self.requests if r.method == method]


def platform(server, asynchronous, *, retries=2, auth=None, params=None):
    # Client-level retries stay on, so every "exactly one request" assertion proves the
    # per-call override on writes rather than the client's setting.
    cls = AsyncClient if asynchronous else Client
    http = httpx.AsyncClient if asynchronous else httpx.Client
    return cls(
        auth=auth or ApiKeyAuth("synthetic-key", "synthetic-secret"),
        base_url="https://fixture.invalid",
        http_client=http(params=params, transport=httpx.MockTransport(server.handle)),
        max_retries=retries,
    )


async def run(client, asynchronous, method, *args, **kwargs):
    if asynchronous:
        async with client:
            return await getattr(AsyncSkillsClient(client), method)(*args, **kwargs)
    with client:
        return getattr(SkillsClient(client), method)(*args, **kwargs)


async def call(asynchronous, server, method, *args, retries=2, auth=None, **kwargs):
    client = platform(server, asynchronous, retries=retries, auth=auth)
    return await run(client, asynchronous, method, *args, **kwargs)


_DROP = object()


def edit(*path, value=_DROP):
    """A function returning a deep copy of a JSON object with `path` set to `value`, or
    removed when no value is given."""

    def apply(data):
        data = copy.deepcopy(data)
        target = data
        for key in path[:-1]:
            target = target[key]
        if value is _DROP:
            del target[path[-1]]
        else:
            target[path[-1]] = value
        return data

    return apply


class Text(str):
    """A str subclass: refused wherever a plain str is required."""


class Label(str, enum.Enum):
    CANARY = "canary"


SET = {"version": 3, "labels": ["canary"]}
BAD_INPUT = [
    pytest.param("set_labels", ("refund",), {"version": 3, "labels": ["Staging"]}, id="label-case"),
    pytest.param("set_labels", ("refund",), {"version": 3, "labels": ["latest"]}, id="label-latest"),
    pytest.param("set_labels", ("refund",), {"version": 3, "labels": ["a", "a"]}, id="label-duplicate"),
    pytest.param(
        "set_labels", ("refund",), {"version": 3, "labels": [f"l{i}" for i in range(21)]}, id="labels-21"
    ),
    pytest.param("set_labels", ("refund",), {"version": 3, "labels": []}, id="labels-empty"),
    pytest.param("set_labels", ("refund",), {"version": 3, "labels": "staging"}, id="labels-string"),
    pytest.param("set_labels", ("refund",), {"version": 0, "labels": ["canary"]}, id="version-0"),
    pytest.param("set_labels", ("refund",), {"version": True, "labels": ["canary"]}, id="version-bool"),
    pytest.param("set_labels", ("refund",), {"version": "3", "labels": ["canary"]}, id="version-string"),
    pytest.param("set_labels", ("refund",), {"version": 2**53, "labels": ["canary"]}, id="version-too-large"),
    pytest.param("set_labels", ("refund",), {**SET, "expected_digest": "sha256:abc"}, id="digest"),
    pytest.param("set_labels", ("refund",), {**SET, "expected_release_revision": -1}, id="revision-negative"),
    pytest.param("set_labels", ("refund",), {**SET, "expected_release_revision": True}, id="revision-bool"),
    pytest.param(
        "set_labels", ("refund",), {**SET, "expected_release_revision": 2**53}, id="revision-too-large"
    ),
    pytest.param("set_labels", ("refund",), {**SET, "note": "x" * 501}, id="label-note-long"),
    pytest.param("set_labels", ("refund",), {**SET, "note": None}, id="label-note-none"),
    pytest.param("set_labels", ("refund",), {**SET, "evidence_run_id": "run-1"}, id="evidence"),
    pytest.param(
        "set_labels", ("refund",), {**SET, "evidence_run_id": "{" + EVIDENCE + "}"}, id="evidence-braces"
    ),
    pytest.param(
        "set_labels", ("refund",), {**SET, "evidence_run_id": "urn:uuid:" + EVIDENCE}, id="evidence-urn"
    ),
    pytest.param(
        "set_labels",
        ("refund",),
        {**SET, "evidence_run_id": EVIDENCE.replace("-", "")},
        id="evidence-unhyphenated",
    ),
    pytest.param("set_labels", ("a:b",), SET, id="name-syntax"),
    pytest.param("set_labels", ("r" * 65,), SET, id="name-long"),
    pytest.param("create_version", ([],), {}, id="files-empty"),
    pytest.param("create_version", ([{"path": "SKILL.md"}],), {}, id="file-no-content"),
    pytest.param(
        "create_version", ([{"path": "SKILL.md", "content": "x", "mode": "644"}],), {}, id="file-extra-key"
    ),
    pytest.param("create_version", ([{"path": "", "content": "x"}],), {}, id="file-path-empty"),
    pytest.param("create_version", (files() + files(),), {}, id="file-path-repeated"),
    pytest.param("create_version", (files(),), {"note": "x" * 2001}, id="note-long"),
    pytest.param("create_version", (files(),), {"note": None}, id="note-none"),
    pytest.param("create_version", (files(),), {"tags": ["Bad Tag"]}, id="tag"),
    pytest.param("create_version", (files(),), {"tags": [f"t{i}" for i in range(21)]}, id="tags-21"),
    pytest.param("create_version", (files(),), {"tags": "billing"}, id="tags-string"),
    pytest.param("create_version", (files(),), {"acknowledge_warnings": "yes"}, id="acknowledge"),
    pytest.param("create_version", (files(),), {"acknowledge_warnings": None}, id="acknowledge-none"),
    pytest.param("publish", ("refund", files()), {"labels": []}, id="publish-no-labels"),
    pytest.param("publish", ("refund", files("other")), {"labels": ["canary"]}, id="publish-other-name"),
    pytest.param(
        "publish",
        ("refund", [{"path": "SKILL.md", "content": "---\nname: refund\nname: other\n---\n"}]),
        {"labels": ["canary"]},
        id="publish-repeated-name-key",
    ),
    pytest.param(
        "publish",
        ("refund", [{"path": "SKILL.md", "content": "name: refund\n"}]),
        {"labels": ["canary"]},
        id="publish-no-frontmatter",
    ),
    pytest.param(
        "publish",
        ("refund", [{"path": "README.md", "content": "x"}]),
        {"labels": ["canary"]},
        id="publish-no-skill-md",
    ),
    pytest.param(
        "publish", ("refund", files()), {"labels": ["canary"], "label_note": "x" * 501}, id="publish-label-note"
    ),
    pytest.param(
        "publish", ("refund", files()), {"labels": ["canary"], "label_note": None}, id="publish-label-note-none"
    ),
    pytest.param(
        "publish", ("refund", files()), {"labels": ["canary"], "evidence_run_id": "run-1"}, id="publish-evidence"
    ),
    # Exact built-in strings only: a subclass or a str-valued Enum is refused.
    pytest.param("set_labels", (Text("refund"),), SET, id="name-str-subclass"),
    pytest.param("set_labels", ("refund",), {"version": 3, "labels": [Text("canary")]}, id="label-str-subclass"),
    pytest.param("set_labels", ("refund",), {"version": 3, "labels": [Label.CANARY]}, id="label-enum"),
    pytest.param("set_labels", ("refund",), {**SET, "note": Text("x")}, id="label-note-str-subclass"),
    pytest.param(
        "set_labels", ("refund",), {**SET, "expected_digest": Text(OLD_DIGEST)}, id="digest-str-subclass"
    ),
    pytest.param(
        "set_labels", ("refund",), {**SET, "evidence_run_id": Text(EVIDENCE)}, id="evidence-str-subclass"
    ),
    pytest.param("create_version", (files(),), {"tags": [Text("billing")]}, id="tag-str-subclass"),
    pytest.param("create_version", (files(),), {"note": Text("x")}, id="note-str-subclass"),
    pytest.param(
        "create_version",
        ([{"path": Text("SKILL.md"), "content": files()[0]["content"]}],),
        {},
        id="file-path-str-subclass",
    ),
    pytest.param(
        "create_version",
        ([{"path": "SKILL.md", "content": Text(files()[0]["content"])}],),
        {},
        id="file-content-str-subclass",
    ),
    pytest.param(
        "publish",
        ("refund", [{"path": "SKILL.md", "content": "---\nname : refund\n---\n"}]),
        {"labels": ["canary"]},
        id="publish-name-key-space-before-colon",
    ),
    pytest.param(
        "publish",
        ("refund", [{"path": "SKILL.md", "content": "---\nname:\N{NO-BREAK SPACE}refund\n---\n"}]),
        {"labels": ["canary"]},
        id="publish-name-value-nbsp",
    ),
    pytest.param(
        "publish",
        (
            "refund",
            [
                {
                    "path": "SKILL.md",
                    "content": '---\ndescription:\n  "x\nname: refund\nother: y"\n---\n',
                }
            ],
        ),
        {"labels": ["canary"]},
        id="publish-empty-inline-then-indented-multiline-quote",
    ),
]


@ASYNC
@pytest.mark.parametrize(("method", "args", "kwargs"), BAD_INPUT)
@pytest.mark.asyncio
async def test_local_validation_makes_no_request(asynchronous, method, args, kwargs):
    server = Server()
    with pytest.raises(ValueError):
        await call(asynchronous, server, method, *args, **kwargs)
    assert server.requests == []


# True: the frontmatter reads as naming exactly the skill "refund"; False: refused.
FRONTMATTER = [
    pytest.param("---\nname: refund\n---\n", True, id="plain"),
    pytest.param("---\r\nname: refund\r\ndescription: x\r\n---\r\nBody\r\n", True, id="crlf"),
    pytest.param("---\rname: refund\rdescription: x\r---\r", True, id="bare-cr"),
    pytest.param("\N{ZERO WIDTH NO-BREAK SPACE}---\nname: refund\n---\n", True, id="bom"),
    pytest.param("---\nname: 'refund'  # the skill\n---\n", True, id="single-quoted"),
    pytest.param('---\nname: "refund"\n---\n', True, id="double-quoted"),
    pytest.param("---\nname: refund # comment\n---\n", True, id="comment"),
    pytest.param('---\n"name": refund\n---\n', True, id="quoted-key"),
    pytest.param("--- \nname: refund\n---\t\n", True, id="fence-trailing-space"),
    pytest.param("---\nname: refund\n\ndescription: x\n---\n", True, id="blank-line-then-key"),
    pytest.param("---\nname: refund\n# note\ndescription: x\n---\n", True, id="comment-line-then-key"),
    pytest.param("---\ndescription: |\n  name: other\nname: refund\n---\n", True, id="block-scalar-other-key"),
    pytest.param("---\nname: refund\nname: other\n---\n", False, id="repeated-key"),
    pytest.param("---\r\nname: refund\r\nname: other\r\n---\r\n", False, id="repeated-key-crlf"),
    pytest.param("---\nname: refund\rname: other\n---\n", False, id="repeated-key-bare-cr"),
    pytest.param('---\nname: refund\n"name": other\n---\n', False, id="repeated-quoted-key"),
    pytest.param("---\nname: refund\n'name': other\n---\n", False, id="repeated-single-quoted-key"),
    pytest.param("---\nmeta:\n  name: refund\n---\n", False, id="nested-only"),
    pytest.param("---\ndescription: x\n---\n", False, id="no-name-key"),
    pytest.param("---\nname:refund\n---\n", False, id="no-space"),
    pytest.param("---\nname:\n---\n", False, id="empty"),
    pytest.param("---\n{name: refund}\n---\n", False, id="flow-mapping"),
    pytest.param('---\nname: "refund\n---\n', False, id="unclosed-quote"),
    pytest.param('---\nname: refund\ndescription: "x\n  y"\n---\n', False, id="quoted-value-spanning-lines"),
    # A value on the line below its key (indented, or a column-0 '- ' item) that starts
    # with a tag or an anchor, or opens a quoted scalar or a flow collection that line
    # does not close, may run on over later lines: refused.
    pytest.param(
        '---\nname: refund\ndescription:\n  "abc\n  def"\n---\n',
        False,
        id="empty-inline-then-indented-multiline-quote",
    ),
    pytest.param(
        "---\nname: refund\ndescription:\n  'abc\n  def'\n---\n",
        False,
        id="empty-inline-then-indented-single-quote",
    ),
    pytest.param(
        "---\nname: refund\ndescription:\n  [a,\n  b]\n---\n",
        False,
        id="empty-inline-then-indented-flow",
    ),
    pytest.param(
        '---\ndescription:\n- "x\nname: refund\nother: y"\n---\n',
        False,
        id="empty-inline-then-item-multiline-quote",
    ),
    pytest.param(
        '---\nname: refund\ndescription:\n  !!str "abc\n  def"\n---\n',
        False,
        id="empty-inline-then-indented-tagged-quote",
    ),
    pytest.param(
        '---\nname: refund\ndescription:\n  &a "abc\n  def"\n---\n',
        False,
        id="empty-inline-then-indented-anchored-quote",
    ),
    # A quote or a bracket closed on that same line ends the value there.
    pytest.param(
        '---\nallowed-tools:\n  - "Read"\nname: refund\n---\n',
        True,
        id="empty-inline-then-closed-quoted-item",
    ),
    pytest.param(
        "---\ntags:\n  [a, b]\nname: refund\n---\n",
        True,
        id="empty-inline-then-closed-flow",
    ),
    pytest.param(
        '---\ndescription:\n  "One line."\nname: refund\n---\n',
        True,
        id="empty-inline-then-closed-quoted-value",
    ),
    pytest.param(
        '---\n  description: "x\nname: refund\n\n  y"\n  name: other\n---\n', False, id="mapping-not-at-column-0"
    ),
    pytest.param("---\n- name: refund\n---\n", False, id="sequence-root"),
    pytest.param("name: refund\n", False, id="no-frontmatter"),
    pytest.param("---\nname: refund\n", False, id="unclosed-frontmatter"),
    pytest.param("\n---\nname: refund\n---\n", False, id="leading-blank-line"),
    pytest.param("---\nname: refund\n  other\n---\n", False, id="name-continued"),
    pytest.param("---\nname: refund\n\n  other\n---\n", False, id="name-continued-after-blank"),
    pytest.param("---\nname: refund\n# note\n  other\n---\n", False, id="name-continued-after-comment"),
    pytest.param("---\nname: refund\n# note\N{LINE SEPARATOR}name: other\n---\n", False, id="line-separator"),
    pytest.param(
        "---\nname: refund\n# note\N{PARAGRAPH SEPARATOR}name: other\n---\n", False, id="paragraph-separator"
    ),
    pytest.param("---\nname: refund\n# note\x85name: other\n---\n", False, id="next-line"),
    pytest.param("---\nname: refund\n# note\x0bname: other\n---\n", False, id="vertical-tab"),
    pytest.param("---\nname: refund\n# note\x0cname: other\n---\n", False, id="form-feed"),
    pytest.param("---\nname: refund\n# note\x1cname: other\n---\n", False, id="file-separator"),
    pytest.param("---\nname: refund\n# note\x1dname: other\n---\n", False, id="group-separator"),
    pytest.param("---\nname: refund\n# note\x1ename: other\n---\n", False, id="record-separator"),
    pytest.param("---\nname\x1f: other\nname: refund\n---\n", False, id="unit-separator-in-key"),
    pytest.param('---\n"name":refund\n---\n', False, id="quoted-key-no-space-after-colon"),
    pytest.param("---\ndescription #x: y\nname: refund\n---\n", False, id="plain-key-with-comment-marker"),
    pytest.param("---\n? name\n: other\nname: refund\n---\n", False, id="explicit-key"),
    pytest.param("---\n!!str name: other\nname: refund\n---\n", False, id="tagged-key"),
    pytest.param("---\n&a name: other\nname: refund\n---\n", False, id="anchor-key"),
    pytest.param("---\n*a : other\nname: refund\n---\n", False, id="alias-key"),
    pytest.param("---\n[name]: other\nname: refund\n---\n", False, id="flow-sequence-key"),
    pytest.param('---\nname: refund\n"n\\x61me": other\n---\n', False, id="escaped-double-quoted-key"),
    pytest.param("---\nname: refund\n'n\\ame': other\n---\n", False, id="backslash-single-quoted-key"),
    # The key is never trimmed: only exactly name, "name" or 'name' is the name key.
    pytest.param('---\n" name": refund\n---\n', False, id="key-leading-space-quoted"),
    pytest.param('---\n"name ": refund\n---\n', False, id="key-trailing-space-quoted"),
    pytest.param("---\nname\xa0: refund\n---\n", False, id="key-space-before-colon"),
    # The colon follows name, "name" or 'name' immediately; only space and tab are YAML
    # separation, and any whitespace padding the name key or value is refused.
    pytest.param("---\nname : refund\n---\n", False, id="ascii-space-before-colon"),
    pytest.param("---\nname\t: refund\n---\n", False, id="tab-before-colon"),
    pytest.param("---\nname\xa0: other\nname: refund\n---\n", False, id="nbsp-before-colon"),
    pytest.param('---\n"name" : refund\n---\n', False, id="quoted-key-space-before-colon"),
    pytest.param("---\n'name'\t: refund\n---\n", False, id="single-quoted-key-tab-before-colon"),
    pytest.param("---\n\xa0name: other\nname: refund\n---\n", False, id="nbsp-before-key"),
    pytest.param("---\nname: refund\xa0\n---\n", False, id="value-trailing-nbsp"),
    pytest.param("---\nname: \xa0refund\n---\n", False, id="value-leading-nbsp"),
    pytest.param('---\nname: "refund"\xa0# x\n---\n', False, id="quoted-value-nbsp-before-comment"),
    pytest.param("---\ndescription : x\nname: refund\n---\n", True, id="other-key-space-before-colon"),
    pytest.param("---\nname: null\n---\n", False, id="name-null"),
    pytest.param("---\nname: ~\n---\n", False, id="name-tilde"),
    pytest.param("---\nname: true\n---\n", False, id="name-bool"),
    pytest.param("---\nname: yes\n---\n", False, id="name-yes"),
    pytest.param("---\nname: 123\n---\n", False, id="name-number"),
    pytest.param("---\nname: 0x1f\n---\n", False, id="name-hex"),
    pytest.param("---\nname: 1e3\n---\n", False, id="name-exponent"),
    pytest.param("---\nname: 1e-3\n---\n", False, id="name-negative-exponent"),
    pytest.param("---\nname: 0o17\n---\n", False, id="name-octal"),
    pytest.param("---\nname: 0b101\n---\n", False, id="name-binary"),
    pytest.param("---\nname: 0xface\n---\n", False, id="name-hex-letters"),
    pytest.param("---\nname: 09\n---\n", False, id="name-leading-zero"),
    # Only a complete non-string scalar is refused: these are plain names.
    pytest.param("---\nname: 0xford\n---\n", "0xford", id="name-0xford"),
    pytest.param("---\nname: 123-456\n---\n", "123-456", id="name-123-456"),
    pytest.param('---\nname: "null"\n---\n', "null", id="name-quoted-null"),
    pytest.param("---\nname: Refund\n---\n", False, id="name-uppercase"),
    pytest.param("---\nname: " + "r" * 65 + "\n---\n", False, id="name-long"),
    # A long run of spaces is read in one pass (and the value is not a name).
    pytest.param("---\nname: a" + " " * 60000 + "b\n---\n", False, id="long-space-run"),
    # The block (opening through closing fence, LF-joined) is at most 65536 UTF-8 bytes.
    pytest.param("---\nname: refund\ndescription: " + "x" * 65502 + "\n---\n", True, id="frontmatter-64-kib"),
    pytest.param(
        "---\nname: refund\ndescription: " + "x" * 65503 + "\n---\n", False, id="frontmatter-over-64-kib"
    ),
    pytest.param(
        "---\nname: refund\ndescription: " + "\N{LATIN SMALL LETTER E WITH ACUTE}" * 32751 + "\n---\n",
        True,
        id="frontmatter-64-kib-utf8",
    ),
    pytest.param(
        "---\nname: refund\ndescription: " + "\N{LATIN SMALL LETTER E WITH ACUTE}" * 32752 + "\n---\n",
        False,
        id="frontmatter-over-64-kib-utf8",
    ),
    # Only the block counts: a short header before a large body is accepted.
    pytest.param("---\nname: refund\n---\n" + "x" * (4 * 1024 * 1024), True, id="short-header-large-body"),
    # The fence is checked first: a long first line that is not a fence is no frontmatter.
    pytest.param("x" * 70000, False, id="no-frontmatter-long-first-line"),
    # A list is the whole file set rather than the SKILL.md content.
    pytest.param(
        [{"path": "SKILL.md", "content": "---\nname: refund\n---\n"}] * 2, False, id="two-skill-md"
    ),
]


@pytest.mark.parametrize(("content", "accepted"), FRONTMATTER)
def test_frontmatter_name_fails_closed(content, accepted):
    # accepted: True reads as "refund", a string reads as that name, False is refused.
    given = content if isinstance(content, list) else [{"path": "SKILL.md", "content": content}]
    if accepted:
        assert _frontmatter_name(given) == ("refund" if accepted is True else accepted)
    else:
        with pytest.raises(ValueError):
            _frontmatter_name(given)


def test_frontmatter_over_64_kib_says_so():
    content = "---\nname: refund\ndescription: " + "x" * 65503 + "\n---\n"
    with pytest.raises(ValueError) as info:
        _frontmatter_name([{"path": "SKILL.md", "content": content}])
    assert str(info.value) == TOO_LARGE


def test_unterminated_frontmatter_over_64_kib_says_so():
    # Reading stops at the limit: without a closing fence the block is still too large,
    # not merely unterminated.
    content = "---\nname: refund\n" + "x\n" * (2 * 1024 * 1024)
    with pytest.raises(ValueError) as info:
        _frontmatter_name([{"path": "SKILL.md", "content": content}])
    assert str(info.value) == TOO_LARGE


def test_no_frontmatter_long_first_line_says_so():
    # A file with no frontmatter is unreadable, however long its first line is.
    with pytest.raises(ValueError) as info:
        _frontmatter_name([{"path": "SKILL.md", "content": "x" * 70000}])
    assert str(info.value) == UNREADABLE


@ASYNC
@pytest.mark.asyncio
async def test_create_version_pushes_without_labels(asynchronous):
    server = Server()
    result = await call(asynchronous, server, "create_version", files())
    assert server.calls() == [POST_PUBLISH]
    (body,) = server.bodies("POST")
    assert body == {"files": files(), "note": "", "labels": [], "acknowledge_warnings": False}
    assert list(body) == ["files", "note", "labels", "acknowledge_warnings"]
    headers = server.requests[0].headers
    assert headers["x-api-key"] == "synthetic-key" and "idempotency-key" not in headers
    assert (
        result.skill_id,
        result.name,
        result.number,
        result.digest,
        result.unchanged,
        result.release_revision,
    ) == (SKILL_ID, "refund", 3, NEW_DIGEST, False, 5)


@ASYNC
@pytest.mark.asyncio
async def test_create_version_sends_optional_fields_in_order(asynchronous):
    server = Server()
    await call(
        asynchronous,
        server,
        "create_version",
        files(),
        note="synthetic",
        tags=["billing"],
        acknowledge_warnings=True,
        expected_digest=OLD_DIGEST,
        evidence_run_id=EVIDENCE,
    )
    (body,) = server.bodies("POST")
    assert body == {
        "files": files(),
        "note": "synthetic",
        "labels": [],
        "acknowledge_warnings": True,
        "tags": ["billing"],
        "expected_digest": OLD_DIGEST,
        "evidence_run_id": EVIDENCE,
    }
    assert list(body) == [
        "files",
        "note",
        "labels",
        "acknowledge_warnings",
        "tags",
        "expected_digest",
        "evidence_run_id",
    ]


@ASYNC
@pytest.mark.asyncio
async def test_create_version_checks_only_the_push_fields(asynchronous):
    result = edit("skill", "labels", value=None)(edit("skill", "protected_label_names", value=None)(pushed()))
    server = Server(push=[result])
    version = await call(asynchronous, server, "create_version", files())
    assert version.number == 3 and version.skill_id == SKILL_ID
    assert server.calls() == [POST_PUBLISH]


MALFORMED_PUSH = [
    pytest.param(lambda result: ["not", "an", "object"], id="not-object"),
    pytest.param(edit("release_revision"), id="revision-missing"),
    pytest.param(edit("release_revision", value="5"), id="revision-string"),
    pytest.param(edit("release_revision", value=True), id="revision-bool"),
    pytest.param(edit("release_revision", value=-1), id="revision-negative"),
    pytest.param(edit("unchanged"), id="unchanged-missing"),
    pytest.param(edit("unchanged", value="false"), id="unchanged-string"),
    pytest.param(edit("version"), id="version-missing"),
    pytest.param(edit("version", "number", value="3"), id="number-string"),
    pytest.param(edit("version", "number", value=True), id="number-bool"),
    pytest.param(edit("version", "number", value=0), id="number-zero"),
    pytest.param(edit("version", "digest"), id="digest-missing"),
    pytest.param(edit("version", "digest", value="sha256:xyz"), id="digest-malformed"),
    pytest.param(edit("skill"), id="skill-missing"),
    pytest.param(edit("skill", "id"), id="skill-id-missing"),
    pytest.param(edit("skill", "id", value="not-a-uuid"), id="skill-id-not-uuid"),
    pytest.param(edit("skill", "id", value="../" + SKILL_ID), id="skill-id-path"),
    pytest.param(edit("skill", "name", value=""), id="skill-name-empty"),
    pytest.param(edit("skill", "name", value="refund\n" + MARKER), id="skill-name-malformed"),
    pytest.param(edit("release_revision", value=5.5), id="revision-fraction"),
    pytest.param(edit("version", "number", value=2**53), id="number-unsafe"),
    pytest.param(lambda result: envelope(False, result), id="failure-envelope"),
    pytest.param(lambda result: envelope("true", result), id="status-string"),
]


@ASYNC
@pytest.mark.parametrize("mutate", MALFORMED_PUSH)
@pytest.mark.asyncio
async def test_malformed_push_result_fails_closed(asynchronous, mutate):
    server = Server(push=[mutate(pushed())])
    with pytest.raises(ResponseValidationError) as info:
        await call(asynchronous, server, "create_version", files())
    assert info.value.data is None
    assert server.calls() == [POST_PUBLISH]


@ASYNC
@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(edit("skill", "protected_label_names"), id="protected-missing"),
        pytest.param(edit("skill", "labels", value=None), id="labels-null"),
        pytest.param(edit("skill", "latest_version", value="3"), id="latest-string"),
        # An otherwise valid push result under a status of 1, not true.
        pytest.param(lambda result: envelope(1, result), id="status-one"),
    ],
)
@pytest.mark.asyncio
async def test_publish_checks_the_pushed_skill_state(asynchronous, mutate):
    server = Server(push=[mutate(pushed())])
    with pytest.raises(ResponseValidationError) as info:
        await call(asynchronous, server, "publish", "refund", files(), labels=["canary"])
    assert info.value.data is None
    assert server.calls() == [GET_LIST, POST_PUBLISH]


@ASYNC
@pytest.mark.parametrize(
    "name",
    [
        pytest.param("refund\n" + MARKER, id="multiline-marker"),
        pytest.param(MARKER, id="uppercase-marker"),
        pytest.param("r" * 65, id="too-long"),
    ],
)
@pytest.mark.asyncio
async def test_publish_refuses_a_malformed_pushed_skill_name(asynchronous, name):
    # Checked before SkillMismatchError could quote it: no name text in the message.
    server = Server(push=[pushed(name=name)])
    with pytest.raises(ResponseValidationError) as info:
        await call(asynchronous, server, "publish", "refund", files(), labels=["canary"])
    message = str(info.value)
    assert message.endswith(BAD_RETURNED_NAME)
    assert MARKER not in message and name not in message
    assert info.value.data is None
    assert server.calls() == [GET_LIST, POST_PUBLISH]


@ASYNC
@pytest.mark.parametrize(
    ("method", "answer", "error", "expected"),
    [
        pytest.param(
            "create_version", refusal(429), RateLimitError, [POST_PUBLISH], id="create-version-post-429"
        ),
        pytest.param(
            "publish", refusal(429), RateLimitError, [GET_LIST, POST_PUBLISH], id="publish-post-429"
        ),
        pytest.param(
            "set_labels", refusal(503), InternalServerError, [GET_LIST, put("canary")], id="set-labels-put-503"
        ),
        pytest.param(
            "set_labels", refusal(429), RateLimitError, [GET_LIST, put("canary")], id="set-labels-put-429"
        ),
        pytest.param(
            "set_labels", timeout, APIConnectionError, [GET_LIST, put("canary")], id="set-labels-put-timeout"
        ),
        pytest.param(
            "publish",
            refusal(503),
            InternalServerError,
            [GET_LIST, POST_PUBLISH, put("canary")],
            id="publish-put-503",
        ),
    ],
)
@pytest.mark.asyncio
async def test_writes_are_sent_once_with_client_retries_on(asynchronous, method, answer, error, expected):
    replies = [answer] * 3
    if expected[-1] == POST_PUBLISH:
        server = Server(push=replies)
    else:
        server = Server(puts={"canary": replies})
    if method == "create_version":
        args, kwargs = (files(),), {}
    elif method == "publish":
        args, kwargs = ("refund", files()), {"labels": ["canary"]}
    else:
        args, kwargs = ("refund",), SET
    with pytest.raises(error):
        await call(asynchronous, server, method, *args, retries=2, **kwargs)
    assert server.calls() == expected


@ASYNC
@pytest.mark.parametrize(
    ("method", "server", "status", "expected"),
    [
        pytest.param("create_version", lambda: Server(push=[moved(307)]), 307, [POST_PUBLISH], id="create-version-post-307"),
        pytest.param("create_version", lambda: Server(push=[moved(308)]), 308, [POST_PUBLISH], id="create-version-post-308"),
        pytest.param("publish", lambda: Server(push=[moved(307)]), 307, [GET_LIST, POST_PUBLISH], id="publish-post-307"),
        pytest.param("publish", lambda: Server(push=[moved(308)]), 308, [GET_LIST, POST_PUBLISH], id="publish-post-308"),
        pytest.param("set_labels", lambda: Server(listing=[moved(307)]), 307, [GET_LIST], id="list-get-307"),
        pytest.param("set_labels", lambda: Server(puts={"canary": [moved(308)]}), 308, [GET_LIST, put("canary")], id="put-1-308"),
    ],
)
@pytest.mark.asyncio
async def test_write_path_redirects_are_not_followed(asynchronous, method, server, status, expected):
    # A same-origin Location is not followed either: the 3xx is the answer.
    server = server()
    if method == "create_version":
        args, kwargs = (files(),), {}
    elif method == "publish":
        args, kwargs = ("refund", files()), {"labels": ["canary"]}
    else:
        args, kwargs = ("refund",), SET
    with pytest.raises(APIError) as info:
        await call(asynchronous, server, method, *args, **kwargs)
    assert type(info.value) is APIError and info.value.status_code == status
    assert server.calls() == expected


@ASYNC
@pytest.mark.parametrize("method", ["create_version", "set_labels", "publish"])
@pytest.mark.asyncio
async def test_a_client_with_default_query_parameters_cannot_write(asynchronous, method):
    # httpx would add the default tag filter to the pre-read, hiding an existing skill.
    server = Server()
    client = platform(server, asynchronous, params={"tag": "billing"})
    args, kwargs = {
        "create_version": ((files(),), {}),
        "set_labels": (("refund",), SET),
        "publish": (("refund", files()), {"labels": ["canary"]}),
    }[method]
    with pytest.raises(TypeError) as info:
        await run(client, asynchronous, method, *args, **kwargs)
    assert str(info.value) == "skill writes need a client without default query parameters"
    assert server.requests == []


QUERY_CHANGED = (
    "A skill request no longer carried exactly its own query (such as after a default"
    " query parameter was added to the HTTP client); it was not sent."
)
SCOPE_CHANGED = (
    "The client's base URL, credentials or workspace changed during this skill call;"
    " it stopped before sending its next request."
)


def changing(client, change, answer):
    """A scripted reply that changes the shared client while its request is pending."""

    def handler(request):
        change(client)
        return reply(answer, request)

    return handler


def add_default_filter(client):
    client._transport._http.params = {"tag": "billing"}


@ASYNC
@pytest.mark.parametrize("when", ["retry", "next-page"])
@pytest.mark.asyncio
async def test_pre_read_sends_only_its_own_query(asynchronous, when):
    # A default filter added during backoff or after page 1 would hide the skill from
    # the next attempt or page: that request is not sent, and nothing is pushed.
    server = Server()
    client = platform(server, asynchronous)
    if when == "retry":

        def busy(request):
            return httpx.Response(503, headers={"retry-after": "0"})

        server.listing = [changing(client, add_default_filter, busy)]
    else:
        first = {
            "results": [skill("refund-v2", skill_id=OTHER_ID)],
            "total_pages": 2,
            "page": 1,
        }
        server.listing = [
            changing(client, add_default_filter, first),
            {"results": [skill()], "total_pages": 2, "page": 2},
        ]
    with pytest.raises(FutureAGIError) as info:
        await run(client, asynchronous, "publish", "refund", files(), labels=["canary"])
    assert type(info.value) is FutureAGIError and str(info.value) == QUERY_CHANGED
    assert server.calls() == [GET_LIST]


def other_workspace(client):
    client._transport.config.workspace_id = "synthetic-workspace-2"


def other_api_key(client):
    client._transport.config.auth = ApiKeyAuth("synthetic-key-2", "synthetic-secret-2")


def other_http_client_workspace(client):
    client._transport._http.headers["X-Workspace-Id"] = "synthetic-workspace-2"


def other_base_url(client):
    client._transport.config.base_url = "https://other.invalid"


SCOPE_CHANGES = [
    pytest.param(other_workspace, id="workspace"),
    pytest.param(other_api_key, id="api-key"),
    pytest.param(other_http_client_workspace, id="http-client-workspace"),
    pytest.param(other_base_url, id="base-url"),
]


@ASYNC
@pytest.mark.parametrize("change", SCOPE_CHANGES)
@pytest.mark.parametrize(
    ("method", "args", "kwargs", "step", "expected"),
    [
        pytest.param(
            "publish",
            ("refund", files()),
            {"labels": ["canary"]},
            "list",
            [GET_LIST],
            id="publish-list",
        ),
        pytest.param(
            "publish",
            ("refund", files()),
            {"labels": ["canary"]},
            "push",
            [GET_LIST, POST_PUBLISH],
            id="publish-push",
        ),
        pytest.param(
            "set_labels", ("refund",), SET, "list", [GET_LIST], id="set-labels-list"
        ),
        pytest.param(
            "set_labels",
            ("refund",),
            {"version": 3, "labels": ["staging", "canary"]},
            "put",
            [GET_LIST, put("staging")],
            id="set-labels-second-put",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_scope_change_mid_call_stops_before_the_next_request(
    asynchronous, change, method, args, kwargs, step, expected, monkeypatch
):
    # The client starts with no workspace, so a new workspace header is a change of scope.
    monkeypatch.delenv("FI_WORKSPACE_ID", raising=False)
    server = Server()
    client = platform(server, asynchronous)
    if step == "list":
        page = {"results": [skill()], "total_pages": 1, "page": 1}
        server.listing = [changing(client, change, page)]
    elif step == "push":
        server.push = [changing(client, change, pushed())]
    else:
        echo = {"name": "staging", "version": 3, "release_revision": 5}
        server.puts = {"staging": [changing(client, change, echo)]}
    if step == "put":
        # The second label write was stopped before it was sent: its outcome is known.
        with pytest.raises(PartialLabelUpdateError) as partial:
            await run(client, asynchronous, method, *args, **kwargs)
        error = partial.value
        assert (error.applied, error.failed_label, error.release_revision, error.outcome_unknown) == (
            ("staging",),
            "canary",
            5,
            False,
        )
        cause = error.__cause__
        assert type(cause) is FutureAGIError and str(cause) == SCOPE_CHANGED
    else:
        with pytest.raises(FutureAGIError) as info:
            await run(client, asynchronous, method, *args, **kwargs)
        assert type(info.value) is FutureAGIError and str(info.value) == SCOPE_CHANGED
    assert server.calls() == expected


@ASYNC
@pytest.mark.parametrize(
    ("method", "args", "kwargs"),
    [
        pytest.param(
            "create_version", (files(),), {"extra_body": {"labels": ["production"]}}, id="create-version-extra-body"
        ),
        pytest.param("set_labels", ("refund",), {**SET, "max_retries": 3}, id="set-labels-max-retries"),
        pytest.param(
            "publish", ("refund", files()), {"labels": ["canary"], "options": None}, id="publish-options"
        ),
        pytest.param(
            "publish", ("refund", files()), {"labels": ["canary"], "extra_query": {"page": 2}}, id="publish-extra-query"
        ),
    ],
)
@pytest.mark.asyncio
async def test_unsupported_keyword_arguments_raise_type_error(asynchronous, method, args, kwargs):
    server = Server()
    with pytest.raises(TypeError):
        await call(asynchronous, server, method, *args, **kwargs)
    assert server.requests == []


@ASYNC
@pytest.mark.asyncio
async def test_set_labels_chains_the_returned_revision(asynchronous):
    # PUT 1 answers 9, not 4 + 1: PUT 2 must send exactly 9, and the result carries PUT 2's 12.
    server = Server(
        puts={
            "staging": [{"name": "staging", "version": 3, "release_revision": 9}],
            "canary": [{"name": "canary", "version": 3, "release_revision": 12}],
        }
    )
    result = await call(asynchronous, server, "set_labels", "refund", version=3, labels=["staging", "canary"])
    assert [body["expected_release_revision"] for body in server.bodies("PUT")] == [4, 9]
    assert result.release_revision == 12
    assert server.calls() == [GET_LIST, put("staging"), put("canary")]
    # canary has no pointer yet: its expected_version goes on the wire as a literal null.
    canary_body = json.loads(server.requests[2].content)
    assert "expected_version" in canary_body and canary_body["expected_version"] is None


@ASYNC
@pytest.mark.asyncio
async def test_set_labels_chains_the_release_revision(asynchronous):
    server = Server()
    result = await call(
        asynchronous,
        server,
        "set_labels",
        "refund",
        version=3,
        labels=["staging", "canary"],
        expected_release_revision=4,
        expected_digest=OLD_DIGEST,
        note="ship it",
        evidence_run_id=EVIDENCE,
    )
    assert server.calls() == [GET_LIST, put("staging"), put("canary")]
    assert list(server.requests[0].url.params.items()) == [
        ("search", "refund"),
        ("sort", "name"),
        ("page_size", "100"),
        ("page", "1"),
    ]
    common = {"version": 3, "expected_digest": OLD_DIGEST, "note": "ship it", "evidence_run_id": EVIDENCE}
    bodies = server.bodies("PUT")
    assert bodies == [
        {**common, "expected_release_revision": 4, "expected_version": 2},
        # An unassigned label is sent with an explicit null: it must not exist yet.
        {**common, "expected_release_revision": 5, "expected_version": None},
    ]
    assert list(bodies[1]) == [
        "version",
        "expected_release_revision",
        "expected_version",
        "expected_digest",
        "note",
        "evidence_run_id",
    ]
    canary_body = json.loads(server.requests[2].content)
    assert "expected_version" in canary_body and canary_body["expected_version"] is None
    assert all("idempotency-key" not in r.headers for r in server.requests)
    assert (result.skill_id, result.version, result.applied, result.unchanged, result.release_revision) == (
        SKILL_ID,
        3,
        ("staging", "canary"),
        (),
        6,
    )


@ASYNC
@pytest.mark.asyncio
async def test_protected_label_is_refused_before_any_write(asynchronous):
    server = Server()
    with pytest.raises(ProtectedLabelError) as info:
        await call(asynchronous, server, "set_labels", "refund", version=3, labels=["canary", "production"])
    error = info.value
    assert (error.skill_id, error.labels, error.release_revision, error.version) == (
        SKILL_ID,
        ("production",),
        4,
        None,
    )
    assert str(error) == (
        "Label(s) 'production' are protected on this skill and can be moved only through a"
        " reviewed release request. No label was changed. " + POINTER
    )
    assert server.calls() == [GET_LIST]


@ASYNC
@pytest.mark.parametrize(
    ("protected", "label", "refused"),
    [
        pytest.param(("stable",), "stable", True, id="stable-refused"),
        pytest.param(("stable",), "production", False, id="stable-lets-production-through"),
        pytest.param(("production",), "production", True, id="production-refused"),
    ],
)
@pytest.mark.asyncio
async def test_protection_comes_from_the_skill_data(asynchronous, protected, label, refused):
    server = Server(pages=[[skill(protected=protected)]])
    if refused:
        with pytest.raises(ProtectedLabelError):
            await call(asynchronous, server, "set_labels", "refund", version=3, labels=[label])
        assert server.calls() == [GET_LIST]
    else:
        result = await call(asynchronous, server, "set_labels", "refund", version=3, labels=[label])
        assert result.applied == (label,)
        assert server.calls() == [GET_LIST, put(label)]


MALFORMED_STATE = [
    pytest.param(edit("protected_label_names", value=None), id="protected-null"),
    pytest.param(edit("protected_label_names"), id="protected-missing"),
    pytest.param(edit("protected_label_names", value=["production", None]), id="protected-holds-null"),
    pytest.param(edit("protected_label_names", value=["production", ""]), id="protected-holds-empty"),
    pytest.param(edit("labels", value=None), id="labels-null"),
    pytest.param(edit("labels"), id="labels-missing"),
    pytest.param(edit("labels", value=[None]), id="label-null"),
    pytest.param(edit("labels", value=[{"name": None, "version": 2}]), id="label-name-null"),
    pytest.param(edit("labels", value=[{"name": "", "version": 2}]), id="label-name-empty"),
    pytest.param(edit("labels", value=[{"name": "staging", "version": None}]), id="label-version-null"),
    pytest.param(edit("labels", value=[{"name": "staging", "version": "2"}]), id="label-version-string"),
    pytest.param(edit("labels", value=[{"name": "staging", "version": True}]), id="label-version-bool"),
    pytest.param(
        edit("labels", value=[{"name": "staging", "version": 2}, {"name": "staging", "version": 1}]),
        id="label-repeated",
    ),
    pytest.param(edit("release_revision", value=None), id="revision-null"),
    pytest.param(edit("release_revision"), id="revision-missing"),
    pytest.param(edit("release_revision", value="4"), id="revision-string"),
    pytest.param(edit("release_revision", value=True), id="revision-bool"),
    pytest.param(edit("latest_version", value="2"), id="latest-string"),
    pytest.param(edit("latest_version", value=0), id="latest-zero"),
    pytest.param(edit("latest_version", value=True), id="latest-bool"),
    pytest.param(edit("latest_version"), id="latest-missing"),
    pytest.param(edit("id", value="not-a-uuid"), id="id-not-uuid"),
    pytest.param(edit("id", value=SKILL_ID + "/"), id="id-path"),
    pytest.param(edit("release_revision", value=4.5), id="revision-fraction"),
    pytest.param(edit("latest_version", value=2**53), id="latest-unsafe"),
]


@ASYNC
@pytest.mark.parametrize("mutate", MALFORMED_STATE)
@pytest.mark.asyncio
async def test_malformed_skill_state_fails_closed(asynchronous, mutate):
    server = Server(pages=[[mutate(skill())]])
    with pytest.raises(ResponseValidationError) as info:
        await call(asynchronous, server, "set_labels", "refund", **SET)
    assert info.value.data is None
    assert server.calls() == [GET_LIST]


@ASYNC
@pytest.mark.asyncio
async def test_label_already_at_the_version_is_unchanged(asynchronous):
    server = Server(pages=[[skill(labels={"production": 3, "staging": 3})]])
    result = await call(
        asynchronous, server, "set_labels", "refund", version=3, labels=["production", "staging", "canary"]
    )
    assert result.unchanged == ("production", "staging")
    assert result.applied == ("canary",)
    assert server.calls() == [GET_LIST, put("canary")]
    assert server.bodies("PUT") == [{"version": 3, "expected_release_revision": 4, "expected_version": None}]


@ASYNC
@pytest.mark.asyncio
async def test_name_lookup_picks_the_exact_name_across_pages(asynchronous):
    server = Server(pages=[[skill("refund-v2", skill_id=OTHER_ID)], [skill()]])
    result = await call(asynchronous, server, "set_labels", "refund", **SET)
    assert result.skill_id == SKILL_ID
    assert server.calls() == [GET_LIST, GET_LIST, put("canary")]
    assert [r.url.params["page"] for r in server.requests[:2]] == ["1", "2"]


@ASYNC
@pytest.mark.parametrize(
    ("pages", "matches", "message"),
    [
        pytest.param(
            [[skill("refund-v2", skill_id=OTHER_ID)]], 0, "No skill is named 'refund'. Nothing was written.", id="none"
        ),
        pytest.param(
            [[skill()], [skill(skill_id=OTHER_ID)]], 2, "2 skills are named 'refund'. Nothing was written.", id="two"
        ),
    ],
)
@pytest.mark.asyncio
async def test_name_lookup_needs_exactly_one_match(asynchronous, pages, matches, message):
    server = Server(pages=pages)
    with pytest.raises(SkillNotFoundError) as info:
        await call(asynchronous, server, "set_labels", "refund", **SET)
    assert (info.value.skill_name, info.value.matches, str(info.value)) == ("refund", matches, message)
    assert all(method == "GET" for method, _ in server.calls())


def list_page(**changes):
    """A valid one-page list answer holding the default skill, with `changes` applied
    (a value of _DROP removes the field)."""
    page = {"results": [skill()], "total_pages": 1, "page": 1}
    for key, value in changes.items():
        if value is _DROP:
            del page[key]
        else:
            page[key] = value
    return page


# Each row changes only the field under test in a valid page (empty-page-before-total
# needs two) and names the diagnostic it must produce.
NO_TOTAL = "skill list page has no valid total_pages"
NO_NUMBER = "skill list page has no valid page number"
MALFORMED_LIST = [
    pytest.param(["not", "a", "page"], "skill list page is not an object", id="page-not-object"),
    pytest.param(list_page(results=_DROP), "skill list page has no results list", id="results-missing"),
    pytest.param(list_page(results={}), "skill list page has no results list", id="results-not-list"),
    pytest.param(list_page(total_pages=_DROP), NO_TOTAL, id="total-pages-missing"),
    pytest.param(list_page(total_pages="1"), NO_TOTAL, id="total-pages-string"),
    pytest.param(list_page(total_pages=True), NO_TOTAL, id="total-pages-bool"),
    pytest.param(list_page(total_pages=-1), NO_TOTAL, id="total-pages-negative"),
    pytest.param(list_page(total_pages=0), "skill list page is past total_pages", id="page-past-total"),
    pytest.param(
        list_page(results=[], total_pages=2),
        "skill list page is empty before total_pages",
        id="empty-page-before-total",
    ),
    pytest.param(list_page(results=[["refund"]]), "skill list item has no name", id="item-not-object"),
    pytest.param(
        list_page(results=[{k: v for k, v in skill().items() if k != "name"}]),
        "skill list item has no name",
        id="item-name-missing",
    ),
    pytest.param(list_page(page=_DROP), NO_NUMBER, id="page-missing"),
    pytest.param(list_page(page="1"), NO_NUMBER, id="page-string"),
    pytest.param(list_page(page=True), NO_NUMBER, id="page-bool"),
    pytest.param(list_page(page=2), "skills list returned page 2 for page 1", id="page-misnumbered"),
    pytest.param(
        envelope(False, list_page()), "skill list answered with a failure status", id="failure-envelope"
    ),
    pytest.param(envelope(None, list_page()), "skill list answered with a failure status", id="status-null"),
]


@ASYNC
@pytest.mark.parametrize(("page", "message"), MALFORMED_LIST)
@pytest.mark.asyncio
async def test_malformed_list_fails_closed(asynchronous, page, message):
    # Never read as "no skill": publish would then push to a skill it did not check.
    server = Server(listing=[page])
    with pytest.raises(ResponseValidationError) as info:
        await call(asynchronous, server, "publish", "refund", files(), labels=["canary"])
    assert info.value.data is None
    assert str(info.value).endswith(message)
    assert server.calls() == [GET_LIST]


@ASYNC
@pytest.mark.asyncio
async def test_repeated_list_page_fails_closed(asynchronous):
    # Page 2 answered with page 1 again: never read as "no skill named refund".
    first = {"results": [skill("refund-v2", skill_id=OTHER_ID)], "total_pages": 2, "page": 1}
    server = Server(listing=[first, first])
    with pytest.raises(ResponseValidationError) as info:
        await call(asynchronous, server, "publish", "refund", files(), labels=["canary"])
    assert info.value.data is None
    assert str(info.value).endswith("skills list returned page 1 for page 2")
    assert server.calls() == [GET_LIST, GET_LIST]


@ASYNC
@pytest.mark.parametrize(
    ("method", "args", "kwargs"),
    [
        pytest.param("set_labels", ("refund",), SET, id="set-labels"),
        pytest.param("publish", ("refund", files()), {"labels": ["canary"]}, id="publish"),
    ],
)
@pytest.mark.asyncio
async def test_stale_release_revision_writes_nothing(asynchronous, method, args, kwargs):
    server = Server()
    with pytest.raises(StaleReleaseRevisionError) as info:
        await call(asynchronous, server, method, *args, expected_release_revision=3, **kwargs)
    assert (info.value.expected, info.value.current) == (3, 4)
    assert server.calls() == [GET_LIST]


@ASYNC
@pytest.mark.parametrize(
    ("answer", "error"),
    [
        pytest.param(refusal(409), ConflictError, id="conflict-409"),
        pytest.param(timeout, APIConnectionError, id="timeout"),
        pytest.param(not_json, APIError, id="non-json-200"),
        pytest.param({"name": "staging", "version": 3, "release_revision": True}, ResponseValidationError, id="malformed"),
        pytest.param({"name": "canary", "version": 3, "release_revision": 5}, ResponseValidationError, id="echo-other-label"),
        pytest.param(
            envelope(False, {"name": "staging", "version": 3, "release_revision": 5}),
            ResponseValidationError,
            id="failure-envelope",
        ),
    ],
)
@pytest.mark.asyncio
async def test_first_label_failure_passes_through(asynchronous, answer, error):
    server = Server(puts={"staging": [answer] * 3})
    with pytest.raises(error) as info:
        await call(asynchronous, server, "set_labels", "refund", version=3, labels=["staging", "canary"])
    assert not isinstance(info.value, PartialLabelUpdateError)
    assert server.calls() == [GET_LIST, put("staging")]


@ASYNC
@pytest.mark.parametrize(
    ("answer", "cause", "status", "unknown"),
    [
        pytest.param(refusal(409), ConflictError, 409, False, id="conflict-409"),
        pytest.param(refusal(307), APIError, 307, False, id="redirect-307"),
        pytest.param(moved(307), APIError, 307, False, id="redirect-307-location"),
        pytest.param(moved(308), APIError, 308, False, id="redirect-308-location"),
        pytest.param(refusal(429), RateLimitError, 429, False, id="rate-limit-429"),
        pytest.param(refusal(500), InternalServerError, 500, True, id="server-500"),
        pytest.param(refusal(504), InternalServerError, 504, True, id="gateway-504"),
        pytest.param(not_json, APIError, 200, True, id="non-json-200"),
        # NaN is not JSON: the body is unreadable, as in TypeScript, not a malformed result.
        pytest.param(
            literal('{"status": true, "result": {"name": "canary", "version": 3, "release_revision": NaN}}'),
            APIError,
            200,
            True,
            id="nan-token",
        ),
        pytest.param(timeout, APIConnectionError, None, True, id="timeout"),
        pytest.param(
            {"name": "canary", "version": 3, "release_revision": "6"}, ResponseValidationError, None, True, id="malformed"
        ),
        pytest.param(
            {"name": "staging", "version": 3, "release_revision": 6},
            ResponseValidationError,
            None,
            True,
            id="echo-other-label",
        ),
        pytest.param(
            {"name": "canary", "version": 4, "release_revision": 6},
            ResponseValidationError,
            None,
            True,
            id="echo-other-version",
        ),
        # A failure status beside a readable result: the write may have happened.
        pytest.param(
            envelope(False, {"name": "canary", "version": 3, "release_revision": 6}),
            ResponseValidationError,
            None,
            True,
            id="failure-envelope",
        ),
    ],
)
@pytest.mark.asyncio
async def test_failure_after_the_first_label_is_a_partial_update(asynchronous, answer, cause, status, unknown):
    server = Server(puts={"canary": [answer] * 3})
    with pytest.raises(PartialLabelUpdateError) as info:
        await call(
            asynchronous, server, "set_labels", "refund", version=3, labels=["staging", "canary", "beta"], retries=2
        )
    error = info.value
    assert (error.skill_id, error.version, error.applied, error.failed_label, error.release_revision) == (
        SKILL_ID,
        3,
        ("staging",),
        "canary",
        5,
    )
    assert error.outcome_unknown is unknown
    assert type(error.__cause__) is cause
    if status is not None:
        assert error.__cause__.status_code == status
    if isinstance(error.__cause__, ResponseValidationError):
        assert error.__cause__.data is None
    if unknown:
        assert str(error) == (
            "The outcome of moving label 'canary' is unknown; labels already moved: 'staging'."
            " Read the skill before retrying."
        )
    else:
        assert str(error) == (
            "Moving label 'canary' failed; labels already moved: 'staging'. Later labels were not tried."
        )
    assert server.calls() == [GET_LIST, put("staging"), put("canary")]


@ASYNC
@pytest.mark.asyncio
async def test_put_echo_with_a_boolean_version_is_unknown(asynchronous):
    # true == 1 in Python: the echo of version 1 must still be refused when it is a bool.
    server = Server(puts={"canary": [{"name": "canary", "version": True, "release_revision": 6}]})
    with pytest.raises(PartialLabelUpdateError) as info:
        await call(asynchronous, server, "set_labels", "refund", version=1, labels=["staging", "canary", "beta"])
    error = info.value
    assert (error.applied, error.failed_label, error.release_revision, error.outcome_unknown) == (
        ("staging",),
        "canary",
        5,
        True,
    )
    assert type(error.__cause__) is ResponseValidationError and error.__cause__.data is None
    assert server.calls() == [GET_LIST, put("staging"), put("canary")]


@ASYNC
@pytest.mark.asyncio
async def test_integral_json_numbers_are_integers(asynchronous):
    # Literal bodies: 4.0 reaches the SDK as written and is read as the integer 4.
    item = (
        '{"id": "' + SKILL_ID + '", "name": "refund", "release_revision": 4.0,'
        ' "protected_label_names": ["production"],'
        ' "labels": [{"name": "production", "version": 2.0}, {"name": "staging", "version": 2.0}],'
        ' "latest_version": 2.0}'
    )
    server = Server(
        listing=[literal('{"status": true, "result": {"results": [' + item + '], "total_pages": 1.0, "page": 1.0}}')],
        puts={"staging": [literal('{"status": true, "result": {"name": "staging", "version": 3.0, "release_revision": 5.0}}')]},
    )
    result = await call(asynchronous, server, "set_labels", "refund", version=3, labels=["staging"])
    (body,) = server.bodies("PUT")
    assert body == {"version": 3, "expected_release_revision": 4, "expected_version": 2}
    assert type(body["expected_release_revision"]) is int and type(body["expected_version"]) is int
    assert result.release_revision == 5 and type(result.release_revision) is int

    pushed_text = (
        '{"status": true, "result": {"release_revision": 5.0, "unchanged": false,'
        ' "version": {"number": 3.0, "digest": "' + NEW_DIGEST + '"},'
        ' "skill": {"id": "' + SKILL_ID + '", "name": "refund"}}}'
    )
    version = await call(asynchronous, Server(push=[literal(pushed_text)]), "create_version", files())
    assert (version.number, version.release_revision) == (3, 5)
    assert type(version.number) is int and type(version.release_revision) is int


@ASYNC
@pytest.mark.parametrize(
    "text",
    [
        pytest.param('{"name": "staging", "version": 3, "release_revision": 5.5}', id="fraction"),
        pytest.param('{"name": "staging", "version": 3, "release_revision": 9007199254740992}', id="unsafe"),
        pytest.param('{"name": "staging", "version": 3.5, "release_revision": 5}', id="version-fraction"),
    ],
)
@pytest.mark.asyncio
async def test_non_integral_json_numbers_fail_closed(asynchronous, text):
    server = Server(puts={"staging": [literal(text)]})
    with pytest.raises(ResponseValidationError):
        await call(asynchronous, server, "set_labels", "refund", version=3, labels=["staging"])
    assert server.calls() == [GET_LIST, put("staging")]


@ASYNC
@pytest.mark.parametrize(
    "existing",
    [
        pytest.param(skill(), id="at-latest"),
        pytest.param(skill(labels={"production": 1, "staging": 2}), id="behind-latest"),
        pytest.param(skill(labels={"staging": 2}), id="unassigned"),
    ],
)
@pytest.mark.asyncio
async def test_publish_refuses_a_protected_label_on_an_existing_skill_before_pushing(asynchronous, existing):
    server = Server(pages=[[existing]])
    with pytest.raises(ProtectedLabelError) as info:
        await call(asynchronous, server, "publish", "refund", files(), labels=["canary", "production"])
    error = info.value
    assert (error.skill_id, error.labels, error.release_revision, error.version) == (
        SKILL_ID,
        ("production",),
        4,
        None,
    )
    assert server.calls() == [GET_LIST]


@ASYNC
@pytest.mark.asyncio
async def test_publish_refuses_a_default_protected_label_on_a_new_skill(asynchronous):
    server = Server(pages=[[]])
    with pytest.raises(ProtectedLabelError) as info:
        await call(asynchronous, server, "publish", "refund", files(), labels=["canary", "production"])
    error = info.value
    assert (error.skill_id, error.labels, error.release_revision, error.version) == (
        None,
        ("production",),
        None,
        None,
    )
    assert str(error) == (
        "Label(s) 'production' are protected on this skill and can be moved only through a"
        " reviewed release request. No label was changed. To start, push with create_version"
        " / createVersion (no labels), then request the release. " + POINTER
    )
    assert server.calls() == [GET_LIST]


@ASYNC
@pytest.mark.asyncio
async def test_publish_refuses_a_custom_protected_label_before_pushing(asynchronous):
    # The existing skill protects only 'stable': the list GET is the only request.
    server = Server(pages=[[skill(protected=("stable",))]])
    with pytest.raises(ProtectedLabelError) as info:
        await call(asynchronous, server, "publish", "refund", files(), labels=["canary", "stable"])
    error = info.value
    assert (error.skill_id, error.labels, error.release_revision, error.version) == (
        SKILL_ID,
        ("stable",),
        4,
        None,
    )
    assert server.calls() == [GET_LIST]


@ASYNC
@pytest.mark.asyncio
async def test_publish_moves_production_when_the_skill_does_not_protect_it(asynchronous):
    server = Server(pages=[[skill(protected=("stable",))]], push=[pushed(protected=("stable",))])
    result = await call(asynchronous, server, "publish", "refund", files(), labels=["canary", "production"])
    assert result.labels.applied == ("canary", "production")
    assert server.calls() == [GET_LIST, POST_PUBLISH, put("canary"), put("production")]
    assert [body["expected_version"] for body in server.bodies("PUT")] == [None, 2]


@ASYNC
@pytest.mark.asyncio
async def test_publish_reads_label_pointers_from_the_push_result(asynchronous):
    # The pre-read has staging at 2 and no beta; the push result has staging already at
    # the pushed version 3 (no PUT) and beta at 1 (its PUT expects 1, not null).
    server = Server(push=[pushed(labels={"production": 2, "staging": 3, "beta": 1})])
    result = await call(asynchronous, server, "publish", "refund", files(), labels=["staging", "beta", "canary"])
    assert server.calls() == [GET_LIST, POST_PUBLISH, put("beta"), put("canary")]
    common = {"version": 3, "expected_digest": NEW_DIGEST}
    assert server.bodies("PUT") == [
        {**common, "expected_release_revision": 5, "expected_version": 1},
        {**common, "expected_release_revision": 6, "expected_version": None},
    ]
    assert (result.labels.unchanged, result.labels.applied, result.labels.release_revision) == (
        ("staging",),
        ("beta", "canary"),
        7,
    )


@ASYNC
@pytest.mark.asyncio
async def test_publish_on_a_new_skill_pushes_then_moves_unprotected_labels(asynchronous):
    server = Server(pages=[[]], push=[pushed(1, revision=0, labels={})])
    result = await call(asynchronous, server, "publish", "refund", files(), labels=["staging", "canary"])
    assert server.calls() == [GET_LIST, POST_PUBLISH, put("staging"), put("canary")]
    assert server.bodies("POST") == [
        {"files": files(), "note": "", "labels": [], "acknowledge_warnings": False}
    ]
    common = {"version": 1, "expected_version": None, "expected_digest": NEW_DIGEST}
    assert server.bodies("PUT") == [
        {**common, "expected_release_revision": 0},
        {**common, "expected_release_revision": 1},
    ]
    assert (result.version.number, result.labels.applied, result.labels.release_revision) == (
        1,
        ("staging", "canary"),
        2,
    )


@ASYNC
@pytest.mark.asyncio
async def test_publish_refuses_a_label_the_pushed_skill_protects(asynchronous):
    server = Server(pages=[[]], push=[pushed(1, revision=0, labels={}, protected=("production", "stable"))])
    with pytest.raises(ProtectedLabelError) as info:
        await call(asynchronous, server, "publish", "refund", files(), labels=["stable"], tags=["billing"])
    error = info.value
    assert (error.skill_id, error.labels, error.release_revision, error.version) == (
        SKILL_ID,
        ("stable",),
        0,
        1,
    )
    assert str(error) == (
        "Label(s) 'stable' are protected on this skill and can be moved only through a"
        " reviewed release request. No label was changed. Version 1 was created without"
        " labels; tags sent with the push were applied. " + POINTER
    )
    assert server.calls() == [GET_LIST, POST_PUBLISH]


@ASYNC
@pytest.mark.asyncio
async def test_publish_refuses_a_protected_label_already_at_an_unchanged_push(asynchronous):
    # The pre-read saw no protection; the pushed skill protects production, which already
    # points at the returned version. Protection is checked before "unchanged".
    server = Server(
        pages=[[skill(protected=())]], push=[pushed(2, unchanged=True, digest=OLD_DIGEST, revision=4)]
    )
    with pytest.raises(ProtectedLabelError) as info:
        await call(asynchronous, server, "publish", "refund", files(), labels=["production"])
    error = info.value
    assert (error.skill_id, error.labels, error.release_revision, error.version) == (
        SKILL_ID,
        ("production",),
        4,
        None,
    )
    assert str(error) == (
        "Label(s) 'production' are protected on this skill and can be moved only through a"
        " reviewed release request. No label was changed. " + POINTER
    )
    assert server.calls() == [GET_LIST, POST_PUBLISH]


@ASYNC
@pytest.mark.parametrize(
    ("pages", "result", "message"),
    [
        pytest.param(
            [[skill()]],
            pushed(skill_id=OTHER_ID),
            f"The files were pushed to skill 'refund' ({OTHER_ID}), not 'refund'; version 3 was"
            " created and tags sent with the push were applied. No label was moved.",
            id="other-id",
        ),
        pytest.param(
            [[]],
            pushed(1, revision=0, name="other", skill_id=OTHER_ID, labels={}),
            f"The files were pushed to skill 'other' ({OTHER_ID}), not 'refund'; version 1 was"
            " created and tags sent with the push were applied. No label was moved.",
            id="other-name-new",
        ),
        pytest.param(
            [[skill()]],
            pushed(name="other"),
            f"The files were pushed to skill 'other' ({SKILL_ID}), not 'refund'; version 3 was"
            " created and tags sent with the push were applied. No label was moved.",
            id="other-name",
        ),
        pytest.param(
            [[skill()]],
            pushed(2, unchanged=True, digest=OLD_DIGEST, revision=4, skill_id=OTHER_ID),
            f"The files were pushed to skill 'refund' ({OTHER_ID}), not 'refund'; the push"
            " returned existing version 2 and tags sent with the push were applied. No label"
            " was moved.",
            id="other-id-unchanged",
        ),
    ],
)
@pytest.mark.asyncio
async def test_publish_binds_to_the_skill_the_push_hit(asynchronous, pages, result, message):
    server = Server(pages=pages, push=[result])
    with pytest.raises(SkillMismatchError) as info:
        await call(asynchronous, server, "publish", "refund", files(), labels=["canary"])
    error = info.value
    assert (error.expected_name, error.skill_id, error.skill_name, error.version, error.unchanged) == (
        "refund",
        result["skill"]["id"],
        result["skill"]["name"],
        result["version"]["number"],
        result["unchanged"],
    )
    assert str(error) == message
    assert server.calls() == [GET_LIST, POST_PUBLISH]


@ASYNC
@pytest.mark.asyncio
async def test_publish_moves_labels_from_the_push_result(asynchronous):
    server = Server()
    result = await call(
        asynchronous,
        server,
        "publish",
        "refund",
        files(),
        labels=["staging", "canary"],
        expected_release_revision=4,
        expected_digest=OLD_DIGEST,
        note="Adds the refund steps.",
        label_note="ship",
        tags=["billing"],
        evidence_run_id=EVIDENCE,
    )
    assert server.calls() == [GET_LIST, POST_PUBLISH, put("staging"), put("canary")]
    (body,) = server.bodies("POST")
    # Evidence goes on the label writes only, never on publish's push.
    assert body == {
        "files": files(),
        "note": "Adds the refund steps.",
        "labels": [],
        "acknowledge_warnings": False,
        "tags": ["billing"],
        "expected_digest": OLD_DIGEST,
        "expected_release_revision": 4,
    }
    assert list(body) == [
        "files",
        "note",
        "labels",
        "acknowledge_warnings",
        "tags",
        "expected_digest",
        "expected_release_revision",
    ]
    common = {"version": 3, "expected_digest": NEW_DIGEST, "note": "ship", "evidence_run_id": EVIDENCE}
    assert server.bodies("PUT") == [
        {**common, "expected_release_revision": 5, "expected_version": 2},
        {**common, "expected_release_revision": 6, "expected_version": None},
    ]
    version = result.version
    assert (
        version.skill_id,
        version.name,
        version.number,
        version.digest,
        version.unchanged,
        version.release_revision,
    ) == (SKILL_ID, "refund", 3, NEW_DIGEST, False, 5)
    labels = result.labels
    assert (labels.skill_id, labels.version, labels.applied, labels.unchanged, labels.release_revision) == (
        SKILL_ID,
        3,
        ("staging", "canary"),
        (),
        7,
    )


@ASYNC
@pytest.mark.asyncio
async def test_publish_identical_files_leaves_a_label_already_there_unchanged(asynchronous):
    server = Server(push=[pushed(2, unchanged=True, digest=OLD_DIGEST, revision=4)])
    result = await call(asynchronous, server, "publish", "refund", files(), labels=["staging", "canary"])
    assert result.version.unchanged is True and result.version.number == 2
    assert result.labels.unchanged == ("staging",) and result.labels.applied == ("canary",)
    assert server.calls() == [GET_LIST, POST_PUBLISH, put("canary")]
    assert server.bodies("PUT") == [
        {"version": 2, "expected_release_revision": 4, "expected_version": None, "expected_digest": OLD_DIGEST}
    ]


@ASYNC
@pytest.mark.asyncio
async def test_publish_accepts_crlf_frontmatter_with_a_quoted_name_and_a_comment(asynchronous):
    server = Server()
    given = [{"path": "SKILL.md", "content": "---\r\nname: 'refund' # synthetic\r\ndescription: x\r\n---\r\nBody\r\n"}]
    await call(asynchronous, server, "publish", "refund", given, labels=["canary"])
    assert server.calls() == [GET_LIST, POST_PUBLISH, put("canary")]
    assert server.bodies("POST")[0]["files"] == given


WRITES = [
    pytest.param("create_version", (files(),), {}, id="create-version"),
    pytest.param("set_labels", ("refund",), SET, id="set-labels"),
    pytest.param("publish", ("refund", files()), {"labels": ["canary"]}, id="publish"),
]


class CustomSource:
    """A SnapshotSource that is not a platform client."""


@ASYNC
@pytest.mark.parametrize(("method", "args", "kwargs"), WRITES)
@pytest.mark.asyncio
async def test_custom_source_cannot_write(asynchronous, method, args, kwargs):
    client = (AsyncSkillsClient if asynchronous else SkillsClient)(CustomSource())
    with pytest.raises(TypeError):
        result = getattr(client, method)(*args, **kwargs)
        if asynchronous:
            await result


@ASYNC
@pytest.mark.parametrize(("method", "args", "kwargs"), WRITES)
@pytest.mark.asyncio
async def test_context_credentials_cannot_write(asynchronous, method, args, kwargs):
    server = Server()
    with pytest.raises(TypeError):
        await call(asynchronous, server, method, *args, auth=ContextAuth("synthetic-credential"), **kwargs)
    assert server.requests == []


@ASYNC
@pytest.mark.parametrize(("method", "args", "kwargs"), WRITES)
@pytest.mark.asyncio
async def test_a_client_with_its_own_http_auth_cannot_write(asynchronous, method, args, kwargs):
    # A legacy key pair leaves the HTTP client's auth flow on, and DigestAuth may send a
    # request again within one send: no request at all.
    server = Server()
    cls = AsyncClient if asynchronous else Client
    http = httpx.AsyncClient if asynchronous else httpx.Client
    client = cls(
        api_key="synthetic-key",
        secret_key="synthetic-secret",
        base_url="https://fixture.invalid",
        http_client=http(
            auth=httpx.DigestAuth("synthetic-user", "synthetic-password"),
            transport=httpx.MockTransport(server.handle),
        ),
    )
    with pytest.raises(TypeError) as info:
        await run(client, asynchronous, method, *args, **kwargs)
    assert str(info.value) == OWN_AUTH
    assert server.requests == []


@ASYNC
@pytest.mark.parametrize("source", ["client-default-headers", "http-client-headers"])
@pytest.mark.parametrize(("method", "args", "kwargs"), WRITES)
@pytest.mark.asyncio
async def test_a_default_idempotency_key_cannot_write(asynchronous, method, args, kwargs, source):
    # Writes are sent once: a default key would only pin a replay that never happens.
    server = Server()
    header = {"IdemPotency-KEY": "synthetic-idempotency-key"}
    cls = AsyncClient if asynchronous else Client
    http = httpx.AsyncClient if asynchronous else httpx.Client
    client = cls(
        auth=ApiKeyAuth("synthetic-key", "synthetic-secret"),
        base_url="https://fixture.invalid",
        default_headers=header if source == "client-default-headers" else None,
        http_client=http(
            headers=header if source == "http-client-headers" else None,
            transport=httpx.MockTransport(server.handle),
        ),
    )
    with pytest.raises(TypeError) as info:
        await run(client, asynchronous, method, *args, **kwargs)
    assert str(info.value) == DEFAULT_IDEMPOTENCY_KEY
    assert server.requests == []


@ASYNC
@pytest.mark.parametrize(
    ("text", "code"),
    [
        pytest.param('{"status": false, "code": "synthetic_refusal"}', "synthetic_refusal", id="json-409"),
        pytest.param('{"status": false, "code": "synthetic_refusal", "detail": NaN}', None, id="nan-token-409"),
    ],
)
@pytest.mark.asyncio
async def test_error_bodies_are_read_as_strict_json(asynchronous, text, code):
    # A NaN keeps the status and subclass, but nothing is read from the envelope.
    server = Server(puts={"canary": [literal(text, status=409)]})
    with pytest.raises(ConflictError) as info:
        await call(asynchronous, server, "set_labels", "refund", **SET)
    assert info.value.status_code == 409 and info.value.code == code
    assert server.calls() == [GET_LIST, put("canary")]


class Trap:
    def __getattr__(self, name):
        raise AssertionError("writes must not go through client.skills")


@ASYNC
@pytest.mark.asyncio
async def test_replaced_skills_resource_leaves_the_wire_unchanged(asynchronous):
    def wire(server):
        return [(r.method, str(r.url), json.loads(r.content) if r.content else None) for r in server.requests]

    baseline, swapped = Server(), Server()
    await call(asynchronous, baseline, "publish", "refund", files(), labels=["canary"])
    client = platform(swapped, asynchronous)
    client.skills = Trap()
    await run(client, asynchronous, "publish", "refund", files(), labels=["canary"])
    assert wire(swapped) == wire(baseline)
    assert [method for method, _, _ in wire(swapped)] == ["GET", "POST", "PUT"]


@ASYNC
@pytest.mark.parametrize(
    ("status", "error"),
    [
        pytest.param(428, APIError, id="precondition-428"),
        pytest.param(403, PermissionDeniedError, id="forbidden-403"),
    ],
)
@pytest.mark.asyncio
async def test_server_refusals_pass_through(asynchronous, status, error):
    server = Server(puts={"canary": [refusal(status)]})
    with pytest.raises(APIError) as info:
        await call(asynchronous, server, "set_labels", "refund", **SET)
    assert type(info.value) is error and info.value.status_code == status
    assert server.calls() == [GET_LIST, put("canary")]


@ASYNC
@pytest.mark.parametrize(
    ("method", "args", "kwargs", "marker"),
    [
        pytest.param(
            "create_version", ([{"path": "SKILL.md", "content": MARKER, "mode": MARKER}],), {}, MARKER, id="file-extra-key"
        ),
        pytest.param("create_version", ([{"path": [MARKER], "content": MARKER}],), {}, MARKER, id="file-path-not-str"),
        pytest.param("create_version", ([{"path": MARKER, "content": 7}],), {}, MARKER, id="file-content-not-text"),
        pytest.param(
            "create_version", ([{"path": MARKER, "content": "x"}] * 2,), {}, MARKER, id="file-path-repeated"
        ),
        pytest.param(
            "set_labels",
            ("refund",),
            {"version": 3, "labels": [{"path": "SKILL.md", "content": MARKER}]},
            MARKER,
            id="file-record-as-label",
        ),
        pytest.param("set_labels", ("refund",), {"version": 3, "labels": [MARKER]}, MARKER, id="label"),
        pytest.param("create_version", (files(),), {"tags": [MARKER]}, MARKER, id="tag"),
        pytest.param("create_version", (files(),), {"expected_digest": MARKER}, MARKER, id="digest"),
        pytest.param(
            "publish",
            ("refund", [{"path": "SKILL.md", "content": "---\nname: " + MARKER + "\n---\n"}]),
            {"labels": ["canary"]},
            MARKER,
            id="frontmatter-unreadable",
        ),
        pytest.param(
            "publish",
            ("refund", files("synthetic-marker-7f3a")),
            {"labels": ["canary"]},
            "synthetic-marker-7f3a",
            id="frontmatter-other-name",
        ),
    ],
)
@pytest.mark.asyncio
async def test_validation_errors_never_echo_the_rejected_value(asynchronous, method, args, kwargs, marker):
    server = Server()
    with pytest.raises(ValueError) as info:
        await call(asynchronous, server, method, *args, **kwargs)
    assert marker not in str(info.value)
    assert server.requests == []
