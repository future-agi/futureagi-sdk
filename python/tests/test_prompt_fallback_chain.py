"""Unit and HTTP integration tests for caller-defined prompt fallback selectors and chains."""

from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from fi.prompt import Prompt, PromptFallbackSelector, PromptTemplate
from fi.utils.errors import InvalidAuthError, TemplateNotFound


def _template_payload(name: str, version: str, label: str = "") -> dict[str, Any]:
    return {
        "status": True,
        "result": {
            "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{name}-{version}")),
            "name": name,
            "version": version,
            "messages": [{"role": "user", "content": f"hello from {version} ({label})"}],
            "model_configuration": {"model_name": "gpt-4o-mini"},
        },
    }


class _PromptStubServer:
    def __init__(self, responder: Any) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self._responder = responder
        calls = self.calls

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                calls.append((parsed.path, params))
                status, body = responder(parsed.path, params)
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _PromptStubServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()


def test_custom_fallback_chain_evaluates_in_order_and_respects_precedence() -> None:
    def responder(path: str, params: dict[str, str]) -> tuple[int, dict[str, Any]]:
        if params.get("label") == "canary":
            return 404, {"detail": "not found"}
        if params.get("label") == "staging":
            return 403, {"detail": "forbidden"}
        if params.get("version") == "v2":
            return 200, _template_payload(params["name"], "v2", "pinned")
        return 404, {"detail": "not found"}

    with _PromptStubServer(responder) as srv:
        p = Prompt.get_template_by_name(
            "checkout-prompt",
            environment="canary",
            fallback_chain=[
                PromptFallbackSelector(environment="staging"),
                PromptFallbackSelector(version="v2"),
                {"default": True},
            ],
            fi_api_key="k",
            fi_secret_key="s",
            fi_base_url=srv.base_url,
            allow_insecure_http=True,
            ttl_sec=0,
        )
        assert p.template is not None
        assert p.template.version == "v2"
        assert [c[1] for c in srv.calls] == [
            {"name": "checkout-prompt", "label": "canary"},
            {"name": "checkout-prompt", "label": "staging"},
            {"name": "checkout-prompt", "version": "v2"},
        ]


def test_exhausted_chain_raises_actionable_missing_or_auth_error() -> None:
    def missing_responder(path: str, params: dict[str, str]) -> tuple[int, dict[str, Any]]:
        del path, params
        return 404, {"detail": "missing"}

    with _PromptStubServer(missing_responder) as srv:
        with pytest.raises(TemplateNotFound, match=r"label=canary: not found.*version=v1: not found"):
            Prompt.get_template_by_name(
                "missing-tpl",
                label="canary",
                fallback_chain=[PromptFallbackSelector(version="v1")],
                fi_api_key="k",
                fi_secret_key="s",
                fi_base_url=srv.base_url,
                allow_insecure_http=True,
                ttl_sec=0,
            )

        # Static fallback PromptTemplate is still honored when all candidates are missing.
        static_fb = PromptTemplate(name="missing-tpl", messages=[{"role": "user", "content": "local"}])
        p = Prompt.get_template_by_name(
            "missing-tpl",
            label="canary",
            fallback_selector=PromptFallbackSelector(label="staging"),
            fallback=static_fb,
            fi_api_key="k",
            fi_secret_key="s",
            fi_base_url=srv.base_url,
            allow_insecure_http=True,
            ttl_sec=0,
        )
        assert p.template is not None
        assert p.template.messages is not None
        msg0 = p.template.messages[0]
        assert (msg0["content"] if isinstance(msg0, dict) else msg0.content) == "local"

    def auth_responder(path: str, params: dict[str, str]) -> tuple[int, dict[str, Any]]:
        del path
        if params.get("label") == "restricted":
            return 403, {"detail": "denied"}
        return 404, {"detail": "missing"}

    with _PromptStubServer(auth_responder) as srv:
        # Unauthorized candidate in exhausted chain must raise InvalidAuthError and never bypass to static fallback.
        static_fb = PromptTemplate(name="auth-tpl", messages=[{"role": "user", "content": "local"}])
        with pytest.raises(InvalidAuthError, match=r"label=restricted: unauthorized"):
            Prompt.get_template_by_name(
                "auth-tpl",
                label="restricted",
                fallback_chain=[PromptFallbackSelector(label="staging")],
                fallback=static_fb,
                fi_api_key="k",
                fi_secret_key="s",
                fi_base_url=srv.base_url,
                allow_insecure_http=True,
                ttl_sec=0,
            )


def test_prompt_open_supports_caller_fallback_chain_and_backward_compatible_default() -> None:
    def responder(path: str, params: dict[str, str]) -> tuple[int, dict[str, Any]]:
        if params.get("label") == "staging":
            return 200, _template_payload(params["name"], "v3", "staging")
        if path.endswith("get-template-by-name/"):
            return 200, _template_payload(params["name"], "v1", "default")
        return 404, {"detail": "not found"}

    with _PromptStubServer(responder) as srv:
        p = Prompt(
            template=PromptTemplate(name="open-tpl", messages=[{"role": "user", "content": "hi"}]),
            fi_api_key="k",
            fi_secret_key="s",
            fi_base_url=srv.base_url,
            allow_insecure_http=True,
        )
        srv.calls.clear()
        opened = p.open(fallback_chain=[PromptFallbackSelector(label="staging")])
        assert opened.template is not None
        assert opened.template.version == "v3"
        assert [c[1] for c in srv.calls] == [
            {"name": "open-tpl", "label": "production"},
            {"name": "open-tpl", "label": "staging"},
        ]

        # Backward-compatible default path (production -> default when allow_default_fallback=True).
        srv.calls.clear()
        default_p = Prompt.get_template_by_name(
            "open-tpl",
            allow_default_fallback=True,
            fi_api_key="k",
            fi_secret_key="s",
            fi_base_url=srv.base_url,
            allow_insecure_http=True,
            ttl_sec=0,
        )
        assert default_p.template is not None
        assert default_p.template.version == "v1"


def test_empty_selector_raises_value_error() -> None:
    with pytest.raises(ValueError, match="at least one of version, label, environment, or default"):
        Prompt.get_template_by_name(
            "bad-selector",
            fallback_selector=PromptFallbackSelector(),
            fi_api_key="k",
            fi_secret_key="s",
            fi_base_url="http://127.0.0.1:9",
            allow_insecure_http=True,
            ttl_sec=0,
        )
