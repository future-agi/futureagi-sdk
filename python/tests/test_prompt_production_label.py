"""``Prompt.get_template_by_name`` without a version or label, and its cache refresh.

Without a version or label the version labelled 'production' is fetched. When no version has that label,
the server chooses one, unless ``allow_default_fallback=False`` is passed, and one warning per prompt name says which.
A ``fallback`` template given by the caller is returned, with a warning, only when the server answers that the
template does not exist. The first call after the cache TTL fetches the template again. With
``refresh_in_background=True`` a call during one more TTL answers with the cached copy at once, and a cache worker
fetches the template again with the caller's keys, through a client of its own that it closes; a call made later
than that fetches in the foreground. Each call returns a deep copy of a cached template, and a
template a call fetches is cached as a deep copy, so changing a returned template changes nothing another call gets.
"""

import threading
import time
import uuid

import pytest
import requests

import fi.prompt.client as prompt_client
from fi.api.auth import APIKeyAuth
from fi.prompt import Prompt
from fi.prompt.cache import MAX_TTL_SEC, PromptCache, prompt_cache
from fi.prompt.types import PromptTemplate
from fi.utils.errors import InvalidAuthError, SDKException, TemplateNotFound
from fi.utils.routes import Routes

KEYS = dict(fi_api_key="key-a", fi_secret_key="secret-a", fi_base_url="https://api.example.test")
TEMPLATE_ID = uuid.UUID("00000000-0000-4000-8000-000000000002")


def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} error", response=response)


def missing_label():
    return TemplateNotFound("Label 'production'")


class Server:
    """Answers APIKeyAuth.request. ``production`` and ``default`` are the version each route answers with, or a
    function that returns the exception it raises. With ``gate`` set, each request first waits on it."""

    def __init__(self):
        self.production = "v2"
        self.default = "v1"
        self.default_is_draft = False
        self.gate = None
        self.calls = []  # (route, params, client)

    def request(self, client, config, response_handler=None):
        route = "default" if config.url.endswith(Routes.get_template_by_name.value) else "label"
        self.calls.append((route, dict(config.params or {}), client))
        if self.gate is not None:
            self.gate.wait(timeout=5)
        answer = self.default if route == "default" else self.production
        if callable(answer):
            raise answer()
        # With an id, Prompt(template=...) uses the template as given and fetches nothing more. Each answer is
        # built with lists and dicts of its own.
        template = PromptTemplate(
            id=TEMPLATE_ID,
            name="support",
            version=answer,
            messages=[{"role": "system", "content": "Served prompt."}],
            metadata={"labels": ["production"]},
        )
        template._is_draft = route == "default" and self.default_is_draft
        return template

    def routes(self):
        return [(route, params.get("label")) for route, params, _ in self.calls]


