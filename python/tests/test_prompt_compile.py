"""Regression tests for Prompt.compile() content normalization and empty system messages."""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch

import requests
from fi.prompt.cache import prompt_cache
from fi.prompt.client import Prompt
from fi.prompt.types import MessageBase, ModelConfig, PromptTemplate


def _make_response(url: str, payload: dict, status_code: int = 200) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp.url = url
    resp._content = json.dumps(payload).encode("utf-8")
    req = requests.Request("GET", url).prepare()
    resp.request = req
    return resp


def _backend_template_payload(name: str, version: str, messages: list[dict]) -> dict:
    return {
        "status": True,
        "result": {
            "id": str(uuid.uuid4()),
            "name": name,
            "description": "",
            "version": version,
            "is_default": version == "v1",
            "variable_names": {"country": []},
            "prompt_config": [
                {
                    "configuration": {"model": "gpt-4o-mini"},
                    "messages": messages,
                    "placeholders": {},
                }
            ],
        },
    }


def _local_prompt(name: str, messages: list) -> Prompt:
    return Prompt(
        template=PromptTemplate(
            id=uuid.uuid4(),
            name=name,
            messages=messages,
            model_configuration=ModelConfig(model_name="gpt-4o-mini"),
        ),
        fi_api_key="test-key",
        fi_secret_key="test-secret",
        fi_base_url="https://api.example.test",
    )


def test_compile_matches_before_and_after_fetch_by_label_and_version():
    prompt_name = f"capital-prompt-{uuid.uuid4().hex[:8]}"
    prompt_cache.invalidate(prompt_name)
    user_text = "V1: What\x27s the capital of {{country}}? Answer with one word."
    v2_text = "V2: What\x27s the capital of {{country}}? Answer with one word."

    local_v1 = _local_prompt(prompt_name, [{"role": "user", "content": user_text}])
    local_v2 = _local_prompt(prompt_name, [{"role": "user", "content": v2_text}])

    before_v1 = local_v1.compile(country="Japan")
    before_v2 = local_v2.compile(country="Japan")
    assert before_v1 == [
        {"role": "user", "content": "V1: What\x27s the capital of Japan? Answer with one word."}
    ]
    assert before_v2 == [
        {"role": "user", "content": "V2: What\x27s the capital of Japan? Answer with one word."}
    ]

    # Backend returns structured text blocks plus the synthetic empty system message.
    v1_backend_messages = [
        {"role": "system", "content": [{"type": "text", "text": ""}]},
        {"role": "user", "content": [{"type": "text", "text": user_text}]},
    ]
    v2_backend_messages = [
        {"role": "system", "content": [{"type": "text", "text": ""}]},
        {"role": "user", "content": [{"type": "text", "text": v2_text}]},
    ]

    def fake_send(self, request, **kwargs):
        url = request.url
        if "label=production" in url:
            return _make_response(url, _backend_template_payload(prompt_name, "v1", v1_backend_messages))
        if "version=v2" in url:
            return _make_response(url, _backend_template_payload(prompt_name, "v2", v2_backend_messages))
        raise AssertionError(f"Unexpected URL: {url}")

    with patch.object(requests.Session, "send", fake_send):
        fetched_by_label = Prompt.get_template_by_name(
            prompt_name,
            label="production",
            fi_api_key="test-key",
            fi_secret_key="test-secret",
            fi_base_url="https://api.example.test",
        )
        fetched_by_version = Prompt.get_template_by_name(
            prompt_name,
            version="v2",
            fi_api_key="test-key",
            fi_secret_key="test-secret",
            fi_base_url="https://api.example.test",
        )

    after_label = fetched_by_label.compile(country="Japan")
    after_version = fetched_by_version.compile(country="Japan")

    assert after_label == before_v1
    assert after_version == before_v2
    for compiled in (after_label, after_version):
        assert all(msg["role"] != "system" for msg in compiled)
        for msg in compiled:
            assert isinstance(msg["content"], str)
            assert "[{\x27text\x27:" not in msg["content"]
            assert "[{\x27type\x27:" not in msg["content"]

    prompt_cache.invalidate(prompt_name)


def test_compile_preserves_non_empty_system_message():
    prompt = _local_prompt(
        "sys-prompt",
        [
            {"role": "system", "content": [{"type": "text", "text": "You are a {{persona}}."}]},
            {"role": "user", "content": [{"type": "text", "text": "Say hi to {{name}}."}]},
        ],
    )

    compiled = prompt.compile(persona="concise assistant", name="Ada")
    assert compiled == [
        {"role": "system", "content": "You are a concise assistant."},
        {"role": "user", "content": "Say hi to Ada."},
    ]


def test_compile_preserves_multimodal_parts_and_does_not_mutate_template():
    original_parts = [
        {"type": "text", "text": "Describe {{subject}} in detail."},
        {"type": "image_url", "image_url": {"url": "https://example.com/chart.png"}},
    ]
    prompt = _local_prompt(
        "multimodal-prompt",
        [
            {"role": "system", "content": [{"type": "text", "text": ""}]},
            {"role": "user", "content": original_parts},
        ],
    )

    compiled = prompt.compile(subject="this chart")
    assert compiled == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Describe this chart in detail."},
                {"type": "image_url", "image_url": {"url": "https://example.com/chart.png"}},
            ],
        }
    ]
    # Original template messages must remain unmodified for repeated compiles.
    assert original_parts[0]["text"] == "Describe {{subject}} in detail."


def test_compile_preserves_text_block_with_extra_provider_metadata():
    prompt = _local_prompt(
        "cached-block-prompt",
        [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "Context for {{topic}}",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            }
        ],
    )

    compiled = prompt.compile(topic="routing")
    assert compiled == [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "Context for routing",
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
    ]


def test_compile_normalizes_placeholder_messages_and_message_base():
    prompt = _local_prompt(
        "placeholder-prompt",
        [
            MessageBase(role="system", content=[{"type": "text", "text": "   "}]),
            {"type": "placeholder", "name": "history"},
            MessageBase(role="user", content=[{"type": "text", "text": "Next: {{q}}"}]),
        ],
    )

    compiled = prompt.compile(
        q="summary",
        history=[
            {"role": "system", "content": [{"type": "text", "text": ""}]},
            {"role": "assistant", "content": [{"type": "text", "text": "Earlier {{q}}"}]},
        ],
    )
    assert compiled == [
        {"role": "assistant", "content": "Earlier summary"},
        {"role": "user", "content": "Next: summary"},
    ]
