"""``Prompt.create()`` for a name the server already has, and the name lookup it relies on.

``Prompt(PromptTemplate(name=...))`` looks the name up on the by-name route (the label route answers a name without
a label or version with HTTP 400). ``create()`` sends the create-draft request when the server answers that the name
does not exist, and when the lookup gets no usable answer (a transport failure, 429 or 5xx). A found name, or a name
the server holds more than once, raises ``TemplateAlreadyExists``, and any other failure of the lookup (a denial, a
refused plain-http request) is raised as it is. A duplicate refusal from create-draft is raised as ``TemplateAlreadyExists`` too, whichever field of
the error body carries its code, or when the body carries only the server's message for it.

The server here is a fake transport that answers by method and path. Every request the SDK tries to send, a refused
one included, is recorded at ``HttpClient.request``.
"""

from __future__ import annotations

import json
from concurrent.futures import Future
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse

import pytest
import requests
from requests_futures.sessions import FuturesSession

import fi.prompt.client as prompt_client
from fi.api.auth import HttpClient
from fi.prompt import ModelConfig, Prompt, PromptTemplate
from fi.utils.errors import InvalidAuthError, SDKException, TemplateAlreadyExists
from fi.utils.routes import Routes

KEYS = dict(fi_api_key="synthetic-api-key", fi_secret_key="synthetic-secret-key", fi_base_url="https://api.example.test")
NAME = "support-reply"
EXISTING_ID = "5f0c2a6e-3b7d-4c1e-9a2f-000000000001"
NEW_ID = "5f0c2a6e-3b7d-4c1e-9a2f-000000000002"

LABEL_PATH = "/" + Routes.prompt_label_get_by_name.value
BY_NAME_PATH = "/" + Routes.get_template_by_name.value
CREATE_PATH = "/" + Routes.create_template.value
DELETE_PATH = "/" + Routes.delete_template.value.format(template_id=EXISTING_ID)

ALREADY_EXISTS_TEXT = "A template with this name already exists."


def _bad_request(text: str) -> Dict[str, Any]:
    # The server's error envelope for gm.bad_request(text).
    return {"status": False, "type": "invalid_request_error", "code": "bad_request",
            "detail": text, "message": text, "error": text, "result": text}


def _found_template() -> Dict[str, Any]:
    return {
        "id": EXISTING_ID,
        "name": NAME,
        "version": "v1",
        "is_default": True,
        "variable_names": {},
        "prompt_config": [{"messages": [{"role": "user", "content": "Hello"}], "configuration": {"model": "gpt-4o-mini"}}],
    }


# The label route's answer to a name with neither a label nor a version, for a template that exists.
LABEL_REFUSES_NAME_ONLY = (400, _bad_request("Provide either 'version' or 'label'"))
NAME_FOUND = (200, _found_template())
NAME_NOT_FOUND = (400, _bad_request("Failed to retrieve template: No PromptTemplate matches the given query."))
CREATED = (200, {"status": True, "result": {"id": NEW_ID, "name": NAME, "template_version": "v1"}})


def _template() -> PromptTemplate:
    return PromptTemplate(name=NAME, messages=[{"role": "user", "content": "Hello"}])


class Server:
    """Answers each request by (method, path): a (status, body) pair, or an exception class that is raised."""

    def __init__(self) -> None:
        self.answers: Dict[Tuple[str, str], Any] = {}
        self.received: List[Tuple[str, str, Dict[str, Any]]] = []
        self.attempts: List[Tuple[str, str]] = []

    def respond(self, method: str, url: str, params=None) -> Future:
        path = urlparse(url).path
        self.received.append((method, path, dict(params or {})))
        answer = self.answers.get((method, path), (404, {"detail": "Not found."}))
        if isinstance(answer, type) and issubclass(answer, BaseException):
            raise answer("connection reset")
        status, body = answer
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        response.encoding = "utf-8"
        response.request = requests.Request(method, url, params=params).prepare()
        response.url = response.request.url
        future: Future = Future()
        future.set_result(response)
        return future

    def creates(self) -> int:
        return sum(1 for attempt in self.attempts if attempt == ("POST", CREATE_PATH))


