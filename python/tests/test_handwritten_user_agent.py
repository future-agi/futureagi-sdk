"""User-Agent identification for hand-written Python SDK surfaces vs base classes and fi.platform."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Dict, List, Optional

import httpx
import pytest
from fi import __version__
from fi.annotations import Annotation
from fi.api.apikeys import ProviderAPIKeyClient
from fi.api.auth import APIKeyAuth, HttpClient
from fi.api.types import ApiKey, HttpMethod, ModelProvider, RequestConfig
from fi.client import Client as LegacyClient
from fi.datasets.dataset import Dataset
from fi.kb.client import KnowledgeBase
from fi.kb.types import KnowledgeBaseConfig
from fi.platform import Client as PlatformClient
from fi.prompt.client import Prompt
from fi.queues.client import AnnotationQueue
from fi.utils import _user_agent as ua_mod

EXPECTED_HANDWRITTEN_UA = f"futureagi-python-handwritten/{__version__}"
EXPECTED_PLATFORM_UA = f"futureagi-python/{__version__}"


class _RecorderServer:
    """Loopback HTTP server recording every incoming request's headers."""

    def __init__(self, body: Optional[Dict] = None) -> None:
        self.recorded_user_agents: List[Optional[str]] = []
        response_bytes = json.dumps(body or {"status": True, "result": {}, "results": []}).encode("utf-8")
        recorded = self.recorded_user_agents

        class _Handler(BaseHTTPRequestHandler):
            def _reply(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length:
                    self.rfile.read(length)
                recorded.append(self.headers.get("User-Agent"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response_bytes)))
                self.end_headers()
                self.wfile.write(response_bytes)

            do_GET = _reply
            do_POST = _reply
            do_PATCH = _reply
            do_DELETE = _reply

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_RecorderServer":
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _ping(client: HttpClient, base_url: str, headers: Optional[Dict[str, str]] = None) -> None:
    client.request(RequestConfig(method=HttpMethod.GET, url=f"{base_url}/ping", headers=headers))


def test_handwritten_surfaces_send_handwritten_user_agent() -> None:
    with _RecorderServer() as server:
        clients = [
            Dataset(fi_api_key="k", fi_secret_key="s", fi_base_url=server.base_url),
            Prompt(fi_api_key="k", fi_secret_key="s", fi_base_url=server.base_url),
            KnowledgeBase(fi_api_key="k", fi_secret_key="s", fi_base_url=server.base_url),
            AnnotationQueue(fi_api_key="k", fi_secret_key="s", fi_base_url=server.base_url),
            Annotation(fi_api_key="k", fi_secret_key="s", fi_base_url=server.base_url),
            ProviderAPIKeyClient(
                ApiKey(provider=ModelProvider.OPENAI, key="pk"),
                fi_api_key="k",
                fi_secret_key="s",
                fi_base_url=server.base_url,
            ),
            LegacyClient(fi_api_key="k", fi_secret_key="s", fi_base_url=server.base_url),
        ]
        try:
            for client in clients:
                _ping(client, server.base_url)
        finally:
            for client in clients:
                client.close()

        assert server.recorded_user_agents == [EXPECTED_HANDWRITTEN_UA] * len(clients)


def test_handwritten_classmethods_and_kb_upload_send_handwritten_user_agent() -> None:
    payload = {
        "status": True,
        "result": {"kb_id": "00000000-0000-4000-8000-000000000001", "kb_name": "docs", "file_ids": []},
        "results": [],
    }
    with _RecorderServer(body=payload) as server:
        Prompt.list_templates(fi_api_key="k", fi_secret_key="s", fi_base_url=server.base_url)
        Prompt.set_default_version(
            template_name="t",
            version="v1",
            fi_api_key="k",
            fi_secret_key="s",
            fi_base_url=server.base_url,
        )
        Prompt.get_template_labels(
            template_name="t",
            fi_api_key="k",
            fi_secret_key="s",
            fi_base_url=server.base_url,
        )
        ProviderAPIKeyClient.list_api_keys(
            fi_api_key="k",
            fi_secret_key="s",
            fi_base_url=server.base_url,
        )
        kb = KnowledgeBase(fi_api_key="k", fi_secret_key="s", fi_base_url=server.base_url)
        try:
            kb.create_kb(name="docs")
        finally:
            kb.close()

        assert server.recorded_user_agents == [EXPECTED_HANDWRITTEN_UA] * 5


@pytest.mark.parametrize(
    "override_headers,expected",
    [
        ({"User-Agent": "custom-caller/2.0"}, "custom-caller/2.0"),
        ({"user-agent": "custom-lower/3.0"}, "custom-lower/3.0"),
    ],
)
def test_caller_default_headers_win_over_handwritten_user_agent(
    override_headers: Dict[str, str],
    expected: str,
) -> None:
    with _RecorderServer() as server:
        dataset = Dataset(
            fi_api_key="k",
            fi_secret_key="s",
            fi_base_url=server.base_url,
            default_headers=override_headers,
        )
        try:
            _ping(dataset, server.base_url)
        finally:
            dataset.close()

        assert server.recorded_user_agents == [expected]


