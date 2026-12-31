"""Name-based prompt label operations must read every page of the lists they search."""

from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from fi.api.types import HttpMethod
from fi.prompt import Prompt
from fi.utils.errors import (
    PromptLabelAssignmentFailed,
    PromptLabelNotFound,
    SDKException,
)

BASE = "https://api.example.invalid"
PAGE_SIZE = 10
TEMPLATE_ID = "tpl-target"


class HttpFailure(Exception):
    """Stands in for the error a response handler raises on a non-2xx page."""


class FakeServer:
    """Paginated stand-in for the API (10 rows per page, ``next`` while more remain).

    It ignores the ``template_version`` filter on purpose, so the tests hold even
    when a server returns the unfiltered history.
    """

    def __init__(self, label_names=None, template_names=None, version_names=None):
        self.labels = [
            {"id": f"label-{i}", "name": name}
            for i, name in enumerate(label_names or ["Production"])
        ]
        # Decoy templates first, so the exact name is not on page 1.
        decoys = template_names or []
        self.templates = [{"id": f"decoy-{i}", "name": n} for i, n in enumerate(decoys)]
        self.templates.append({"id": TEMPLATE_ID, "name": "Target"})
        self.versions = [
            {"id": f"ver-{name}", "template_version": name, "is_draft": False}
            for name in (version_names or [])
        ]
        self.calls = []

    @staticmethod
    def _page(rows, params):
        page = int(params.get("page", 1))
        chunk = rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        more = page * PAGE_SIZE < len(rows)
        return {"results": chunk, "next": f"{BASE}/next?page={page + 1}" if more else None}

    failing = None  # (path, page) answered with an HTTP error

    def handle(self, config, has_handler=True):
        params = dict(config.params or {})
        path = config.url[len(BASE) + 1 :]
        self.calls.append((config.method, path, params, config.json))
        if self.failing == (path, int(params.get("page", 1))):
            if has_handler:
                # A response handler checks the status and raises.
                raise HttpFailure("429")
            # Without one the raw error body comes back and looks like an empty last page.
            return {"detail": "throttled"}
        if config.method == HttpMethod.POST:
            return {"ok": True}
        if path == "model-hub/prompt-labels/":
            return self._page(self.labels, params)
        if path == "model-hub/prompt-templates/":
            return self._page(self.templates, params)
        if path == "model-hub/prompt-history-executions/":
            return self._page(self.versions, params)
        raise AssertionError(f"unexpected request {path}")

    def posts(self):
        return [call for call in self.calls if call[0] == HttpMethod.POST]


def make_client(server, template=None):
    client = Prompt.__new__(Prompt)
    client._base_url = BASE
    client._pending_labels = {}
    client.template = template

    def request(config, response_handler=None):
        data = server.handle(config, has_handler=response_handler is not None)
        if response_handler is not None:
            return data
        url = config.url + "?" + urlencode(config.params or {})
        return SimpleNamespace(json=lambda: data, url=url)

    client.request = request
    return client


def twelve_versions():
    # v1 is the oldest and sits on page 2 (history is ordered newest first).
    return [f"v{n}" for n in range(12, 0, -1)]


def labels_with_target_on_page_two():
    return [f"Label {n}" for n in range(12)] + ["Production"]


def test_assign_by_names_finds_template_version_and_label_on_later_pages():
    server = FakeServer(
        label_names=labels_with_target_on_page_two(),
        template_names=[f"Target {n}" for n in range(12)],
        version_names=twelve_versions(),
    )
    client = make_client(server)

    client._assign_label_to_template_version_by_names("Target", "v1", "Production")

    [(_, path, _, body)] = server.posts()
    assert path == f"model-hub/prompt-labels/{TEMPLATE_ID}/label-12/assign-label-by-id/"
    # Assign sends the version name.
    assert body == {"version": "v1"}


