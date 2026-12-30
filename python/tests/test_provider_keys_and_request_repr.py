"""Provider keys an APIKeyManager requires, and what a RequestConfig shows of the keys it carries."""

from __future__ import annotations

import pytest
from fi.api.auth import APIKeyManager
from fi.api.types import HttpMethod, RequestConfig
from fi.utils.utils import ApiKeyName


@pytest.fixture
def manager(monkeypatch) -> APIKeyManager:
    monkeypatch.setattr(APIKeyManager, "_instance", None)
    monkeypatch.setenv("FI_API_KEY", "synthetic-key")
    monkeypatch.setenv("FI_SECRET_KEY", "synthetic-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai")
    monkeypatch.setenv("COHERE_API_KEY", "")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return APIKeyManager()


def test_provider_keys_that_are_not_set_are_missing(manager) -> None:
    assert manager.validate_required_keys([ApiKeyName.OPENAI_API_KEY]) is True
    with pytest.raises(ValueError) as caught:
        manager.validate_required_keys(
            [ApiKeyName.OPENAI_API_KEY, ApiKeyName.ANTHROPIC_API_KEY, ApiKeyName.COHERE_API_KEY]
        )
    assert str(caught.value) == "Missing required API keys: ANTHROPIC_API_KEY, COHERE_API_KEY"


def test_a_provider_key_set_later_is_not_missing(manager) -> None:
    manager.set_api_key(ApiKeyName.ANTHROPIC_API_KEY, "synthetic-anthropic")
    assert manager.validate_required_keys([ApiKeyName.ANTHROPIC_API_KEY]) is True


def test_a_provider_key_exported_after_the_manager_was_created_is_not_missing(manager, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-anthropic")
    monkeypatch.setenv("COHERE_API_KEY", "synthetic-cohere")
    assert manager.validate_required_keys([ApiKeyName.ANTHROPIC_API_KEY, ApiKeyName.COHERE_API_KEY]) is True
    assert manager.get_api_key(ApiKeyName.ANTHROPIC_API_KEY) == "synthetic-anthropic"
    manager.set_api_key(ApiKeyName.ANTHROPIC_API_KEY, "synthetic-own")
    assert manager.get_api_key(ApiKeyName.ANTHROPIC_API_KEY) == "synthetic-own"


def test_a_request_config_does_not_show_its_headers_and_body() -> None:
    config = RequestConfig(
        method=HttpMethod.POST,
        url="https://api.example.invalid/keys",
        headers={"X-Api-Key": "synthetic-key"},
        json={"key": "synthetic-provider-key"},
        data={"token": "synthetic-token"},
        files={"file": ("rows.csv", b"synthetic-rows")},
    )
    assert "https://api.example.invalid/keys" in repr(config)
    assert "synthetic" not in repr(config) + str(config)
    assert config.headers == {"X-Api-Key": "synthetic-key"}
    assert config.json == {"key": "synthetic-provider-key"}
    assert config.files == {"file": ("rows.csv", b"synthetic-rows")}
