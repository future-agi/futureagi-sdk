"""A cached prompt is never served after the server refuses it.

``Prompt.get_template_by_name`` keeps a stale copy for when a refetch gets no usable answer. A 401/403 (access
lost) or 404 (template deleted) is an answer: it removes the cached copy and the error reaches the caller, on
every later call too. Only a connection error, timeout, 429 or 5xx falls back to the stale copy.
"""

import json
import uuid
from concurrent.futures import Future

import pytest
import requests
from requests_futures.sessions import FuturesSession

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
    served.template.messages.append({"role": "system", "content": "local edit"})
    assert fetch(lookup).template.messages == []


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


# --------------------------------------------------- real responses through the transport


def _real_response(url, params, status, body):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    response.encoding = "utf-8"
    response.request = requests.Request("GET", url, params=params).prepare()
    response.url = response.request.url
    return response


def _bad_request(text):
    # The server's error envelope for gm.bad_request(text).
    return {"status": False, "type": "invalid_request_error", "code": "bad_request",
            "detail": text, "message": text, "error": text, "result": text}


def _seed_expired(lookup):
    client = APIKeyAuth(fi_api_key=KEYS["fi_api_key"], fi_secret_key=KEYS["fi_secret_key"], fi_base_url=KEYS["fi_base_url"])
    try:
        key = f"{prompt_cache.make_key('support', **LOOKUPS[lookup])}|scope:{prompt_client._template_cache_scope(client)}"
    finally:
        client.close()
    prompt_cache.set(key, PromptTemplate(id=TEMPLATE_ID, name="support", version="v2"), ttl_sec=-1)
    return key


@pytest.mark.parametrize(
    "lookup, answers",
    [
        # Default lookup of a deleted template: production is 404, the fallback route answers 400.
        ("default", [(404, {"detail": "Not found."}), (400, _bad_request("Failed to retrieve template: No PromptTemplate matches the given query."))]),
        # A deleted pinned version.
        ("version", [(400, _bad_request("No version 'v2' found for this template"))]),
    ],
    ids=["deleted-template", "deleted-version"],
)
def test_a_deleted_template_or_version_from_the_server_drops_the_cached_copy(monkeypatch, lookup, answers):
    monkeypatch.setattr(prompt_cache, "_store", {})
    key = _seed_expired(lookup)
    queue = list(answers)
    seen = []

    def request(self, method, url, params=None, **kwargs):
        seen.append(dict(params or {}))
        status, body = queue.pop(0)
        future = Future()
        future.set_result(_real_response(url, params, status, body))
        return future

    monkeypatch.setattr(FuturesSession, "request", request)

    with pytest.raises(TemplateNotFound):
        fetch(lookup)
    assert key not in prompt_cache._store
    assert queue == [] and len(seen) == len(answers)


def test_the_generic_retrieve_failure_is_not_a_not_found(monkeypatch):
    """The fallback route puts "Failed to retrieve template" on every error it catches; alone it is not a 404."""
    monkeypatch.setattr(prompt_cache, "_store", {})

    def request(self, method, url, params=None, **kwargs):
        future = Future()
        future.set_result(_real_response(url, params, 400, _bad_request("Failed to retrieve template: database is busy")))
        return future

    monkeypatch.setattr(FuturesSession, "request", request)
    with pytest.raises(SDKException) as error:
        fetch("version")
    assert type(error.value) is SDKException