def test_remove_by_names_sends_version_id_found_on_page_two():
    server = FakeServer(
        label_names=labels_with_target_on_page_two(),
        template_names=[f"Target {n}" for n in range(12)],
        version_names=twelve_versions(),
    )
    client = make_client(server)

    client._remove_label_from_template_version_by_names("Target", "v1", "Production")

    [(_, path, _, body)] = server.posts()
    assert path == "model-hub/prompt-labels/remove/"
    # Remove sends the version id.
    assert body == {"label_id": "label-12", "version_id": "ver-v1"}


def test_instance_remove_label_finds_version_on_page_two():
    server = FakeServer(
        label_names=labels_with_target_on_page_two(), version_names=twelve_versions()
    )
    template = SimpleNamespace(id=TEMPLATE_ID, name="Target", version="v12")
    client = make_client(server, template)

    client.remove_label("Production", version="v1")

    [(_, _, _, body)] = server.posts()
    assert body == {"label_id": "label-12", "version_id": "ver-v1"}


@pytest.mark.parametrize(
    "kwargs, kind",
    [
        ({"template_names": [], "version_names": ["v1"], "template": "Missing"}, "template"),
        ({"version_names": twelve_versions(), "version": "v99"}, "version"),
        ({"version_names": ["v1"], "label": "Nope"}, "label"),
    ],
    ids=["template", "version", "label"],
)
@pytest.mark.parametrize("operation", ["assign", "remove"])
def test_missing_target_raises_not_found_and_sends_no_label_change(
    operation, kwargs, kind
):
    server = FakeServer(
        label_names=labels_with_target_on_page_two(),
        template_names=[f"Target {n}" for n in range(12)],
        version_names=kwargs["version_names"],
    )
    client = make_client(server)
    template = kwargs.get("template", "Target")
    version = kwargs.get("version", "v1")
    label = kwargs.get("label", "Production")
    call = (
        client._assign_label_to_template_version_by_names
        if operation == "assign"
        else client._remove_label_from_template_version_by_names
    )

    with pytest.raises(PromptLabelNotFound) as error:
        call(template, version, label)

    assert error.value.kind == kind
    assert isinstance(error.value, SDKException)
    assert server.posts() == []


def test_commit_with_unresolvable_label_does_not_report_success():
    server = FakeServer(label_names=["Production"], version_names=["v1"])
    template = SimpleNamespace(
        id=TEMPLATE_ID, name="Target", version="v1", metadata={}, status="draft"
    )
    client = make_client(server, template)

    with pytest.raises(PromptLabelAssignmentFailed) as error:
        client.commit_current_version("msg", label="Missing label")

    assert error.value.committed is True
    assert error.value.label == "Missing label"
    assert isinstance(error.value.__cause__, PromptLabelNotFound)
    # The commit request was sent; no label assignment was.
    paths = [path for _, path, _, _ in server.posts()]
    assert paths == [f"model-hub/prompt-templates/{TEMPLATE_ID}/commit/"]
    assert client._pending_labels == {}


def test_every_label_queued_on_a_draft_is_assigned_by_the_commit(monkeypatch):
    server = FakeServer(label_names=["Production", "Staging", "Canary"])
    client = make_client(server, template=SimpleNamespace(id=TEMPLATE_ID, name="Target", version="v1", metadata=None))
    monkeypatch.setattr(client, "_current_version_is_draft", lambda: True)

    assert client.assign_label("production")["queued"] is True
    assert client.assign_label("Missing")["queued"] is True
    assert client.assign_label("Staging", version="v1")["queued"] is True
    assert client.assign_label("Production")["queued"] is True
    with pytest.raises(PromptLabelAssignmentFailed) as error:
        client.commit_current_version("msg", label="canary")

    assert error.value.label == "Missing"
    assert [path for _, path, _, _ in server.posts()] == [
        f"model-hub/prompt-templates/{TEMPLATE_ID}/commit/",
        *(f"model-hub/prompt-labels/{TEMPLATE_ID}/label-{i}/assign-label-by-id/" for i in range(3)),
    ]
    assert client._pending_labels == {}


