"""A cached prompt is never served after the server refuses it.

``Prompt.get_template_by_name`` caches a template for its TTL, and the next call fetches it again. A 401/403 (access
lost) or 404 (template deleted) is an answer: that call removes the cached copy and raises the error. Only a
connection error, timeout, 429 or 5xx is answered with the cached copy.

With ``refresh_in_background=True`` a call during one more TTL answers with the cached copy at once and a cache worker
fetches the template again. After a refusal the worker removes the cached copy, and every later call fetches and raises
the error.
"""

import json
import time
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


def wait_for_refreshes(timeout=5.0):
    """Wait until no cache worker is fetching a template; fail after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        with prompt_cache._lock:
            busy = set(prompt_cache._refreshing_keys)
        if not busy:
            return
        if time.monotonic() > deadline:
            pytest.fail(f"template refresh still running after {timeout}s: {busy}")
        time.sleep(0.01)


@pytest.fixture
def server(monkeypatch):
    fake = Server()
    monkeypatch.setattr(APIKeyAuth, "request", lambda self, config, response_handler=None: fake.request(self, config, response_handler))
    monkeypatch.setattr(prompt_cache, "_store", {})
    yield fake
    wait_for_refreshes()


def expire_cache():
    """Expire every cached template a second ago, well within the TTL in which a background refresh still serves it."""
    for item in prompt_cache._store.values():
        item.expiry = time.time() - 1


def fetch(lookup, **options):
    return Prompt.get_template_by_name("support", **LOOKUPS[lookup], **options, **KEYS)


@pytest.mark.parametrize("lookup", LOOKUPS)
@pytest.mark.parametrize("denial", DENIALS)
def test_a_refusal_after_expiry_is_raised_at_once_and_drops_the_cached_prompt(server, lookup, denial):
    fetch(lookup)
    expire_cache()
    server.failure = DENIALS[denial]

    with pytest.raises(type(server.failure())):
        fetch(lookup)
    assert prompt_cache._store == {}


@pytest.mark.parametrize("lookup", LOOKUPS)
@pytest.mark.parametrize("failure", TRANSIENT)
def test_a_fetch_after_expiry_with_no_answer_returns_the_cached_prompt_and_says_so(server, warnings, lookup, failure):
    first = fetch(lookup).template
    expire_cache()
    server.failure = TRANSIENT[failure]

    for asked in (1, 2):  # each call asks the server again
        before = len(server.calls)
        assert fetch(lookup).template == first
        assert len(server.calls) == before + 1
        assert len(warnings) == asked and "stale cached template 'support'" in warnings[-1]

    server.failure = None
    fetch(lookup)
    assert len(warnings) == 2 and not next(iter(prompt_cache._store.values())).is_stale()


@pytest.mark.parametrize("lookup", LOOKUPS)
@pytest.mark.parametrize("denial", DENIALS)
def test_a_refusal_of_a_background_refresh_drops_the_cached_prompt_and_later_calls_raise(server, lookup, denial):
    first = fetch(lookup).template
    assert first.name == "support"
    assert len(prompt_cache._store) == 1
    expire_cache()
    server.failure = DENIALS[denial]
    expected = type(server.failure())

    # The call after expiry answers with the cached copy; the refresh it starts gets the refusal.
    assert fetch(lookup, refresh_in_background=True).template == first
    wait_for_refreshes()
    assert prompt_cache._store == {}

    for _ in range(2):  # consecutive refusals: none of them serves the old prompt
        with pytest.raises(expected):
            fetch(lookup)
    assert prompt_cache._store == {}


@pytest.mark.parametrize("lookup", LOOKUPS)
@pytest.mark.parametrize("failure", TRANSIENT)
def test_a_background_refresh_with_no_answer_keeps_serving_the_stale_prompt(server, lookup, failure):
    first = fetch(lookup).template
    expire_cache()
    server.failure = TRANSIENT[failure]

    assert fetch(lookup, refresh_in_background=True).template == first
    wait_for_refreshes()
    assert len(prompt_cache._store) == 1

    before = len(server.calls)
    served = fetch(lookup, refresh_in_background=True)
    assert served.template == first
    wait_for_refreshes()
    assert len(server.calls) == before + 1  # each call after expiry asks the server again, on a worker
    assert len(prompt_cache._store) == 1
    served.template.messages.append({"role": "system", "content": "local edit"})
    assert fetch(lookup, refresh_in_background=True).template.messages == []


@pytest.mark.parametrize(
    "failure",
    [lambda: http_error(400), lambda: SDKException("Bad request – please verify request body.")],
    ids=["http-400", "sdk-400"],
)
def test_other_refusals_of_a_background_refresh_drop_the_stale_prompt_and_reach_the_next_call(server, failure):
    first = fetch("label").template
    expire_cache()
    server.failure = failure

    assert fetch("label", refresh_in_background=True).template == first
    wait_for_refreshes()
    assert prompt_cache._store == {}
    with pytest.raises(type(failure())):
        fetch("label")


@pytest.fixture
def warnings(monkeypatch):
    seen = []
    # The SDK logger does not propagate to the root logger, so caplog cannot see it.
    monkeypatch.setattr(prompt_client.logger, "warning", lambda message, *args: seen.append(message % args))
    monkeypatch.setattr(prompt_client, "_default_version_warned", set())
    return seen


def test_a_denied_production_label_does_not_fall_back_to_the_default_version(server):
    server.failure = InvalidAuthError
    with pytest.raises(InvalidAuthError):
        fetch("default")
    assert [params.get("label") for _, params in server.calls] == ["production"]


@pytest.mark.parametrize("options", [{}, {"allow_default_fallback": True}])
def test_the_servers_choice_is_asked_for_after_a_missing_label_but_not_after_a_denial(server, warnings, options):
    # A missing label: the server's choice is asked for. No version is used here, so nothing is logged.
    server.failure = lambda: TemplateNotFound("Label 'production'")
    with pytest.raises(TemplateNotFound):
        fetch("default", **options)  # the fake server answers every route with the failure
    assert [params for _, params in server.calls] == [{"name": "support", "label": "production"}, {"name": "support"}]
    assert warnings == []

    # A denial of the same lookup: raised as it is, the default version is not asked for, and nothing is logged.
    del server.calls[:]
    server.failure = InvalidAuthError
    with pytest.raises(InvalidAuthError):
        fetch("default", **options)
    assert [params.get("label") for _, params in server.calls] == ["production"]
    assert warnings == []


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


def _seed_expired(lookup, allow_default_fallback=True):
    client = APIKeyAuth(fi_api_key=KEYS["fi_api_key"], fi_secret_key=KEYS["fi_secret_key"], fi_base_url=KEYS["fi_base_url"])
    try:
        selector = LOOKUPS[lookup]
        key = prompt_client._template_cache_key(
            client, "support", selector.get("version"), selector.get("label"), allow_default_fallback
        )
    finally:
        client.close()
    prompt_cache.set(key, PromptTemplate(id=TEMPLATE_ID, name="support", version="v2"))
    prompt_cache._store[key].expiry = time.time() - 1
    return key


_DELETED = (400, _bad_request("Failed to retrieve template: No PromptTemplate matches the given query."))


@pytest.mark.parametrize(
    "lookup, options, answers",
    [
        # Default lookup of a deleted template: production is 404, the default version route answers 400.
        ("default", {}, [(404, {"detail": "Not found."}), _DELETED]),
        # The same for a caller who takes no other version: production is 404.
        ("default", {"allow_default_fallback": False}, [(404, {"detail": "Not found."})]),
        # A deleted pinned version.
        ("version", {}, [(400, _bad_request("No version 'v2' found for this template"))]),
    ],
    ids=["deleted-template", "deleted-template-no-default", "deleted-version"],
)
def test_a_deleted_template_or_version_from_the_server_drops_the_cached_copy(monkeypatch, lookup, options, answers):
    monkeypatch.setattr(prompt_cache, "_store", {})
    key = _seed_expired(lookup, **options)
    queue = list(answers)
    seen = []

    def request(self, method, url, params=None, **kwargs):
        seen.append(dict(params or {}))
        status, body = queue.pop(0)
        future = Future()
        future.set_result(_real_response(url, params, status, body))
        return future

    monkeypatch.setattr(FuturesSession, "request", request)

    # The call after expiry answers with the cached copy; the refresh it starts learns the template is gone.
    assert fetch(lookup, refresh_in_background=True, **options).template.version == "v2"
    wait_for_refreshes()
    assert key not in prompt_cache._store
    assert queue == [] and len(seen) == len(answers)

    queue.extend(answers)
    with pytest.raises(TemplateNotFound):
        fetch(lookup, **options)
    assert key not in prompt_cache._store
    assert queue == []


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


# The server's answer when no version of the template has the 'production' label.
_NO_PRODUCTION_LABEL = (400, _bad_request("No version found for label 'production'"))
_VERSION = {"id": str(TEMPLATE_ID), "name": "support", "version": "v1", "is_draft": False}
_PRODUCTION_LOOKUP = ("get-by-name", {"name": "support", "label": "production"})


def _serve(monkeypatch, answers):
    """Answer each request with the next ``(status, body)`` of ``answers``; return the ``(route, params)`` sent."""
    monkeypatch.setattr(prompt_cache, "_store", {})
    queue = list(answers)
    seen = []

    def request(self, method, url, params=None, **kwargs):
        seen.append((url.rstrip("/").rsplit("/", 1)[-1], dict(params or {})))
        status, body = queue.pop(0)
        future = Future()
        future.set_result(_real_response(url, params, status, body))
        return future

    monkeypatch.setattr(FuturesSession, "request", request)
    return seen


def test_the_servers_missing_label_answer_raises_for_a_caller_who_takes_no_other_version(monkeypatch):
    seen = _serve(monkeypatch, [_NO_PRODUCTION_LABEL])

    with pytest.raises(TemplateNotFound):
        fetch("default", allow_default_fallback=False)
    assert seen == [_PRODUCTION_LOOKUP]
    assert prompt_cache._store == {}


def test_the_servers_answer_that_the_template_is_gone_returns_the_fallback(monkeypatch):
    seen = _serve(monkeypatch, [(404, {"detail": "Not found."}), _DELETED])
    given = PromptTemplate(name="support", messages=[{"role": "system", "content": "Fallback prompt."}])

    assert fetch("default", fallback=given).template == given
    assert seen == [_PRODUCTION_LOOKUP, ("get-template-by-name", {"name": "support"})]
    assert prompt_cache._store == {}


@pytest.mark.parametrize("wrapped", [True, False])
@pytest.mark.parametrize("is_draft", [True, False])
def test_the_servers_missing_label_answer_fetches_the_servers_choice(monkeypatch, warnings, is_draft, wrapped):
    version = {**_VERSION, "is_draft": is_draft}
    seen = _serve(monkeypatch, [_NO_PRODUCTION_LABEL, (200, {"status": True, "result": version} if wrapped else version)])

    prompt = fetch("default")

    assert (prompt.template.id, prompt.template.version) == (TEMPLATE_ID, "v1")
    assert seen == [_PRODUCTION_LOOKUP, ("get-template-by-name", {"name": "support"})]
    # The version is used with a warning, which says so when it is an uncommitted draft.
    assert len(warnings) == 1 and "version 'v1' is used" in warnings[0], warnings
    assert ("uncommitted draft" in warnings[0]) is is_draft
    # Only the warning tells: the template has the fields it had before.
    assert "draft" not in " ".join(prompt.template.model_dump())


def test_a_bad_request_for_the_production_label_does_not_fall_back_to_the_default_version(monkeypatch):
    # Only an answer that the label or template does not exist leads to the default version; another 400 is raised.
    seen = _serve(monkeypatch, [(400, _bad_request("Invalid label name"))])

    with pytest.raises(SDKException) as error:
        fetch("default", allow_default_fallback=True)

    assert type(error.value) is SDKException
    assert seen == [_PRODUCTION_LOOKUP]
