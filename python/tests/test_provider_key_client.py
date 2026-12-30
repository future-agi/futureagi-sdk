"""The provider key client against a server that answers in pages, as the Future AGI API does."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from pydantic import ValidationError

from fi.api.apikeys import ProviderAPIKeyClient
from fi.api.types import ApiKey, ModelProvider

OPTIONS = {"fi_api_key": "fixture-key", "fi_secret_key": "fixture-secret", "fi_base_url": "http://127.0.0.1:9"}


class Server:
    """Stored provider names, largest page 100, ten per page unless ``limit`` asks for more."""

    def __init__(self):
        self.providers = []
        self.sent = []
        self.largest_page = 100

    def answer(self, _session, request, **_kwargs):
        self.sent.append(request)
        response = requests.Response()
        response.request, response.status_code = request, 200
        if request.method == "POST":
            self.providers.append(json.loads(request.body)["provider"])
            response._content = b"{}"
            return response
        query = parse_qs(urlsplit(request.url).query)
        page = int(query.get("page", ["1"])[0])
        size = min(int(query.get("limit", ["10"])[0]), self.largest_page)
        rows = self.providers[(page - 1) * size:page * size]
        more = page * size < len(self.providers)
        response._content = json.dumps({
            "count": len(self.providers),
            "next": f"http://other.example/model-hub/api-keys/?page={page + 1}" if more else None,
            "results": [{"id": name, "provider": name, "masked_actual_key": "sk-***"} for name in rows],
        }).encode()
        return response


@pytest.fixture
def server(monkeypatch):
    fake = Server()
    monkeypatch.setattr(requests.Session, "send", lambda *args, **kwargs: fake.answer(*args, **kwargs))
    return fake


def test_a_provider_newer_than_the_sdk_does_not_hide_the_others(server):
    server.providers = ["provider-of-next-year", "openai"]
    unknown, openai = ProviderAPIKeyClient.list_api_keys(**OPTIONS)
    assert openai.provider is ModelProvider.OPENAI
    assert unknown.provider == "provider-of-next-year" and unknown.provider.value == "provider-of-next-year"
    assert unknown.model_dump(mode="json")["provider"] == "provider-of-next-year"
    assert ProviderAPIKeyClient.get_api_key(ModelProvider.OPENAI, **OPTIONS).provider is ModelProvider.OPENAI
    with pytest.raises(ValidationError):
        ApiKey(provider="provider-of-next-year")
    assert "provider-of-next-year" not in [provider.value for provider in ModelProvider]


@pytest.mark.parametrize("largest_page", [100, 10])
def test_every_page_of_stored_keys_is_read(server, largest_page):
    server.largest_page = largest_page
    server.providers = [provider.value for provider in ModelProvider][:23]
    assert [key.provider.value for key in ProviderAPIKeyClient.list_api_keys(**OPTIONS)] == server.providers
    last = ModelProvider(server.providers[-1])
    assert ProviderAPIKeyClient.get_api_key(last, **OPTIONS).provider is last
    assert {urlsplit(request.url).hostname for request in server.sent} == {"127.0.0.1"}


@pytest.mark.parametrize("provider", [
    ModelProvider.VERTEX_AI, ModelProvider.VERTEX_AI_CHAT, ModelProvider.VERTEX_AI_TEXT,
    ModelProvider.VERTEX_AI_CODE_TEXT,
])
def test_a_vertex_ai_key_is_stored_and_found_under_the_name_of_the_server(server, provider):
    ProviderAPIKeyClient.set_api_key(ApiKey(provider=provider, key="{}"), **OPTIONS)
    assert server.providers == ["vertex_ai"]
    assert ProviderAPIKeyClient.get_api_key(provider, **OPTIONS).provider is ModelProvider.VERTEX_AI


def test_get_can_be_repeated_when_nothing_is_stored(server):
    client = ProviderAPIKeyClient(ApiKey(provider=ModelProvider.OPENAI), **OPTIONS)
    assert client.get() is None
    assert client.get() is None
    server.providers = ["openai"]
    assert client.get().provider is ModelProvider.OPENAI


def test_the_chained_example_of_the_docstring(server):
    api_key = ApiKey(provider=ModelProvider.OPENAI, key="synthetic-provider-key")
    client = ProviderAPIKeyClient(api_key, **OPTIONS)
    assert client.set().get().provider is ModelProvider.OPENAI


def test_a_key_without_a_provider_is_refused_before_a_request(server):
    with pytest.raises(ValueError, match="Provider is required"):
        ProviderAPIKeyClient.set_api_key(ApiKey(key="synthetic-provider-key"), **OPTIONS)
    assert server.sent == []
