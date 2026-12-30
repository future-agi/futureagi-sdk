"""The commit / save-draft / polling response handler reports 401 and 403 as InvalidAuthError."""

from types import SimpleNamespace

import pytest
import requests

from fi.prompt import Prompt
from fi.prompt.client import SimpleJsonResponseHandler
from fi.utils.errors import InvalidAuthError, SDKException, TemplateNotFound


def response_with_status(status, body=b"not json"):
    response = requests.Response()
    response.status_code = status
    response._content = body
    response.encoding = "utf-8"
    response.url = "https://example.invalid/model-hub/prompt-templates/example/"
    response.request = requests.Request("POST", response.url).prepare()
    return response


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network request")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)


def prompt_answering(monkeypatch, status):
    """A Prompt whose requests are answered with *status*, parsed by the handler the method passes."""
    response = response_with_status(status)

    def answer(self, config, response_handler=None):
        return response_handler.parse(response)

    monkeypatch.setattr(Prompt, "request", answer)
    monkeypatch.setattr(Prompt, "_current_version_is_draft", lambda self: True)
    monkeypatch.setattr(Prompt, "_prepare_messages_and_placeholders", lambda self: ([], {}))

    prompt = Prompt.__new__(Prompt)
    prompt._base_url = "https://example.invalid"
    prompt._pending_label = None
    prompt.template = SimpleNamespace(
        id="example-id",
        version="v1",
        metadata=None,
        variable_names={},
        evaluation_configs=None,
        model_configuration=SimpleNamespace(
            model_name="m",
            temperature=0,
            max_tokens=None,
            top_p=0,
            frequency_penalty=0,
            presence_penalty=0,
        ),
    )
    return prompt, response


@pytest.mark.parametrize("status", [401, 403])
def test_handler_maps_401_and_403_to_invalid_auth_error(status):
    with pytest.raises(InvalidAuthError):
        SimpleJsonResponseHandler.parse(response_with_status(status))


@pytest.mark.parametrize("status", [401, 403])
def test_commit_raises_invalid_auth_error(monkeypatch, status):
    prompt, _ = prompt_answering(monkeypatch, status)

    with pytest.raises(InvalidAuthError):
        prompt.commit_current_version("message")


@pytest.mark.parametrize("status", [401, 403])
def test_save_current_draft_raises_invalid_auth_error(monkeypatch, status):
    prompt, _ = prompt_answering(monkeypatch, status)

    with pytest.raises(InvalidAuthError):
        prompt.save_current_draft()


def test_not_found_is_unchanged():
    with pytest.raises(TemplateNotFound):
        SimpleJsonResponseHandler.parse(response_with_status(404))


@pytest.mark.parametrize("status", [400, 500])
def test_other_statuses_still_raise_http_error(status):
    response = response_with_status(status)

    with pytest.raises(requests.HTTPError) as error:
        SimpleJsonResponseHandler.parse(response)

    assert isinstance(error.value, SDKException)
    assert not isinstance(error.value, InvalidAuthError)
    assert error.value.response is response


def test_success_is_unchanged():
    response = response_with_status(200, b'{"status": true}')
    assert SimpleJsonResponseHandler.parse(response) == {"status": True}