@pytest.fixture
def server(monkeypatch):
    fake = Server()
    original = HttpClient.request

    def attempt(self, config, response_handler=None):
        fake.attempts.append((config.method.value, urlparse(config.url).path))
        return original(self, config, response_handler)

    monkeypatch.setattr(HttpClient, "request", attempt)
    monkeypatch.setattr(
        FuturesSession,
        "request",
        lambda session, method=None, url=None, params=None, **kwargs: fake.respond(method, url, params),
    )
    # Transport failures are retried with a pause; the pause is not part of what is tested.
    monkeypatch.setattr("fi.api.auth.time.sleep", lambda seconds: None)
    monkeypatch.delenv("FI_ALLOW_INSECURE_HTTP", raising=False)
    return fake


def test_create_of_an_existing_name_raises_and_sends_no_create(server):
    server.answers = {
        ("GET", LABEL_PATH): LABEL_REFUSES_NAME_ONLY,
        ("GET", BY_NAME_PATH): NAME_FOUND,
        ("POST", CREATE_PATH): CREATED,
    }

    for _ in range(2):  # the same name twice, each time with a fresh client
        prompt = Prompt(_template(), **KEYS)
        with pytest.raises(TemplateAlreadyExists) as error:
            prompt.create()
        assert error.value.template_name == NAME
        assert str(prompt.template.id) == EXISTING_ID

    assert server.creates() == 0, server.attempts
    assert [(method, path) for method, path, _ in server.received] == [("GET", BY_NAME_PATH)] * 2
    assert all(params == {"name": NAME} for _, _, params in server.received)


def test_create_of_a_new_name_looks_it_up_by_name_and_creates_it_once(server):
    server.answers = {
        ("GET", LABEL_PATH): LABEL_REFUSES_NAME_ONLY,
        ("GET", BY_NAME_PATH): NAME_NOT_FOUND,
        ("POST", CREATE_PATH): CREATED,
    }

    prompt = Prompt(_template(), **KEYS)
    assert prompt.create() is prompt

    assert server.creates() == 1, server.attempts
    assert str(prompt.template.id) == NEW_ID
    assert prompt.template.version == "v1"
    # One lookup when the client is built, one more by create() just before it sends.
    assert [(method, path) for method, path, _ in server.received] == [
        ("GET", BY_NAME_PATH),
        ("GET", BY_NAME_PATH),
        ("POST", CREATE_PATH),
    ]


LOOKUP_FAILURES = {
    "unauthenticated": ((401, {"detail": "Authentication credentials were not provided."}), InvalidAuthError),
    "denied": ((403, {"detail": "forbidden"}), InvalidAuthError),
    "other-bad-request": ((400, _bad_request("Failed to retrieve template: invalid workspace")), SDKException),
}

# The by-name route's answer for a name that more than one template already has.
NAME_HELD_TWICE = (
    400,
    _bad_request("Failed to retrieve template: get() returned more than one PromptTemplate -- it returned 2!"),
)


@pytest.mark.parametrize("failure", list(LOOKUP_FAILURES), ids=list(LOOKUP_FAILURES))
def test_a_failed_lookup_is_raised_by_create_and_nothing_is_created(server, failure):
    answer, expected = LOOKUP_FAILURES[failure]
    server.answers = {("GET", BY_NAME_PATH): answer, ("POST", CREATE_PATH): CREATED}

    prompt = Prompt(_template(), **KEYS)  # the constructor raises nothing
    assert prompt.template.id is None

    with pytest.raises(expected) as error:
        prompt.create()

    assert not isinstance(error.value, TemplateAlreadyExists)
    assert server.creates() == 0, server.attempts
    assert prompt.template.id is None


NO_ANSWER = {
    "server-error": (500, {"detail": "server error"}),
    "unavailable": (503, {"detail": "try again"}),
    "too-many-requests": (429, {"detail": "slow down"}),
    "connection-error": requests.ConnectionError,
    "timeout": requests.ReadTimeout,
}