def wait_for_refreshes(cache=prompt_cache, timeout=5.0):
    """Wait until no cache worker is fetching a template; fail after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        with cache._lock:
            busy = set(cache._refreshing_keys)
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
    monkeypatch.setattr(prompt_client, "_default_version_warned", set())
    yield fake
    if fake.gate is not None:
        fake.gate.set()
    wait_for_refreshes()


@pytest.fixture
def warnings(monkeypatch):
    seen = []
    # The SDK logger does not propagate to the root logger, so caplog cannot see it.
    monkeypatch.setattr(prompt_client.logger, "warning", lambda message, *args: seen.append(message % args))
    return seen


def fetch(**options):
    return Prompt.get_template_by_name("support", **options, **KEYS)


def fetch_with_refresh(**options):
    return fetch(refresh_in_background=True, **options)


def expire_cache(cache=prompt_cache, past_window=False):
    """Expire every cached template a second ago, or, with ``past_window``, more than its TTL ago."""
    for item in cache._store.values():
        item.expiry = time.time() - 1 - (item.ttl_sec if past_window else 0)


# --------------------------------------------------- missing production label


@pytest.mark.parametrize("options", [{}, {"allow_default_fallback": True}, {"fallback": PromptTemplate(name="support")}])
def test_without_the_production_label_the_server_chooses_and_one_warning_says_so(server, warnings, options):
    server.production = missing_label

    prompt = fetch(ttl_sec=0, **options)

    assert prompt.template.version == "v1"
    assert server.routes() == [("label", "production"), ("default", None)]
    assert server.calls[1][1] == {"name": "support"}
    assert len(warnings) == 1, warnings
    for text in ("'support'", "version 'v1' is used", "assign_label_to_template_version", "version=", "label="):
        assert text in warnings[0]
    assert "draft" not in warnings[0]

    # Once per prompt name, however often it is fetched.
    fetch(ttl_sec=0, **options)
    Prompt.get_template_by_name("billing", **options, **KEYS)
    assert len(warnings) == 2 and "'billing'" in warnings[1], warnings


def test_the_warning_names_an_uncommitted_draft(server, warnings):
    server.production = missing_label
    server.default_is_draft = True

    assert fetch().template.version == "v1"
    assert len(warnings) == 1 and "This is an uncommitted draft and can change at any time; commit it" in warnings[0], warnings


def test_the_servers_choice_is_cached_and_a_later_label_wins(server, warnings):
    server.production = missing_label
    fetch()
    assert fetch().template.version == "v1" and len(server.calls) == 2

    server.production = "v2"
    expire_cache(past_window=True)
    assert fetch().template.version == "v2"
    assert len(warnings) == 1, warnings


@pytest.mark.parametrize("options", [{"allow_default_fallback": False}, {"fallback_chain": [{"label": "staging"}]}])
def test_a_caller_who_says_what_to_try_gets_no_other_version(server, warnings, options):
    server.production = missing_label

    with pytest.raises(TemplateNotFound):
        fetch(**options)

    assert "default" not in [route for route, _ in server.routes()]
    assert prompt_cache._store == {} and warnings == []


@pytest.mark.parametrize("named", [{"label": "staging"}, {"version": "v9"}, {"environment": "staging"}])
def test_a_named_version_or_label_that_does_not_exist_raises(server, warnings, named):
    server.production = missing_label  # the answer of the label route for every version and label

    with pytest.raises(TemplateNotFound):
        fetch(**named)

    assert len(server.calls) == 1 and server.calls[0][0] == "label"
    assert warnings == []


def test_open_adopts_the_servers_choice_with_the_same_warning(server, warnings):
    server.default = missing_label
    prompt = Prompt(PromptTemplate(name="support"), **KEYS)
    server.default = "v1"
    server.production = missing_label
    del warnings[:]

    try:
        assert prompt.open().template.version == "v1"
    finally:
        prompt.close()
    fetch()
    assert len(warnings) == 1 and "version 'v1' is used" in warnings[0], warnings


def test_a_fallback_template_is_returned_with_a_warning_and_not_cached(server, warnings):
    server.production = server.default = missing_label
    given = PromptTemplate(name="support", messages=[{"role": "system", "content": "Fallback prompt."}])

    prompt = fetch(fallback=given)

    assert prompt.template == given and prompt.template is not given
    assert server.routes() == [("label", "production"), ("default", None)]  # nothing is fetched for the fallback
    assert len(warnings) == 1 and "fallback" in warnings[0], warnings
    assert prompt_cache._store == {}

    # Once a version has the label, the next call gets it.
    server.production = "v2"
    assert fetch(fallback=given).template.version == "v2"


def test_the_returned_fallback_is_a_deep_copy_of_the_one_given(server):
    server.production = server.default = missing_label
    given = PromptTemplate(
        name="support",
        messages=[{"role": "system", "content": "Fallback prompt."}],
        metadata={"labels": ["production"]},
    )

    first = fetch(fallback=given).template

    # Changing the returned template, down to its nested lists, leaves the caller's template as it was.
    first.metadata["labels"].append("changed")
    first.messages.append({"role": "user", "content": "Added later."})
    first.name = "renamed"
    assert given.metadata == {"labels": ["production"]}
    assert len(given.messages) == 1
    assert given.name == "support"

    # Changing the caller's template afterwards leaves the one already returned as it was.
    given.metadata["labels"].append("edited")
    assert first.metadata == {"labels": ["production", "changed"]}

    # Each call returns a copy of its own, made from the template as it is at that call.
    second = fetch(fallback=given).template
    assert second is not first and second is not given
    assert second.metadata == {"labels": ["production", "edited"]}
    assert second.metadata["labels"] is not given.metadata["labels"]
    assert len(second.messages) == 1 and second.name == "support"
    assert prompt_cache._store == {}


@pytest.mark.parametrize(
    "fallback",
    [{"name": "support", "messages": []}, "Fallback prompt.", {}, ""],
    ids=["dict", "string", "empty-dict", "empty-string"],
)
def test_a_fallback_that_is_not_a_prompt_template_is_rejected_before_any_request(server, fallback):
    server.production = missing_label

    with pytest.raises(TypeError, match="fallback must be a PromptTemplate"):
        fetch(fallback=fallback)

    assert server.calls == []
    assert prompt_cache._store == {}


@pytest.mark.parametrize(
    "failure",
    [InvalidAuthError, lambda: http_error(503), lambda: SDKException("Bad request – please verify request body.")],
    ids=["403", "503", "sdk-400"],
)
@pytest.mark.parametrize(
    "options",
    [{"allow_default_fallback": True}, {"fallback": PromptTemplate(name="support")}],
    ids=["allow-default-fallback", "fallback"],
)
def test_only_a_missing_template_falls_back(server, warnings, failure, options):
    # A missing label falls back, with a warning.
    server.production = missing_label
    fetch(**options)
    assert len(warnings) == 1, warnings
    prompt_cache._store.clear()
    del server.calls[:]

    # Any other failure of the same lookup is raised: nothing more is fetched and nothing is logged.
    server.production = failure
    with pytest.raises(type(failure())):
        fetch(**options)

    assert server.routes() == [("label", "production")]
    assert len(warnings) == 1, warnings


def test_a_call_that_refuses_the_servers_choice_is_not_served_one_that_another_call_cached(server):
    server.production = missing_label
    assert fetch().template.version == "v1"

    with pytest.raises(TemplateNotFound):
        fetch(allow_default_fallback=False)


# --------------------------------------------------- TTL and background refresh


def test_the_first_call_after_the_ttl_returns_the_version_the_server_has_now(server, warnings):
    assert fetch().template.version == "v2"
    server.production = "v3"  # the label moves to another version
    assert fetch().template.version == "v2"  # within the TTL
    expire_cache()
    before = len(server.calls)

    assert fetch().template.version == "v3"

    assert server.routes()[before:] == [("label", "production")]
    assert prompt_cache._refreshing_keys == set()
    assert warnings == []
    assert fetch().template.version == "v3"
    assert len(server.calls) == before + 1  # answered from the cache again


def test_after_the_ttl_a_call_may_return_the_cached_copy_and_refresh_in_the_background(server, monkeypatch):
    assert fetch().template.version == "v2"
    expire_cache()
    server.production = "v3"
    server.gate = threading.Event()
    closed = []
    close = APIKeyAuth.close
    monkeypatch.setattr(APIKeyAuth, "close", lambda self: (closed.append(self), close(self))[1])
    before = len(server.calls)

    # The refresh waits on the gate, so a call that fetched in the foreground would answer v3, after the wait.
    assert fetch_with_refresh().template.version == "v2"

    server.gate.set()
    wait_for_refreshes()
    assert len(server.calls) == before + 1
    _, params, refresh_client = server.calls[-1]
    assert params == {"name": "support", "label": "production"}
    assert type(refresh_client) is APIKeyAuth
    assert refresh_client._default_headers == {"X-Api-Key": "key-a", "X-Secret-Key": "secret-a"}
    assert refresh_client._base_url == KEYS["fi_base_url"]
    assert any(client is refresh_client for client in closed)

    # The refreshed template is stored under the caller's key: the next call is answered from the cache.
    assert fetch().template.version == "v3"
    assert len(server.calls) == before + 1


def test_the_ttl_argument_applies_to_the_fetch_and_to_the_refresh(server):
    fetch(ttl_sec=3600)
    (item,) = prompt_cache._store.values()
    assert item.expiry - time.time() > 3000

    expire_cache()
    server.production = "v3"
    assert fetch_with_refresh(ttl_sec=3600).template.version == "v2"
    wait_for_refreshes()

    (item,) = prompt_cache._store.values()
    assert item.value.version == "v3"
    assert item.expiry - time.time() > 3000


def capture_refreshes(monkeypatch):
    """Hold the refresh tasks the cache hands to its workers, so a test runs each one when it chooses."""
    tasks = []
    monkeypatch.setattr(prompt_cache, "_refreshing_keys", set())
    monkeypatch.setattr(prompt_cache._tm, "submit", tasks.append)
    return tasks


def test_the_refresh_sends_the_keys_the_caller_used(server, monkeypatch):
    tasks = capture_refreshes(monkeypatch)
    monkeypatch.setenv("FI_API_KEY", "key-a")
    monkeypatch.setenv("FI_SECRET_KEY", "secret-a")

    Prompt.get_template_by_name("support", fi_base_url=KEYS["fi_base_url"])
    expire_cache()
    served = Prompt.get_template_by_name("support", fi_base_url=KEYS["fi_base_url"], refresh_in_background=True)
    assert served.template.version == "v2"

    # Other keys in the environment by the time the refresh runs.
    monkeypatch.setenv("FI_API_KEY", "key-b")
    monkeypatch.setenv("FI_SECRET_KEY", "secret-b")
    server.production = "v3"
    before = len(server.calls)
    (task,) = tasks
    task()

    assert len(server.calls) == before + 1
    refresh_client = server.calls[-1][2]
    assert refresh_client._default_headers == {"X-Api-Key": "key-a", "X-Secret-Key": "secret-a"}
    (item,) = prompt_cache._store.values()
    assert item.value.version == "v3"


def test_a_refresh_whose_plain_http_opt_in_changed_sends_nothing(server, monkeypatch):
    tasks = capture_refreshes(monkeypatch)
    monkeypatch.setenv("FI_ALLOW_INSECURE_HTTP", "1")

    fetch()
    expire_cache()
    assert fetch_with_refresh().template.version == "v2"

    # The opt-in is part of the cache key; a refresh sent without it would store under a key it does not match.
    monkeypatch.delenv("FI_ALLOW_INSECURE_HTTP")
    server.production = "v3"
    before = len(server.calls)
    (task,) = tasks
    task()

    assert len(server.calls) == before
    (item,) = prompt_cache._store.values()
    assert item.value.version == "v2"


def test_without_a_cache_worker_a_call_after_the_ttl_fetches_itself(server, monkeypatch, warnings):
    cache = PromptCache(max_workers=0)
    monkeypatch.setattr(prompt_client, "prompt_cache", cache)
    fetch()

    expire_cache(cache)
    server.production = "v3"
    assert fetch_with_refresh().template.version == "v3"

    # A fetch that gets no answer still returns the cached copy, with a warning.
    expire_cache(cache)
    server.production = lambda: requests.ConnectionError("connection reset")
    before = len(warnings)
    assert fetch_with_refresh().template.version == "v3"
    assert cache._refreshing_keys == set()
    stale_warnings = [message for message in warnings[before:] if "stale cached template" in message]
    assert len(stale_warnings) == 1, warnings


def test_a_copy_expired_for_longer_than_its_ttl_is_fetched_in_the_foreground(server, warnings):
    assert fetch().template.version == "v2"
    expire_cache(past_window=True)
    server.production = "v3"
    before = len(server.calls)

    # Within one TTL past expiry the cached v2 would be returned; past it, the call fetches v3 itself.
    assert fetch_with_refresh().template.version == "v3"
    assert len(server.calls) == before + 1
    assert prompt_cache._refreshing_keys == set()
    (item,) = prompt_cache._store.values()
    assert item.value.version == "v3" and not item.is_stale()

    # Past the window, a fetch that gets no answer still returns the cached copy, with a warning.
    expire_cache(past_window=True)
    server.production = lambda: requests.ConnectionError("connection reset")
    before = len(warnings)
    assert fetch_with_refresh().template.version == "v3"
    stale_warnings = [message for message in warnings[before:] if "stale cached template" in message]
    assert len(stale_warnings) == 1, warnings


def test_with_a_zero_ttl_the_next_call_fetches_in_the_foreground(server):
    assert fetch(ttl_sec=0).template.version == "v2"
    assert prompt_cache._store == {}  # a call with ttl_sec=0 stores nothing
    server.production = "v3"

    assert fetch(ttl_sec=0).template.version == "v3"
    assert server.routes() == [("label", "production"), ("label", "production")]
    assert prompt_cache._refreshing_keys == set()
    assert prompt_cache._store == {}


def test_a_zero_ttl_call_does_not_use_a_copy_another_call_cached(server):
    assert fetch().template.version == "v2"
    server.production = "v3"

    # Another call's copy is fresh, but a call with ttl_sec=0 fetches itself and leaves that copy as it is.
    assert fetch(ttl_sec=0).template.version == "v3"
    (item,) = prompt_cache._store.values()
    assert item.value.version == "v2"

    # Nor does it return that copy, once expired, when its own fetch gets no answer.
    expire_cache()
    server.production = lambda: requests.ConnectionError("connection reset")
    with pytest.raises(requests.ConnectionError):
        fetch(ttl_sec=0)
    assert prompt_cache._refreshing_keys == set()


@pytest.mark.parametrize(
    "ttl_sec",
    [-1, float("nan"), float("inf"), float("-inf"), MAX_TTL_SEC + 1, 10**12],
    ids=["negative", "nan", "infinite", "negative-infinite", "over-one-day", "huge"],
)
def test_an_unusable_ttl_is_rejected_before_any_request(server, ttl_sec):
    # The message names the accepted range, up to one day.
    with pytest.raises(ValueError, match=f"ttl_sec .*{MAX_TTL_SEC}"):
        fetch(ttl_sec=ttl_sec)

    assert server.calls == []
    assert prompt_cache._store == {}


def test_a_ttl_of_one_day_is_accepted_and_one_second_more_is_not(server):
    with pytest.raises(ValueError):
        fetch(ttl_sec=MAX_TTL_SEC + 1)
    assert server.calls == []

    fetch(ttl_sec=MAX_TTL_SEC)

    (item,) = prompt_cache._store.values()
    assert item.ttl_sec == MAX_TTL_SEC


def test_calls_during_a_refresh_in_flight_start_no_other_refresh(server, monkeypatch):
    assert fetch().template.version == "v2"
    expire_cache()
    tasks = capture_refreshes(monkeypatch)

    # Each call after expiry answers with the cached copy; only the first one schedules a refresh.
    for _ in range(3):
        assert fetch_with_refresh().template.version == "v2"
    assert len(tasks) == 1

    server.production = "v3"
    before = len(server.calls)
    tasks[0]()
    assert len(server.calls) == before + 1
    assert fetch().template.version == "v3"


def test_a_refresh_does_not_restore_a_template_a_later_call_found_gone(server, monkeypatch):
    assert fetch().template.version == "v2"
    expire_cache()
    tasks = capture_refreshes(monkeypatch)
    assert fetch_with_refresh().template.version == "v2"  # schedules a refresh, held until the test runs it
    (task,) = tasks

    # Past the stale window, the next call fetches in the foreground and learns that the template is gone.
    expire_cache(past_window=True)
    server.production = server.default = missing_label
    with pytest.raises(TemplateNotFound):
        fetch()
    assert prompt_cache._store == {}

    # The refresh started before that answer and gets the template as it was before the deletion.
    server.production = "v2"
    task()
    assert prompt_cache._store == {}

    # So the next call asks the server again rather than being served the deleted template.
    server.production = missing_label
    with pytest.raises(TemplateNotFound):
        fetch()


def test_a_refresh_does_not_replace_a_template_a_later_call_fetched_and_stored(server, monkeypatch):
    assert fetch().template.version == "v2"
    expire_cache()
    tasks = capture_refreshes(monkeypatch)
    assert fetch_with_refresh().template.version == "v2"  # schedules a refresh, held until the test runs it
    (task,) = tasks

    # Past the stale window, the next call fetches v3 in the foreground and stores it.
    expire_cache(past_window=True)
    server.production = "v3"
    assert fetch().template.version == "v3"

    # The refresh started before that store and gets the older v2: it does not replace the stored v3.
    server.production = "v2"
    before = len(server.calls)
    task()
    assert len(server.calls) == before + 1
    (item,) = prompt_cache._store.values()
    assert item.value.version == "v3" and not item.is_stale()
    assert fetch().template.version == "v3"
    assert len(server.calls) == before + 1  # answered from the cache

    # A refresh started after that store still stores what it fetches.
    expire_cache()
    server.production = "v4"
    assert fetch_with_refresh().template.version == "v3"
    assert len(tasks) == 2
    tasks[1]()
    (item,) = prompt_cache._store.values()
    assert item.value.version == "v4"
    assert fetch().template.version == "v4"


@pytest.mark.parametrize(
    "first, second",
    [
        (dict(name="support", version="v9"), dict(name="support|v:v9")),
        (dict(name="support", label="beta"), dict(name="support|label:beta")),
        (dict(name="support", allow_default_fallback=True), dict(name="support|default-fallback")),
    ],
    ids=["version", "label", "default-fallback"],
)
def test_a_bar_in_a_template_name_does_not_share_a_cache_entry_with_another_lookup(server, first, second):
    assert Prompt.get_template_by_name(**first, **KEYS).template.version == "v2"
    server.production = "v3"
    before = len(server.calls)

    # The second lookup is a different template; it is fetched, not served the first lookup's copy.
    assert Prompt.get_template_by_name(**second, **KEYS).template.version == "v3"
    assert len(server.calls) == before + 1
    assert len(prompt_cache._store) == 2


# --------------------------------------------------- returned templates are copies


def change(template):
    """Change a returned template the way a caller, or a Prompt method, may: nested lists and a field."""
    template.metadata["labels"].append("changed")
    template.messages.append({"role": "user", "content": "Added later."})
    template.version = "changed"


def assert_as_served(template, version="v2"):
    assert template.version == version
    assert template.metadata == {"labels": ["production"]}
    assert len(template.messages) == 1


def assert_shares_nothing(template, cached):
    assert template is not cached
    assert template.metadata is not cached.metadata
    assert template.metadata["labels"] is not cached.metadata["labels"]
    assert template.messages is not cached.messages


def test_a_template_fetched_in_the_foreground_is_cached_as_a_copy(server):
    first = fetch().template
    (item,) = prompt_cache._store.values()
    assert_shares_nothing(first, item.value)

    # Changing the returned template leaves the cached one, and the next call, as they were.
    change(first)
    assert_as_served(item.value)
    before = len(server.calls)
    assert_as_served(fetch().template)
    assert len(server.calls) == before  # answered from the cache

    # Changing the cached template leaves the one already returned as it was.
    item.value.metadata["labels"].append("cached")
    assert first.metadata == {"labels": ["production", "changed"]}


def test_each_call_answered_from_the_cache_gets_a_copy_of_its_own(server):
    fetch()
    before = len(server.calls)

    second = fetch().template
    change(second)
    third = fetch().template

    assert len(server.calls) == before  # both answered from the cache
    assert third is not second
    assert_as_served(third)
    (item,) = prompt_cache._store.values()
    assert_as_served(item.value)
    assert_shares_nothing(third, item.value)


def test_the_cached_copy_served_while_it_is_fetched_again_is_a_copy_of_its_own(server, monkeypatch):
    fetch()
    expire_cache()
    tasks = capture_refreshes(monkeypatch)

    served = fetch_with_refresh().template
    assert len(tasks) == 1
    change(served)

    # A call while that fetch is still running is served the cached template again, as it was stored.
    again = fetch_with_refresh().template
    assert len(tasks) == 1
    assert again is not served
    assert_as_served(again)
    (item,) = prompt_cache._store.values()
    assert_as_served(item.value)
    assert_shares_nothing(again, item.value)

    # The background fetch then stores what it gets, and the next call is answered with it.
    server.production = "v3"
    tasks[0]()
    assert_as_served(fetch().template, version="v3")


def test_the_cached_copy_returned_when_a_fetch_gets_no_answer_is_a_copy_of_its_own(server, warnings):
    fetch()
    expire_cache(past_window=True)
    server.production = lambda: requests.ConnectionError("connection reset")

    served = fetch().template
    change(served)
    again = fetch().template

    assert again is not served
    assert_as_served(again)
    (item,) = prompt_cache._store.values()
    assert_as_served(item.value)
    assert_shares_nothing(again, item.value)
    assert len([message for message in warnings if "stale cached template" in message]) == 2, warnings
