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


def test_a_provider_may_be_given_as_text(manager, monkeypatch) -> None:
    assert manager.get_api_key("OPENAI_API_KEY") == "synthetic-openai"
    assert manager.get_api_key("ANTHROPIC_API_KEY") is None
    assert manager.get_api_key("COHERE_API_KEY") == ""
    assert manager.validate_required_keys(["OPENAI_API_KEY"]) is True
    with pytest.raises(ValueError, match="^Missing required API keys: ANTHROPIC_API_KEY$"):
        manager.validate_required_keys(["OPENAI_API_KEY", "ANTHROPIC_API_KEY"])

    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-anthropic")
    assert manager.get_api_key("ANTHROPIC_API_KEY") == "synthetic-anthropic"
    manager.set_api_key("ANTHROPIC_API_KEY", "synthetic-own")
    assert manager.get_api_key(ApiKeyName.ANTHROPIC_API_KEY) == "synthetic-own"

    with pytest.raises(ValueError, match="Provider MY_KEY not found"):
        manager.get_api_key("MY_KEY")
    manager.set_api_key("MY_KEY", "synthetic-mine")
    assert manager.get_api_key("MY_KEY") == "synthetic-mine"
    assert manager.validate_required_keys(["MY_KEY"]) is True


@pytest.mark.parametrize("provider", [ApiKeyName.OPENAI_API_KEY, "OPENAI_API_KEY"], ids=["name", "text"])
@pytest.mark.parametrize("empty", ["", None])
def test_an_empty_key_set_on_purpose_stays_empty(manager, provider, empty) -> None:
    manager.set_api_key(provider, empty)
    assert manager.get_api_key(provider) == empty
    with pytest.raises(ValueError, match="Missing required API keys: OPENAI_API_KEY"):
        manager.validate_required_keys([provider])
    manager.set_api_key(provider, "synthetic-again")
    assert manager.validate_required_keys([provider]) is True


def test_a_key_that_is_removed_from_the_environment_stays(manager, monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY")
    assert manager.get_api_key(ApiKeyName.OPENAI_API_KEY) == "synthetic-openai"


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
