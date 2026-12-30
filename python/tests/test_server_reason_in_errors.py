"""An error of the hand-written clients says why the server refused, without the caller's keys."""

import json
import pickle

import pytest
import requests

from fi.annotations.annotation import _AnnotationLabelsResponseHandler, _AnnotationResponseHandler, _ProjectsResponseHandler
from fi.datasets.dataset import DatasetResponseHandler, EvalInfoResponseHandler
from fi.kb.client import KBResponseHandler
from fi.prompt.client import PromptResponseHandler, SimpleJsonResponseHandler
from fi.queues.client import _DictResponseHandler
from fi.utils.errors import DatasetError, InvalidAuthError, RateLimitError, SDKException, TemplateNotFound

ALL = [
    PromptResponseHandler,
    SimpleJsonResponseHandler,
    KBResponseHandler,
    _DictResponseHandler,
    _AnnotationResponseHandler,
    _AnnotationLabelsResponseHandler,
    _ProjectsResponseHandler,
    DatasetResponseHandler,
    EvalInfoResponseHandler,
]
HTTP_ERRORS = [PromptResponseHandler, SimpleJsonResponseHandler, _AnnotationLabelsResponseHandler, _ProjectsResponseHandler]
KEYS = {"X-Api-Key": "example-api-key", "X-Secret-Key": "example-secret-key", "Authorization": "Bearer example-token"}


def _response(status, body, method="GET"):
    response = requests.Response()
    response.status_code = status
    response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    response.url = "https://api.example.test/model-hub/x/?name=greeting"
    response.request = requests.Request(method, response.url, headers=KEYS).prepare()
    return response


def _refusal(handler, response):
    with pytest.raises(SDKException) as caught:
        handler.parse(response)
    return caught.value


@pytest.mark.parametrize("handler", ALL)
@pytest.mark.parametrize("status", [402, 429, 500])
def test_the_reason_of_the_server_reaches_the_caller(handler, status):
    assert "Credits limit reached" in str(_refusal(handler, _response(status, {"message": "Credits limit reached"})))


@pytest.mark.parametrize("handler", HTTP_ERRORS)
def test_the_error_is_still_an_http_error_with_its_response(handler):
    response = _response(402, {"message": "Credits limit reached"})
    error = _refusal(handler, response)
    assert isinstance(error, requests.HTTPError)
    assert error.response is response
    assert error.request is response.request
    assert repr(error).count("Credits limit reached") and "unknown error" not in repr(error)


@pytest.mark.parametrize("handler", HTTP_ERRORS)
def test_the_name_of_the_status_stays_in_the_text(handler):
    response = _response(503, {"result": {"code": "job_unavailable"}})
    response.reason = "Service Unavailable"
    assert str(_refusal(handler, response)) == 'HTTP 503 Service Unavailable: {"code": "job_unavailable"}'


@pytest.mark.parametrize("handler", HTTP_ERRORS)
def test_a_pickled_error_holds_no_keys(handler):
    error = _refusal(handler, _response(402, {"message": "Credits limit reached"}))
    stored = pickle.dumps(error)
    assert not [value for value in KEYS.values() if value.encode() in stored]
    copy = pickle.loads(stored)
    assert (str(copy), copy.response.status_code) == (str(error), 402)
    assert error.response.request.headers["X-Api-Key"] == KEYS["X-Api-Key"]


# The prompt and knowledge base clients have a text of their own for such a 400.
@pytest.mark.parametrize("handler", [h for h in ALL if h not in (PromptResponseHandler, KBResponseHandler)])
@pytest.mark.parametrize(
    ("body", "text"),
    [({"name": ["This field is required."]}, "This field is required."), (["Bad row"], "Bad row"), (b"File is too large", "File is too large")],
    ids=["field-errors", "list", "plain-text"],
)
def test_an_answer_without_a_known_key_is_the_reason_itself(handler, body, text):
    assert text in str(_refusal(handler, _response(400, body)))


@pytest.mark.parametrize("handler", ALL)
def test_a_missing_permission_is_not_reported_as_wrong_keys(handler):
    error = _refusal(handler, _response(403, {"code": "permission_denied", "message": "Viewers cannot do this"}))
    assert isinstance(error, InvalidAuthError)
    assert str(error) == "Viewers cannot do this"


@pytest.mark.parametrize("handler", ALL)
@pytest.mark.parametrize("status", [400, 403, 429, 500])
def test_keys_that_the_server_echoes_are_left_out(handler, status):
    body = {"code": "waitlisted", "message": "No access for example-api-key / example-secret-key / example-token"}
    text = repr(vars(_refusal(handler, _response(status, body)))["custom_message"])
    assert "No access for *** / *** / ***" in text


@pytest.mark.parametrize("handler", ALL)
def test_a_page_of_a_proxy_is_not_the_error_text(handler):
    assert "<html>" not in str(_refusal(handler, _response(502, b"<html><h1>Bad Gateway</h1></html>")))


@pytest.mark.parametrize("handler", ALL)
@pytest.mark.parametrize("body", [{}, [], b"", b"null"], ids=["object", "list", "nothing", "null"])
def test_an_empty_answer_is_not_the_error_text(handler, body):
    text = str(_refusal(handler, _response(418, body)))
    assert not {"{}", "[]", "null"} & set(text.replace(":", " ").split())


def test_a_not_found_answer_keeps_the_name_and_the_reason():
    error = _refusal(SimpleJsonResponseHandler, _response(404, {"message": "Prompt label resource not found"}))
    assert isinstance(error, TemplateNotFound)
    assert (error.template_name, str(error)) == ("greeting", "Prompt label resource not found")


def test_known_statuses_keep_their_types():
    assert isinstance(_refusal(_DictResponseHandler, _response(429, {"message": "Slow down"})), RateLimitError)
    assert isinstance(_refusal(DatasetResponseHandler, _response(502, b"")), DatasetError)
    assert "keys" not in str(_refusal(KBResponseHandler, _response(403, {"code": "waitlisted", "message": "On the waitlist"})))
