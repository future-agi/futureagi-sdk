import json

import pytest
import requests

from fi.api.apikeys import ProviderAPIKeyClient
from fi.api.types import ApiKey, ModelProvider


@pytest.fixture
def provider_http(monkeypatch):
    sent = []

    def send(session, request, **kwargs):
        sent.append(request)
        response = requests.Response()
        response.request = request
        response.status_code = 200
        if request.method == "POST":
            response._content = b"{}"
        else:
            response._content = b'{"results":[{"provider":"openai"},{"provider":"gemini"}]}'
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    options = {
        "fi_api_key": "fixture-key",
        "fi_secret_key": "fixture-secret",
        "fi_base_url": "http://127.0.0.1:9",
    }
    return options, sent


def test_google_setter_sends_gemini(provider_http):
    options, sent = provider_http
    api_key = ApiKey(provider=ModelProvider.GOOGLE, key="synthetic-provider-key")
    client = ProviderAPIKeyClient.set_api_key(api_key, **options)
    try:
        (request,) = sent
        assert request.method == "POST"
        assert json.loads(request.body) == {"provider": "gemini", "key": api_key.key}
    finally:
        client.close()


def test_mixed_provider_page_accepts_gemini(provider_http):
    options, _ = provider_http
    keys = ProviderAPIKeyClient.list_api_keys(**options)
    assert [key.provider.value for key in keys] == ["openai", "gemini"]
    assert ProviderAPIKeyClient.get_api_key(ModelProvider.GOOGLE, **options) == keys[1]
