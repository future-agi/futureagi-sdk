"""Prices and limits of the model table, and which names an entry stands for."""

from __future__ import annotations

from typing import Any

import pytest

import fi.gateway as gateway
from fi.gateway import MODEL_INFO, ModelInfo


@pytest.mark.parametrize(
    ("model", "window", "usd_in", "usd_out"),
    [
        ("gpt-4", 8192, 30.0, 60.0),
        ("gpt-4.1", 1047576, 2.0, 8.0),
        ("gpt-4.1-mini", 1047576, 0.4, 1.6),
        ("gpt-4.1-nano-2025-04-14", 1047576, 0.1, 0.4),
        ("gpt-4-32k", 32768, 60.0, 120.0),
        ("gpt-4o-2024-05-13", 128000, 5.0, 15.0),
        ("gpt-3.5-turbo-0613", 4097, 1.5, 2.0),
        ("o1", 200000, 15.0, 60.0),
        ("o1-pro", 200000, 150.0, 600.0),
        ("o1-mini", 128000, 1.1, 4.4),
        ("gpt-4o-mini-transcribe", 16000, 1.25, 5.0),
        ("gemini-2.0-flash-lite", 1048576, 0.075, 0.3),
        ("mistral-large-latest", 262144, 0.7, 2.1),
    ],
)
def test_prices_and_windows(model: str, window: int, usd_in: float, usd_out: float) -> None:
    assert gateway.get_max_tokens(model) == window
    assert gateway.completion_cost(model, 10**6, 0) == pytest.approx(usd_in)
    assert gateway.completion_cost(model, 0, 10**6) == pytest.approx(usd_out)


@pytest.mark.parametrize(
    ("name", "entry"),
    [
        ("gpt-4o-2024-08-06", "gpt-4o"),
        ("gpt-4o-mini-2024-07-18", "gpt-4o-mini"),
        ("gpt-4-0613", "gpt-4"),
        ("gemini-1.5-pro-002", "gemini-1.5-pro"),
        ("gemini-2.0-flash-latest", "gemini-2.0-flash"),
        ("claude-3-5-sonnet-20241022-v2:0", "claude-3-5-sonnet-20241022"),
        ("llama-3.1-70b-instruct", "llama-3.1-70b"),
        ("llama-3.1-8b-instant", "llama-3.1-8b"),
        ("llama-3.1-70b-instruct-v1:0", "llama-3.1-70b"),
    ],
)
def test_a_version_has_the_entry_of_its_model(name: str, entry: str) -> None:
    assert gateway.get_model_info(name) is MODEL_INFO[entry]


@pytest.mark.parametrize(
    ("name", "entry"),
    [
        ("gpt-4o-prod", "gpt-4o"),
        ("gpt-4o-mini-eu", "gpt-4o-mini"),
        ("gpt-4o:ft-org", "gpt-4o"),
        ("gpt-4o2", "gpt-4o"),
        ("gpt-4.1-mini-prod", "gpt-4.1-mini"),
        ("gpt-4-32k-eu", "gpt-4-32k"),
        ("o3-mini-high", "o3-mini"),
        ("llama-3.1-70b-instruct-turbo", "llama-3.1-70b"),
        ("gemini-1.5-pro-preview-0514", "gemini-1.5-pro"),
        ("gpt-4o-transcribe-diarize", "gpt-4o-transcribe"),
        ("o1-pro-eu", "o1-pro"),
        ("o1-pro_eu", "o1-pro"),
        ("o1-pro2", "o1-pro"),
        ("o1-prod", "o1"),
        ("o1-prod-eu", "o1"),
        ("o1-production", "o1"),
        ("gemini-2.0-flash-express", "gemini-2.0-flash"),
        ("gemini-2.0-flash-experiments", "gemini-2.0-flash"),
        ("gemini-2.0-flash-literal", "gemini-2.0-flash"),
        ("gpt-4.1-minis", "gpt-4.1"),
        ("gpt-4omni", "gpt-4o"),
        ("gpt-4o-miniature", "gpt-4o-mini"),
        ("gemini-1.5-prod", "gemini-1.5-pro"),
        ("llama-3.1-70bit", "llama-3.1-70b"),
        ("gpt-4.0", "gpt-4"),
        ("gpt-4.0-eu", "gpt-4"),
        ("text-embedding-ada-002.1", "text-embedding-ada-002"),
        ("claude-3-5-sonnet-20241022.2", "claude-3-5-sonnet-20241022"),
    ],
)
def test_an_own_deployment_name_has_the_entry_it_starts_with(name: str, entry: str) -> None:
    assert gateway.get_model_info(name) is MODEL_INFO[entry]
    assert gateway.trim_messages([{"role": "user", "content": "hi"}], name) == [{"role": "user", "content": "hi"}]