@pytest.mark.parametrize("label", ["Staging", None])
def test_a_waiting_label_stays_with_its_template(monkeypatch, label):
    """One client that goes on with another template must not move the label of the first one, such as Production."""
    server = FakeServer(label_names=["Production", "Staging"])
    first = SimpleNamespace(id="template-1", name="Trial", version="v1", metadata=None)
    second = SimpleNamespace(id="template-2", name="Checkout", version="v2", metadata=None)
    client = make_client(server, template=first)
    monkeypatch.setattr(client, "_current_version_is_draft", lambda: True)
    client.assign_label("Production")

    client.template = second
    client.commit_current_version("msg", label=label)
    assert [path for _, path, _, _ in server.posts()][1:] == (
        ["model-hub/prompt-labels/template-2/label-1/assign-label-by-id/"] if label else []
    )

    client.template = first
    server.calls.clear()
    client.commit_current_version("msg")
    assert [path for _, path, _, _ in server.posts()][1:] == ["model-hub/prompt-labels/template-1/label-0/assign-label-by-id/"]


def test_every_label_that_fails_is_named(monkeypatch):
    server = FakeServer(label_names=["Production"])
    client = make_client(server, template=SimpleNamespace(id=TEMPLATE_ID, name="Target", version="v1", metadata=None))
    monkeypatch.setattr(client, "_current_version_is_draft", lambda: True)
    monkeypatch.setattr(client, "_create_new_draft", lambda: None)
    for label in ("Missing-1", "Production", "Missing-2"):
        client.assign_label(label)

    with pytest.raises(PromptLabelAssignmentFailed, match="'Missing-1' could not .*missing too: 'Missing-2'") as error:
        client.create_new_version()
    assert (error.value.label, error.value.failed_labels) == ("Missing-1", ["Missing-1", "Missing-2"])


@pytest.mark.parametrize("remove", ["remove_label", "remove_label_from_current_version"])
def test_a_waiting_label_can_be_taken_back(monkeypatch, remove):
    server = FakeServer(label_names=["Production", "Staging"])
    client = make_client(server, template=SimpleNamespace(id=TEMPLATE_ID, name="Target", version="v2", metadata=None))
    monkeypatch.setattr(client, "_current_version_is_draft", lambda: True)
    client.assign_label("Production")

    assert getattr(client, remove)("production")["queued"] is False
    assert server.posts() == []
    client.commit_current_version("msg", label="Staging")
    assert [path for _, path, _, _ in server.posts()][1:] == [
        f"model-hub/prompt-labels/{TEMPLATE_ID}/label-1/assign-label-by-id/"
    ]


def test_commit_with_resolvable_label_on_later_page_succeeds():
    server = FakeServer(
        label_names=labels_with_target_on_page_two(), version_names=["v1"]
    )
    template = SimpleNamespace(
        id=TEMPLATE_ID, name="Target", version="v1", metadata={}, status="draft"
    )
    client = make_client(server, template)

    assert client.commit_current_version("msg", label="Production") is True

    paths = [path for _, path, _, _ in server.posts()]
    assert paths[-1] == f"model-hub/prompt-labels/{TEMPLATE_ID}/label-12/assign-label-by-id/"


def test_create_new_version_opens_draft_even_when_label_fails():
    server = FakeServer(label_names=["Production"], version_names=["v1"])
    server.versions[0]["is_draft"] = True
    template = SimpleNamespace(
        id=TEMPLATE_ID, name="Target", version="v1", metadata={}, status="draft"
    )
    client = make_client(server, template)
    drafts = []

    def open_draft(**kwargs):
        # Stands in for the add-draft request: the next version is a new draft.
        next_version = f"v{len(server.versions) + 1}"
        server.versions.append(
            {"id": f"ver-{next_version}", "template_version": next_version, "is_draft": True}
        )
        template.version = next_version
        drafts.append(next_version)

    client._create_new_draft = open_draft

    with pytest.raises(PromptLabelAssignmentFailed) as error:
        client.create_new_version(label="Missing label")

    # The commit went through and the next draft is open before the error is raised.
    assert drafts == ["v2"]
    assert template.version == "v2"
    assert error.value.label == "Missing label"
    assert error.value.version == "v1"
    assert error.value.committed is True
    assert error.value.new_draft_open is True
    assert "new draft is open" in str(error.value)
    assert "assign_label('Missing label', version='v1')" in str(error.value)
    assert [path for _, path, _, _ in server.posts()] == [
        f"model-hub/prompt-templates/{TEMPLATE_ID}/commit/"
    ]

    # A second call behaves normally: it commits the open draft and opens the next one.
    assert client.create_new_version() is client
    assert drafts == ["v2", "v3"]
    assert len(server.posts()) == 2