@pytest.mark.parametrize("failure", list(NO_ANSWER), ids=list(NO_ANSWER))
def test_a_lookup_that_gets_no_answer_does_not_stop_the_create(server, monkeypatch, failure):
    server.answers = {("GET", BY_NAME_PATH): NO_ANSWER[failure], ("POST", CREATE_PATH): CREATED}
    warnings: List[str] = []
    monkeypatch.setattr(prompt_client.logger, "warning", lambda message, *args: warnings.append(message % args))

    prompt = Prompt(_template(), **KEYS).create()

    assert str(prompt.template.id) == NEW_ID
    assert server.creates() == 1, server.attempts
    assert NAME in warnings[-1] and "without the check" in warnings[-1]


def test_the_server_refuses_a_name_it_has_when_the_lookup_got_no_answer(server):
    server.answers = {
        ("GET", BY_NAME_PATH): NO_ANSWER["unavailable"],
        ("POST", CREATE_PATH): (400, {"status": False, "code": "TEMPLATE_ALREADY_EXIST", "message": ALREADY_EXISTS_TEXT}),
    }

    with pytest.raises(TemplateAlreadyExists) as error:
        Prompt(_template(), **KEYS).create()
    assert error.value.template_name == NAME


def test_create_of_a_name_held_more_than_once_raises_template_already_exists(server):
    server.answers = {("GET", BY_NAME_PATH): NAME_HELD_TWICE, ("POST", CREATE_PATH): CREATED}

    prompt = Prompt(_template(), **KEYS)  # the constructor raises nothing
    with pytest.raises(TemplateAlreadyExists) as error:
        prompt.create()

    assert error.value.template_name == NAME
    assert server.creates() == 0, server.attempts
    assert prompt.template.id is None


def test_the_constructor_does_not_report_a_failed_lookup_as_not_found(server, monkeypatch):
    server.answers = {("GET", BY_NAME_PATH): (403, {"detail": "forbidden"})}
    warnings: List[str] = []
    # The SDK logger does not propagate to the root logger, so caplog cannot see it.
    monkeypatch.setattr(prompt_client.logger, "warning", lambda message, *args: warnings.append(message % args))

    Prompt(_template(), **KEYS)

    assert any("InvalidAuthError" in warning for warning in warnings), warnings
    assert not any("not found" in warning.lower() for warning in warnings), warnings


OWN = [{"role": "user", "content": "my text"}]
OWN_MODEL = ModelConfig(model_name="gpt-4o", temperature=0.1)


def _contents(prompt) -> list:
    return [message["content"] if isinstance(message, dict) else message.content for message in prompt.template.messages]


def test_the_text_in_the_code_is_kept_when_the_server_has_the_name(server, monkeypatch):
    server.answers = {("GET", BY_NAME_PATH): NAME_FOUND, ("GET", LABEL_PATH): NAME_FOUND}
    warnings: List[str] = []
    monkeypatch.setattr(prompt_client.logger, "warning", lambda message, *args: warnings.append(message % args))
    template = PromptTemplate(name=NAME, messages=OWN, model_configuration=OWN_MODEL)

    prompt = Prompt(template, **KEYS)

    assert _contents(prompt) == ["my text"]
    assert prompt.template.model_configuration == OWN_MODEL
    assert (str(prompt.template.id), prompt.template.version) == (EXISTING_ID, "v1")
    assert len(warnings) == 1 and "open()" in warnings[0], warnings
    assert (template.id, template.version) == (None, None)  # it can be used with other keys

    # What the warning says: open() loads the stored prompt, and only once.
    assert _contents(prompt.open()) == ["Hello"]
    sent = len(server.received)
    assert _contents(prompt.open()) == ["Hello"]
    assert len(server.received) == sent


def test_model_settings_without_messages_are_kept_too(server):
    server.answers = {("GET", BY_NAME_PATH): NAME_FOUND}
    prompt = Prompt(PromptTemplate(name=NAME, model_configuration=OWN_MODEL), **KEYS)
    assert (prompt.template.model_configuration, prompt.template.messages) == (OWN_MODEL, [])
    assert str(prompt.template.id) == EXISTING_ID


