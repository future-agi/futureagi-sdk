"""Code written for version 0.9.0 that later names and lookups of this package must not stop."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

import fi.prompt.client as prompt_client
from fi.platform import AsyncClient, Client
from fi.platform.resources.gateway import AsyncGateway, Gateway
from fi.prompt import Prompt
from fi.prompt.types import PromptTemplate
from fi.utils.errors import TemplateAlreadyExists, TemplateNotFound
from fi.utils.routes import Routes

KEYS = {"api_key": "k", "secret_key": "s", "base_url": "https://api.example.invalid"}


def _subclass(base, name, when):
    if when == "on the class":
        return type("Mine", (base,), {name: "mine"})

    class Mine(base):
        def __init__(self, *args, **kwargs):
            if when == "before super":
                setattr(self, name, "mine")
            super().__init__(*args, **kwargs)
            if when == "after super":
                setattr(self, name, "mine")

    return Mine


@pytest.mark.parametrize("when", ["before super", "after super", "on the class"])
@pytest.mark.parametrize("base,name", [
    (Client, "insights"), (Client, "fleet"), (AsyncClient, "insights"), (AsyncClient, "fleet"),
    (Gateway, "keys"), (Gateway, "mcp_registry"), (AsyncGateway, "keys"), (AsyncGateway, "mcp_registry"),
    (Prompt, "last_generation_id"),
])
def test_the_value_of_a_subclass_wins(base, name, when):
    mine = _subclass(base, name, when)
    if base in (Gateway, AsyncGateway):
        client = mine(None)
    elif base is Prompt:
        client = mine(fi_api_key="k", fi_secret_key="s", fi_base_url=KEYS["base_url"])
    else:
        client = mine(**KEYS)
    assert getattr(client, name) == "mine"
    # Closing the client does not touch what is not its own.
    if isinstance(client, AsyncClient):
        asyncio.run(client.aclose())
    elif base not in (Gateway, AsyncGateway):
        client.close()
    assert getattr(client, name) == "mine"


def test_without_a_value_of_its_own_a_client_has_the_resources_of_the_package():
    with Client(**KEYS) as client:
        assert client.insights is client.insights
        assert type(client.insights).__name__ == "Insights"
        fleet = client.fleet
        assert client.fleet is fleet
        assert client.gateway.keys is client.gateway.api_keys
        assert client.gateway.mcp_registry is client.gateway.mcp
    assert "Insights" in Client.insights.__doc__


@pytest.mark.parametrize("base", [Client, AsyncClient])
def test_a_subclass_can_get_its_resources_after_it_was_made(base):
    class Mine:
        def __init__(self, transport):
            self.transport = transport

    class First(base):
        _resources = {**base._resources, "mine": Mine}

    class Later(base):
        pass

    class Child(Later):
        pass

    Later._resources = {**base._resources, "mine": Mine}
    for made in (First, Later, Child):
        client = made(**KEYS)
        assert isinstance(client.mine, Mine) and client.mine.transport is client._transport
        assert type(client.datasets) is type(base(**KEYS).datasets)
    # A new assignment counts, also over the one in the class body, and only for this class.
    First._resources = {"mine": Mine}
    assert not hasattr(First(**KEYS), "datasets")
    assert "mine" not in base._resources and not hasattr(base(**KEYS), "mine")


class _Server:
    """Creates prompts, except those in ``taken``, and keeps the labels that a commit assigns, by prompt name."""

    def __init__(self, monkeypatch):
        self.asked, self.labels, self.taken, self.stored = [], {}, set(), {}
        server = self

        def request(self, config, **kwargs):
            server.asked.append(config.url)
            if config.url.endswith(Routes.get_template_by_name.value):
                raise server.stored.get(config.params["name"]) or TemplateNotFound(config.params["name"])
            if config.method.value == "GET":
                return {"results": [{"template_version": "v1", "is_draft": True}]}
            if config.url.endswith(Routes.create_template.value):
                name = config.json["name"]
                if name in server.taken:
                    raise TemplateAlreadyExists(name)
                return {"id": f"id-{name}", "name": name, "template_version": "v1"}
            return {}

        def assign(self, label, **kwargs):
            server.labels.setdefault(self.template.name, []).append(label)

        monkeypatch.setattr(Prompt, "request", request)
        monkeypatch.setattr(Prompt, "_assign_label_by_name", assign)


@pytest.fixture
def server(monkeypatch):
    return _Server(monkeypatch)


def _new(name):
    return PromptTemplate(name=name, messages=[{"role": "user", "content": "hi"}])


def _prompt(template=None):
    return Prompt(template=template, fi_api_key="k", fi_secret_key="s", fi_base_url=KEYS["base_url"])


@pytest.mark.parametrize("label,assigned", [(None, ["Staging"]), ("Production", ["Staging", "Production"])])
def test_a_label_given_before_create_waits_for_the_first_commit(server, label, assigned):
    prompt = _prompt(_new("greeting"))
    server.asked.clear()
    assert prompt.assign_label("Staging") == {"detail": "Label will be assigned after commit", "queued": True}
    # The server is not asked for a template that it does not have.
    assert server.asked == []
    prompt.create(label=label)
    assert server.labels == {}
    prompt.commit_current_version()
    assert server.labels == {"greeting": assigned}


def test_the_label_of_a_refused_prompt_does_not_go_to_the_next_one(server):
    server.taken = {"checkout"}
    prompt, checkout = _prompt(), _new("checkout")
    prompt.template = checkout
    prompt.assign_label("Production")
    with pytest.raises(TemplateAlreadyExists):
        prompt.create()
    prompt.template = _new("trial")
    prompt.assign_label("Staging")
    prompt.create().commit_current_version()
    prompt.template = _new("without a label")
    prompt.create().commit_current_version()
    assert server.labels == {"trial": ["Staging"]}
    # The same object, created after the refusal, still has its label.
    server.taken = set()
    prompt.template = checkout
    prompt.create().commit_current_version()
    assert server.labels == {"trial": ["Staging"], "checkout": ["Production"]}


def test_two_prompts_labelled_before_either_is_created_keep_their_own_label(server):
    # Equal templates are two prompts all the same.
    prompt, first, second = _prompt(), _new("same"), _new("same")
    for template, label in ((first, "Production"), (second, "Staging")):
        prompt.template = template
        prompt.assign_label(label)
    second.name = "other"
    for template in (second, first):
        prompt.template = template
        prompt.create().commit_current_version()
    assert server.labels == {"other": ["Staging"], "same": ["Production"]}


def test_threads_that_share_a_client_keep_the_labels_of_their_prompts(server):
    prompt = _prompt()
    templates = [_new(f"p{number}") for number in range(40)]

    def label_and_create(number):
        # The template is the state of the client, so each thread holds the client for one step at a time.
        for step in (lambda: prompt.assign_label(f"l{number}"), prompt.create, prompt.commit_current_version):
            with turn:
                prompt.template = templates[number]
                step()

    turn = threading.Lock()
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(label_and_create, range(40)))
    assert server.labels == {f"p{number}": [f"l{number}"] for number in range(40)}


def test_a_create_that_another_thread_overtakes_keeps_its_own_label(server, monkeypatch):
    prompt, first, second = _prompt(), _new("first"), _new("second")
    prompt.template = first
    prompt.assign_label("Production")
    answer = Prompt.request

    def overtaken(self, config, **kwargs):
        if config.url.endswith(Routes.create_template.value):
            self.template = second  # another thread turns to its own prompt while the server creates this one
            self.assign_label("Staging")
        return answer(self, config, **kwargs)

    monkeypatch.setattr(Prompt, "request", overtaken)
    prompt.create()
    monkeypatch.setattr(Prompt, "request", answer)
    assert first.id == "id-first" and second.id is None
    for template in (first, second):
        prompt.template = template
        if template.id is None:
            prompt.create()
        prompt.commit_current_version()
    assert server.labels == {"first": ["Production"], "second": ["Staging"]}


def test_a_label_moves_to_the_prompt_that_open_finds(server, monkeypatch):
    server.stored = {"greeting": ConnectionError("no answer")}  # the constructor cannot tell whether it exists
    prompt = _prompt(_new("greeting"))
    prompt.assign_label("Staging")
    found = _new("greeting").model_copy(update={"id": "id-greeting", "version": "v1"})
    monkeypatch.setattr(prompt_client, "_fetch_template", lambda *args, **kwargs: found)
    prompt.open().commit_current_version()
    assert server.labels == {"greeting": ["Staging"]}
