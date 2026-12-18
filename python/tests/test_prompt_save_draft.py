"""Regression tests for Prompt.save_current_draft sending is_run=False."""

from __future__ import annotations

import json
import socket
import pytest
import requests

from fi.prompt.client import Prompt
from fi.prompt.types import ModelConfig, PromptTemplate, UserMessage

BASE_URL = "https://deployment.example.invalid"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("network access is not allowed in unit tests")

    monkeypatch.setattr(socket, "create_connection", blocked)


def test_save_current_draft_sends_is_run_false(monkeypatch):
    captured = []

    def send(session, request, **kwargs):
        captured.append(request)
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"status": true, "result": {}}'
        response.request = request
        response.url = request.url
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    template = PromptTemplate(
        id="11111111-1111-4111-8111-111111111111",
        name="draft-test",
        version="v1",
        messages=[UserMessage(role="user", content="hello")],
        model_configuration=ModelConfig(model_name="gpt-4o-mini"),
    )
    prompt = Prompt(
        template=template,
        fi_api_key="test-key",
        fi_secret_key="test-secret",
        fi_base_url=BASE_URL,
    )

    captured.clear()
    assert prompt.save_current_draft() is True
    post_reqs = [r for r in captured if r.method == "POST"]
    assert len(post_reqs) == 1
    raw_body = post_reqs[0].body
    body = json.loads(raw_body.decode("utf-8") if isinstance(raw_body, bytes) else raw_body)
    assert body["is_run"] is False
    assert body["is_sdk"] is True
    assert body["version"] == "v1"