def test_a_template_with_only_a_name_loads_the_stored_prompt(server):
    server.answers = {("GET", BY_NAME_PATH): NAME_FOUND}
    prompt = Prompt(PromptTemplate(name=NAME), **KEYS)
    assert _contents(prompt) == ["Hello"]
    assert prompt.open() is prompt
    assert len(server.received) == 1


def test_a_refused_plain_http_lookup_is_raised_by_create_and_no_create_is_tried(server):
    server.answers = {("GET", BY_NAME_PATH): NAME_NOT_FOUND, ("POST", CREATE_PATH): CREATED}
    keys = dict(KEYS, fi_base_url="http://api.example.test")

    prompt = Prompt(_template(), allow_insecure_http=False, **keys)  # the constructor raises nothing
    with pytest.raises(ValueError) as error:
        prompt.create()

    assert getattr(error.value, "code", None) == "insecure_http_origin"
    assert server.creates() == 0, server.attempts
    assert server.received == []


DUPLICATE_REFUSALS = {
    # The current envelope: the code at the top level, the result a plain message.
    "top-level-code": {"status": False, "type": "invalid_request_error", "code": "TEMPLATE_ALREADY_EXIST",
                       "message": ALREADY_EXISTS_TEXT, "result": ALREADY_EXISTS_TEXT},
    # A dict result that carries the code and the name, under another top-level code.
    "result-error-code": {"status": False, "code": "bad_request",
                          "result": {"error_code": "TEMPLATE_ALREADY_EXIST", "message": ALREADY_EXISTS_TEXT, "name": NAME}},
    # The older body, here without a name: create() names the template it was asked to create.
    "legacy-error-code": {"error_code": "TEMPLATE_ALREADY_EXIST"},
    # Only the message text, under the default code for a bad request.
    "message-only": {"status": False, "code": "invalid", "message": ALREADY_EXISTS_TEXT, "result": ALREADY_EXISTS_TEXT},
}


@pytest.mark.parametrize("body", list(DUPLICATE_REFUSALS), ids=list(DUPLICATE_REFUSALS))
def test_a_duplicate_refusal_from_create_draft_raises_template_already_exists(server, body):
    server.answers = {("GET", BY_NAME_PATH): NAME_NOT_FOUND, ("POST", CREATE_PATH): (400, DUPLICATE_REFUSALS[body])}

    prompt = Prompt(_template(), **KEYS)
    with pytest.raises(TemplateAlreadyExists) as error:
        prompt.create()

    assert error.value.template_name == NAME
    assert server.creates() == 1, server.attempts
    assert prompt.template.id is None


def test_delete_template_by_name_looks_the_name_up_by_name_and_deletes_that_id(server):
    server.answers = {
        ("GET", LABEL_PATH): LABEL_REFUSES_NAME_ONLY,
        ("GET", BY_NAME_PATH): NAME_FOUND,
        ("DELETE", DELETE_PATH): (204, {}),
    }

    assert Prompt.delete_template_by_name(NAME, **KEYS) is True

    assert [(method, path) for method, path, _ in server.received] == [("GET", BY_NAME_PATH), ("DELETE", DELETE_PATH)]
    assert server.received[0][2] == {"name": NAME}


def test_delete_template_by_name_sends_no_delete_when_the_lookup_returns_no_id(server):
    found_without_id = {key: value for key, value in _found_template().items() if key != "id"}
    server.answers = {("GET", BY_NAME_PATH): (200, found_without_id), ("DELETE", DELETE_PATH): (204, {})}

    with pytest.raises(SDKException) as error:
        Prompt.delete_template_by_name(NAME, **KEYS)

    assert type(error.value) is SDKException
    assert "returned no id" in str(error.value)
    assert [method for method, _ in server.attempts] == ["GET"], server.attempts
    assert [(method, path) for method, path, _ in server.received] == [("GET", BY_NAME_PATH)]