@pytest.mark.parametrize(
    "name", ["gpt-4.2", "gpt-4.1.5-mini", "gpt-41", "o11", "gpt-4o-mini-tts-2025-03-20", "gemini-2.0-flash-exp-image-generation"]
)
def test_another_model_with_a_similar_name_is_unknown(name: str) -> None:
    assert gateway.get_model_info(name) is None
    assert gateway.completion_cost(name, 1000, 1000) is None


def test_features_the_catalogue_leaves_open_or_states_otherwise() -> None:
    assert all(gateway.supports_function_calling(name) for name in ("o1-preview", "gpt-4-32k", "gpt-3.5-turbo-16k-0613"))
    assert not gateway.supports_vision("o1-mini")
    assert gateway.get_max_output_tokens("gpt-4") == 8192


def test_trim_keeps_a_history_that_fits_a_large_window() -> None:
    history = [{"role": "user", "content": "word " * 1000} for _ in range(20)]
    assert gateway.trim_messages(history, "gpt-4.1-mini") == history


@pytest.mark.parametrize(
    ("alias", "target", "entry"),
    [
        ("mini", "gpt-4o-mini", "gpt-4o-mini"),
        ("mini", "gpt-4o-mini-2024-07-18", "gpt-4o-mini"),
        ("gpt-4-prod", "gpt-4o-2024-08-06", "gpt-4o"),  # the target counts before the alias itself
        ("gpt-4o-eu", "azure/gpt-4o-eu", "gpt-4o"),  # an unknown target takes nothing away
        ("gpt-4o-fast", "openai/gpt-4o-mini", "gpt-4o"),
        ("o1-prod", "azure/o1-prod", "o1"),
        ("claude-3-5-sonnet-20241022-eu", "bedrock/eu.claude", "claude-3-5-sonnet-20241022"),
    ],
)
def test_an_alias_has_the_entry_of_its_target_or_else_its_own(
    monkeypatch: pytest.MonkeyPatch, alias: str, target: str, entry: str
) -> None:
    monkeypatch.setitem(gateway.model_alias_map, alias, target)
    assert gateway.get_model_info(alias) is MODEL_INFO[entry]
    assert gateway.trim_messages([{"role": "user", "content": "hi"}], alias) == [{"role": "user", "content": "hi"}]


def test_an_alias_without_any_known_name_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(gateway.model_alias_map, "x", "nobody")
    assert gateway.get_model_info("x") is None


def test_registered_models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fi.gateway._models_info.MODEL_INFO", dict(MODEL_INFO))
    info: Any = ModelInfo(max_tokens=32000)
    gateway.register_model("acme-7b", info)
    assert gateway.get_model_info("acme-7b-tuned") is info  # as for any name that starts with it
    gateway.register_model("gpt-4", info)
    assert gateway.get_model_info("gpt-4.2") is info
    gateway.register_model("acme-8b", {"max_tokens": 5, "supports_vision": True})
    assert gateway.get_max_tokens("acme-8b") == 5 and gateway.supports_vision("acme-8b")
    with pytest.raises(TypeError, match="max_token"):
        gateway.register_model("acme-9b", {"max_token": 5})
