"""Prompt messages with content parts, refusals of the class-level calls, and the README's second version."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from fi.prompt import AssistantMessage, ModelConfig, Prompt, PromptTemplate, SystemMessage, UserMessage
from fi.prompt import client as prompt_client
from fi.utils.errors import InvalidAuthError, SDKException, TemplateNotFound

KEYS = {"fi_api_key": "k", "fi_secret_key": "s", "fi_base_url": "https://api.example.test"}
PARTS = [{"type": "text", "text": "See {{topic}}"}, {"type": "image_url", "image_url": {"url": "https://e.test/a.png"}}]


@pytest.mark.parametrize("message", [UserMessage, SystemMessage, AssistantMessage])
def test_a_message_takes_text_or_content_parts(message):
    assert message(content=PARTS).content == PARTS
    assert message(content=" hi ").content == "hi"
    for empty in ("  ", []):
        with pytest.raises(ValueError, match="cannot be empty"):
            message(content=empty)


def test_the_variables_of_content_parts_are_found():
    assert UserMessage(content=PARTS).variable_names == ["topic"]
    assert PromptTemplate(name="a", messages=[UserMessage(content=PARTS)]).variable_names == {"topic": []}


def test_a_template_takes_the_optional_fields_as_none():
    template = PromptTemplate(name=None, messages=None, model_configuration=None)
    assert (template.name, template.messages, template.model_configuration) == (None, None, None)


def test_a_forced_tool_is_accepted():
    choice = {"type": "function", "function": {"name": "lookup"}}
    assert ModelConfig(tool_choice=choice).tool_choice == choice


def _answer(monkeypatch, status, body):
    sent = []

    def send(self, method, url, headers, params, payload, data, files, timeout):
        sent.append((method, url, payload))
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        response.url = url
        response.request = requests.Request(method, url).prepare()
        return response

    monkeypatch.setattr("fi.api.auth.HttpClient._send", send)
    return sent


@pytest.mark.parametrize(
    "call",
    [
        lambda: Prompt.list_templates(**KEYS),
        lambda: Prompt.get_template_labels(template_name="a", **KEYS),
        lambda: Prompt.set_default_version(template_name="a", version="v9", **KEYS),
    ],
    ids=["list_templates", "get_template_labels", "set_default_version"],
)
def test_a_refusal_is_raised_and_not_returned(monkeypatch, call):
    _answer(monkeypatch, 401, {"status": False, "message": "Invalid API key or secret key"})
    with pytest.raises(InvalidAuthError):
        call()
    _answer(monkeypatch, 400, {"status": False, "message": "No version 'v9' found"})
    with pytest.raises((SDKException, requests.HTTPError)):
        call()
    _answer(monkeypatch, 200, {"status": True, "result": []})
    assert call() == {"status": True, "result": []}


def test_create_sends_the_description(monkeypatch):
    monkeypatch.setattr(Prompt, "_fetch_template_by_name", _not_found)
    sent = _answer(monkeypatch, 200, {"result": {"id": "00000000-0000-4000-8000-000000000001", "name": "a"}})
    Prompt(PromptTemplate(name="a", description="Refund answers"), **KEYS).create()
    assert sent[0][2]["description"] == "Refund answers"


def test_create_without_a_model_configuration_says_so(monkeypatch):
    monkeypatch.setattr(Prompt, "_fetch_template_by_name", _not_found)
    with pytest.raises(ValueError, match="model_configuration"):
        Prompt(PromptTemplate(name="a", model_configuration=None), **KEYS).create()


def _not_found(self, name):
    raise TemplateNotFound(name)


def test_an_exhausted_fallback_chain_names_the_template_once(monkeypatch):
    def missing(client, config, response_handler=None):
        raise TemplateNotFound("a")

    monkeypatch.setattr(prompt_client, "_scoped_request", missing)
    with pytest.raises(TemplateNotFound) as error:
        Prompt.get_template_by_name("a", environment="canary", fallback_selector={"label": "beta"}, **KEYS)
    assert error.value.template_name == "a"
    assert str(error.value).startswith("Prompt template 'a' could not be resolved")


@pytest.mark.parametrize("readme", ["README.md", "../README.md"])
def test_the_readme_opens_a_draft_before_it_commits_the_second_version(monkeypatch, readme):
    """Run the README's prompt example against a server that keeps drafts and commits apart."""
    text = (Path(__file__).resolve().parents[1] / readme).read_text(encoding="utf-8")
    [example] = [code for code in re.findall(r"^```python\n(.*?)^```", text, re.S | re.M) if "variant-b" in code and "create_label" in code]
    versions = {}
    labels = {}

    def newest(self):
        self.template.version = f"v{len(versions) + 1}"
        versions[self.template.version] = "draft"

    def create(self, *, label=None):
        self.template.id = "00000000-0000-4000-8000-000000000001"
        newest(self)
        return self

    def assign(self, name, *, version=None):
        assert versions[version] == "committed"
        labels[name] = version

    def request(self, config, response_handler=None):
        assert config.url.endswith("/commit/")
        versions[config.json["version_name"]] = "committed"

    monkeypatch.setattr(Prompt, "__init__", lambda self, template: vars(self).update(
        template=template, _base_url="", _pending_labels=[], _resolved_label=None))
    monkeypatch.setattr(Prompt, "create", create)
    monkeypatch.setattr(Prompt, "_create_new_draft", newest)
    monkeypatch.setattr(Prompt, "_current_version_is_draft", lambda self: versions[self.template.version] == "draft")
    monkeypatch.setattr(Prompt, "request", request)
    monkeypatch.setattr(Prompt, "create_label", lambda self, name: SimpleNamespace(name=name))
    monkeypatch.setattr(Prompt, "_assign_label_by_name", assign)

    exec(compile(example, readme, "exec"), {})

    assert versions == {"v1": "committed", "v2": "committed"}
    assert labels == {"Production": "v1", "variant-a": "v1", "variant-b": "v2"}
