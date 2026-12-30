"""Code written for version 0.9.0 that later names and lookups of this package must not stop."""

import asyncio

import pytest

from fi.platform import AsyncClient, Client
from fi.platform.resources.gateway import AsyncGateway, Gateway
from fi.prompt import Prompt
from fi.prompt.types import PromptTemplate
from fi.utils.errors import TemplateNotFound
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


@pytest.mark.parametrize("label,assigned", [(None, ["Staging"]), ("Production", ["Staging", "Production"])])
def test_a_label_given_before_create_waits_for_the_first_commit(monkeypatch, label, assigned):
    asked, labels = [], []

    def request(self, config, **kwargs):
        asked.append(config.url)
        if config.url.endswith(Routes.get_template_by_name.value):
            raise TemplateNotFound("greeting")
        if config.method.value == "GET":
            return {"results": [{"template_version": "v1", "is_draft": not labels}]}
        return {"id": "t-1", "name": "greeting", "template_version": "v1"}

    monkeypatch.setattr(Prompt, "request", request)
    monkeypatch.setattr(Prompt, "_assign_label_by_name", lambda self, name, **kwargs: labels.append(name))
    prompt = Prompt(
        template=PromptTemplate(name="greeting", messages=[{"role": "user", "content": "hi"}]),
        fi_api_key="k", fi_secret_key="s", fi_base_url=KEYS["base_url"],
    )
    asked.clear()
    assert prompt.assign_label("Staging") == {"detail": "Label will be assigned after commit", "queued": True}
    # The server is not asked for a template that it does not have.
    assert asked == []
    prompt.create(label=label)
    assert labels == []
    prompt.commit_current_version()
    assert labels == assigned
