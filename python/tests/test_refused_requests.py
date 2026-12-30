"""What the older clients do when the server refuses a request: a write is sent once after a 429, a saved prompt is
used at once, and the errors that callers of the released version catch are caught again."""

import json
import pickle
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from uuid import UUID

import pytest
import requests

from fi.annotations import Annotation
from fi.datasets import Dataset, DatasetConfig
from fi.prompt import Prompt, PromptTemplate
from fi.prompt.cache import prompt_cache
from fi.queues import AnnotationQueue
from fi.utils.errors import InvalidAuthError, RateLimitError
from fi.utils.types import ModelTypes

ID = UUID(int=1)
KEYS = {"fi_api_key": "example-api-key", "fi_secret_key": "example-secret-key"}
STORED = {
    "id": str(ID),
    "name": "greeting",
    "version": "v1",
    "prompt_config": [{"messages": [{"role": "user", "content": "stored"}], "configuration": {"model": "m"}}],
}


@pytest.fixture
def server(monkeypatch):
    """A server that answers each method with ``server.answers[method]`` and notes the requests."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            http.requests.append(self.command)
            status, body = http.answers[self.command]
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Retry-After", "1")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_POST = do_DELETE = do_PATCH = do_GET

        def log_message(self, *args):
            pass

    monkeypatch.setattr(prompt_cache, "_store", {})
    with HTTPServer(("127.0.0.1", 0), Handler) as http:
        http.requests, http.answers = [], {}
        http.keys = {**KEYS, "fi_base_url": f"http://127.0.0.1:{http.server_port}"}
        http.waits = []
        monkeypatch.setattr("fi.api.auth.time.sleep", http.waits.append)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        yield http
        http.shutdown()


def dataset(server, id=ID):
    client = Dataset(DatasetConfig(id=ID, name="d", model_type=ModelTypes.GENERATIVE_LLM), **server.keys)
    client.dataset_config.id = id
    return client


def prompt(server, id=ID):
    client = Prompt(**server.keys)
    client.template = PromptTemplate(id=id, name="greeting", version="v1", messages=[{"role": "user", "content": "mine"}])
    return client


WRITES = {
    "dataset create": (lambda s: dataset(s, id=None).create(), "POST"),
    "dataset add_rows": (lambda s: dataset(s).add_rows([{"cells": [{"column_name": "a", "value": "1"}]}]), "POST"),
    "dataset delete": (lambda s: dataset(s).delete(), "DELETE"),
    "prompt commit": (lambda s: prompt(s).commit_current_version("m"), "POST"),
    "prompt label": (lambda s: prompt(s).create_label("x"), "POST"),
    "queue delete": (lambda s: AnnotationQueue(**s.keys).delete(queue_id=str(ID)), "DELETE"),
}


@pytest.mark.parametrize("write", WRITES)
def test_a_write_is_sent_once_after_too_many_requests(server, write):
    call, method = WRITES[write]
    server.answers = {"POST": (429, {"message": "Slow down"}), "DELETE": (429, {"message": "Slow down"})}
    with pytest.raises((RateLimitError, requests.HTTPError)):
        call(server)
    assert (server.requests, server.waits) == ([method], [])


def test_creating_a_prompt_does_not_wait_for_the_check_of_its_name(server):
    server.answers = {"GET": (429, {"message": "Slow down"})}
    with pytest.raises(requests.HTTPError):
        prompt(server, id=None).create()
    assert (server.requests, server.waits) == (["GET"], [])


def test_a_read_still_waits_and_is_sent_again(server):
    server.answers = {"GET": (429, {"message": "Slow down"})}
    with pytest.raises(requests.HTTPError):
        Prompt.get_template_by_name("greeting", label="x", **server.keys)
    assert (server.requests, server.waits) == (["GET"] * 3, [1.0, 1.0])


def test_a_saved_prompt_is_used_at_once_after_too_many_requests(server):
    server.answers = {"GET": (200, STORED)}
    first = Prompt.get_template_by_name("greeting", label="x", **server.keys)
    for item in prompt_cache._store.values():
        item.expiry = time.time() - 2 * item.ttl_sec  # too old for the fetch in the background
    server.requests.clear()
    server.answers = {"GET": (429, {"message": "Slow down"})}
    again = Prompt.get_template_by_name("greeting", label="x", **server.keys)
    assert again.template.messages == first.template.messages
    assert (server.requests, server.waits) == (["GET"], [])


READS = {
    "prompt": lambda s: Prompt.get_template_by_name("greeting", label="x", **s.keys),
    "prompt commit": lambda s: prompt(s).commit_current_version("m"),
    "annotation labels": lambda s: Annotation(**s.keys).get_labels(),
    "annotation projects": lambda s: Annotation(**s.keys).list_projects(),
}


@pytest.mark.parametrize("call", READS)
def test_wrong_keys_are_an_http_error_too(server, call):
    server.answers = dict.fromkeys(("GET", "POST"), (401, {"message": "no"}))
    with pytest.raises(requests.HTTPError) as caught:
        READS[call](server)
    assert isinstance(caught.value, InvalidAuthError)
    assert (caught.value.response.status_code, caught.value.request.method) == (401, server.requests[-1])
    assert str(caught.value) == str(InvalidAuthError())


@pytest.mark.parametrize("call", READS)
def test_a_forbidden_request_is_no_http_error(server, call):
    """As released: a caller may have one branch for each of the two."""
    server.answers = dict.fromkeys(("GET", "POST"), (403, {"message": "no"}))
    with pytest.raises(InvalidAuthError) as caught:
        READS[call](server)
    assert not isinstance(caught.value, requests.HTTPError)


VERSION_LISTS = {
    "list": lambda s: prompt(s).list_template_versions(),
    "save": lambda s: prompt(s).save_current_draft(),
}


@pytest.mark.parametrize("call", VERSION_LISTS)
@pytest.mark.parametrize("status", [400, 401, 403, 404, 500])
def test_a_refused_version_list_is_a_value_error_with_the_real_reason(server, call, status):
    server.answers = {"GET": (status, {"message": "the real reason"})}
    with pytest.raises(ValueError) as caught:
        VERSION_LISTS[call](server)
    error = caught.value
    assert isinstance(error, InvalidAuthError) == (status in (401, 403))
    assert "No template found with name" not in str(error)
    assert status in (401, 403) or "the real reason" in str(error)


@pytest.mark.parametrize("status", [401, 404, 500])
def test_these_errors_can_be_pickled_without_the_keys(server, status):
    server.answers = {"GET": (status, {"message": "no"})}
    with pytest.raises(ValueError) as caught:
        prompt(server).list_template_versions()
    stored = pickle.dumps(caught.value)
    assert not [value for value in KEYS.values() if value.encode() in stored]
    copy = pickle.loads(stored)
    assert (type(copy), str(copy)) == (type(caught.value), str(caught.value))
