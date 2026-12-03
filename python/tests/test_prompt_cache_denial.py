"""A cached prompt is never served after the server refuses it.

``Prompt.get_template_by_name`` keeps a stale copy for when a refetch gets no usable answer. A 401/403 (access
lost) or 404 (template deleted) is an answer: it removes the cached copy and the error reaches the caller, on
every later call too. Only a connection error, timeout, 429 or 5xx falls back to the stale copy.
"""

import uuid

import pytest
import requests

import fi.prompt.client as prompt_client
from fi.api.auth import APIKeyAuth
from fi.prompt import Prompt
from fi.prompt.cache import prompt_cache
from fi.prompt.types import PromptTemplate
from fi.utils.errors import InvalidAuthError, SDKException, TemplateNotFound
from fi.utils.routes import Routes

KEYS = dict(fi_api_key="key-a", fi_secret_key="secret-a", fi_base_url="https://api.example.test")
TEMPLATE_ID = uuid.UUID("12077000-0000-0000-0000-000000000001")


def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} error", response=response)


DENIALS = {
    "403": lambda: InvalidAuthError(),
    "404": lambda: TemplateNotFound("support"),
    "401": lambda: http_error(401),
    "404-raw": lambda: http_error(404),
}
TRANSIENT = {
    "connection": lambda: requests.ConnectionError("connection reset"),
    "timeout": lambda: requests.Timeout("read timed out"),
    "429": lambda: http_error(429),
    "503": lambda: http_error(503),
}
LOOKUPS = {
    "label": dict(label="production"),
    "version": dict(version="v2"),
    "default": {},
}


class Server:
    """Answers APIKeyAuth.request: a template while ``failure`` is None, else raises a new ``failure()``."""

    def __init__(self):
        self.failure = None
        self.calls = []

    def request(self, client, config, response_handler=None):
        self.calls.append((config.url.rsplit("/", 2)[-2], dict(config.params or {})))
        if self.failure is not None:
            raise self.failure()
        # With an id, Prompt(template=...) uses the template as given and fetches nothing more.
        return PromptTemplate(id=TEMPLATE_ID, name="support", version="v2")


@pytest.fixture
def server(monkeypatch):
    fake = Server()
    monkeypatch.setattr(APIKeyAuth, "request", lambda self, config, response_handler=None: fake.request(self, config, response_handler))
    monkeypatch.setattr(prompt_cache, "_store", {})
    return fake


def expire_cache():
    for item in prompt_cache._store.values():
        item.expiry = 0


def fetch(lookup):
    return Prompt.get_template_by_name("support", **LOOKUPS[lookup], **KEYS)


@pytest.mark.parametrize("lookup", LOOKUPS)
@pytest.mark.parametrize("denial", DENIALS)
def test_a_refusal_after_expiry_raises_and_drops_the_cached_prompt(server, lookup, denial):
    assert fetch(lookup).template.name == "support"
    assert len(prompt_cache._store) == 1
    expire_cache()
    server.failure = DENIALS[denial]
    expected = type(server.failure())

    for _ in range(2):  # consecutive refusals: none of them serves the old prompt
        with pytest.raises(expected):
            fetch(lookup)
    assert prompt_cache._store == {}


@pytest.mark.parametrize("lookup", LOOKUPS)
@pytest.mark.parametrize("failure", TRANSIENT)
def test_a_fetch_with_no_answer_still_serves_the_stale_prompt(server, lookup, failure, monkeypatch):
    first = fetch(lookup).template
    expire_cache()
    server.failure = TRANSIENT[failure]
    warnings = []
    # The SDK logger does not propagate to the root logger, so caplog cannot see it.
    monkeypatch.setattr(prompt_client.logger, "warning", lambda message, *args: warnings.append(message % args))

    served = fetch(lookup)

    assert served.template == first
    assert len(warnings) == 1 and "stale cached template" in warnings[0]
    assert len(prompt_cache._store) == 1


@pytest.mark.parametrize(
    "failure",
    [lambda: http_error(400), lambda: SDKException("Bad request – please verify request body.")],
    ids=["http-400", "sdk-400"],
)
def test_other_refusals_raise_instead_of_serving_the_stale_prompt(server, failure):
    fetch("label")
    expire_cache()
    server.failure = failure
    with pytest.raises(type(failure())):
        fetch("label")


def test_a_denied_production_label_does_not_fall_back_to_the_default_version(server):
    server.failure = InvalidAuthError
    with pytest.raises(InvalidAuthError):
        fetch("default")
    assert [params.get("label") for _, params in server.calls] == ["production"]


def test_a_missing_production_label_still_falls_back_to_the_default_version(server):
    answers = iter([TemplateNotFound("Label 'production'"), None])

    def request(client, config, response_handler=None):
        server.calls.append((config.url, dict(config.params or {})))
        answer = next(answers)
        if answer is not None:
            raise answer
        return PromptTemplate(id=TEMPLATE_ID, name="support", version="v1")

    server.request = request

    assert fetch("default").template.version == "v1"
    assert len(server.calls) == 2
    assert server.calls[0][0].endswith(Routes.prompt_label_get_by_name.value)
    assert server.calls[1][0].endswith(Routes.get_template_by_name.value)
    assert "label" not in server.calls[1][1]
