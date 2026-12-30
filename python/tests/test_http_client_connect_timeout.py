"""The hand-written clients limit the time to open a connection separately from the wait for the answer."""

from __future__ import annotations

import pytest
import requests
from requests import Response

from fi.api.auth import HttpClient
from fi.api.types import HttpMethod, RequestConfig


@pytest.mark.parametrize(
    "client_timeout, request_timeout, expected",
    [
        (None, None, (10, 200)),
        (None, 300, (10, 300)),
        (2.5, None, (2.5, 2.5)),
        ((30, 60), None, (30, 60)),
    ],
    ids=["default", "long-request", "shorter-than-the-connect-limit", "own-pair"],
)
def test_connect_limit_is_separate_from_the_answer_limit(monkeypatch, client_timeout, request_timeout, expected):
    seen = []

    def send(self, request, **kwargs):
        seen.append(kwargs["timeout"])
        response = Response()
        response.status_code = 200
        response.request = request
        response.url = request.url
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    options = {} if client_timeout is None else {"timeout": client_timeout}
    client = HttpClient(base_url="https://api.example.com", **options)

    client.request(RequestConfig(method=HttpMethod.GET, url="https://api.example.com/x/", timeout=request_timeout))

    assert seen == [expected]