def test_per_request_user_agent_header_wins() -> None:
    with _RecorderServer() as server:
        prompt = Prompt(fi_api_key="k", fi_secret_key="s", fi_base_url=server.base_url)
        try:
            _ping(prompt, server.base_url, headers={"user-agent": "per-request/1.0"})
        finally:
            prompt.close()

        assert server.recorded_user_agents == ["per-request/1.0"]


def test_bare_http_client_and_api_key_auth_never_send_handwritten_token() -> None:
    class _CustomSubclass(APIKeyAuth):
        pass

    with _RecorderServer() as server:
        bare_http = HttpClient(base_url=server.base_url)
        bare_auth = APIKeyAuth(fi_api_key="k", fi_secret_key="s", fi_base_url=server.base_url)
        custom = _CustomSubclass(fi_api_key="k", fi_secret_key="s", fi_base_url=server.base_url)
        try:
            assert bare_http._user_agent is None
            assert bare_auth._user_agent is None
            assert custom._user_agent is None
            assert not any(k.lower() == "user-agent" for k in bare_http._default_headers)
            assert not any(k.lower() == "user-agent" for k in bare_auth._default_headers)
            assert not any(k.lower() == "user-agent" for k in custom._default_headers)
            for client in (bare_http, bare_auth, custom):
                _ping(client, server.base_url)
        finally:
            bare_http.close()
            bare_auth.close()
            custom.close()

        assert len(server.recorded_user_agents) == 3
        for ua in server.recorded_user_agents:
            assert ua is None or "futureagi-python-handwritten" not in ua


def test_generated_platform_client_keeps_platform_user_agent() -> None:
    seen: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["user-agent"])
        return httpx.Response(200, json={"status": True, "result": {}})

    with PlatformClient(
        api_key="k",
        secret_key="s",
        base_url="https://api.test",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    ) as client:
        client.request("GET", "/accounts/clients/")

    assert seen == [EXPECTED_PLATFORM_UA]


def test_prompt_get_and_delete_by_name_and_kb_update_send_handwritten_ua(tmp_path) -> None:
    sample = tmp_path / "note.txt"
    sample.write_text("hello", encoding="utf-8")
    template_payload = {
        "status": True,
        "result": {
            "id": "00000000-0000-4000-8000-000000000002",
            "name": "t",
            "version": "v1",
            "prompt_config": [{"messages": [{"role": "user", "content": "hi"}], "configuration": {"model_name": "gpt-4o-mini"}}],
        },
        "results": [],
    }
    with _RecorderServer(body=template_payload) as server:
        Prompt.get_template_by_name(
            "t",
            version="v1",
            fi_api_key="k",
            fi_secret_key="s",
            fi_base_url=server.base_url,
        ).close()
        Prompt.delete_template_by_name(
            "t",
            fi_api_key="k",
            fi_secret_key="s",
            fi_base_url=server.base_url,
        )
        assert server.recorded_user_agents == [EXPECTED_HANDWRITTEN_UA] * 3

    kb_payload = {
        "status": True,
        "result": {
            "id": "00000000-0000-4000-8000-000000000001",
            "name": "docs-v2",
            "files": ["note.txt"],
            "table_data": [{"id": "00000000-0000-4000-8000-000000000001", "name": "docs"}],
        },
    }
    with _RecorderServer(body=kb_payload) as server:
        kb = KnowledgeBase(fi_api_key="k", fi_secret_key="s", fi_base_url=server.base_url)
        kb.kb = KnowledgeBaseConfig(id="00000000-0000-4000-8000-000000000001", name="docs")
        try:
            kb.update_kb("docs", new_name="docs-v2", file_paths=[str(sample)])
        finally:
            kb.close()
        assert server.recorded_user_agents == [EXPECTED_HANDWRITTEN_UA] * 2


def test_handwritten_user_agent_falls_back_when_fi_version_missing(monkeypatch) -> None:
    import fi

    monkeypatch.delattr(fi, "__version__", raising=False)
    monkeypatch.setattr(ua_mod._metadata, "version", lambda pkg: "9.8.7" if pkg == "futureagi" else "0.0.0")
    assert ua_mod.handwritten_user_agent() == "futureagi-python-handwritten/9.8.7"

    monkeypatch.setattr(ua_mod._metadata, "version", lambda pkg: (_ for _ in ()).throw(RuntimeError("missing")))
    assert ua_mod.handwritten_user_agent() == "futureagi-python-handwritten/unknown"