def test_create_new_version_keeps_label_failure_visible_when_the_draft_fails():
    server = FakeServer(label_names=["Production"], version_names=["v1"])
    server.versions[0]["is_draft"] = True
    template = SimpleNamespace(
        id=TEMPLATE_ID, name="Target", version="v1", metadata={}, status="draft"
    )
    client = make_client(server, template)
    boom = RuntimeError("draft refused")

    def refuse_draft(**kwargs):
        raise boom

    client._create_new_draft = refuse_draft

    with pytest.raises(PromptLabelAssignmentFailed) as error:
        client.create_new_version(label="Missing label")

    # The label failure is raised (not the draft error alone), chained from the draft error.
    assert error.value.__cause__ is boom
    assert error.value.draft_error is boom
    # The label's own failure is kept as well, though ``__cause__`` is now the draft error.
    assert isinstance(error.value.label_error, PromptLabelNotFound)
    assert error.value.new_draft_open is False
    assert error.value.label == "Missing label"
    assert error.value.version == "v1"
    assert error.value.committed is True
    assert "draft refused" in str(error.value)
    assert "assign_label('Missing label', version='v1')" in str(error.value)


@pytest.mark.parametrize("walk", ["template", "version", "history"])
def test_error_page_in_a_walk_raises_instead_of_ending_it(walk):
    server = FakeServer(
        label_names=labels_with_target_on_page_two(),
        template_names=[f"Target {n}" for n in range(12)],
        version_names=twelve_versions(),
    )
    template = SimpleNamespace(id=TEMPLATE_ID, name="Target", version="v12")
    client = make_client(server, template)
    if walk == "template":
        server.failing = ("model-hub/prompt-templates/", 2)
        call = lambda: client._resolve_template_id_by_name("Target")
    else:
        server.failing = ("model-hub/prompt-history-executions/", 2)
        if walk == "version":
            call = lambda: client._find_version_entry(TEMPLATE_ID, "v1")
        else:
            call = client.list_template_versions

    # Not PromptLabelNotFound and not a short list: the failed page surfaces.
    with pytest.raises(HttpFailure):
        call()


def test_list_template_versions_returns_every_page():
    server = FakeServer(version_names=twelve_versions())
    template = SimpleNamespace(id=TEMPLATE_ID, name="Target", version="v12")
    client = make_client(server, template)

    versions = client.list_template_versions()

    # All 12 versions come back, including v1, which is only on page 2.
    assert [row["template_version"] for row in versions] == twelve_versions()
    # An operation that needs the page-2 version finds it.
    assert client._find_version_entry(TEMPLATE_ID, "v1")["id"] == "ver-v1"
    history_pages = [
        params["page"]
        for _, path, params, _ in server.calls
        if path == "model-hub/prompt-history-executions/"
    ]
    assert 2 in history_pages
    # list_template_versions alone asked for exactly pages 1 and 2.
    assert history_pages[:2] == [1, 2]


def test_draft_check_sends_one_filtered_request_and_does_not_walk_history():
    server = FakeServer(version_names=twelve_versions())
    template = SimpleNamespace(id=TEMPLATE_ID, name="Target", version="v12")
    client = make_client(server, template)

    assert client._current_version_is_draft() is False

    history_calls = [
        params
        for _, path, params, _ in server.calls
        if path == "model-hub/prompt-history-executions/"
    ]
    assert len(history_calls) == 1
    assert history_calls[0]["template_version"] == "v12"
    assert history_calls[0]["page"] == 1
