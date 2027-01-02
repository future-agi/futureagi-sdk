"""The errors that somebody meets who uses fi.fleet for the first time say what is wrong."""

from __future__ import annotations

import asyncio
import inspect
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import httpx
import pytest

from fi import AsyncClient, AsyncFutureAGIClient, Client, FutureAGIClient
from fi.fleet import AsyncFleetClient, FleetAuthError, FleetClient, FleetError, FleetNotFoundError
from tests._fleet_calls import on_both

CLOSED = 403, {"error": {"code": "unauthenticated", "message": "Explicit workspace authority is required for Workforce."}}
UNKNOWN = 404, {"schemaVersion": "omega-os-agents/v1", "code": "not_found", "message": "Unknown agent: nope."}


def operator(request: httpx.Request) -> Any:
    """A console, asked with the key of its operator for an agent that is not there."""
    if request.url.path == "/workspace/conversations":
        return 200, {"conversations": []}
    if request.url.path.startswith("/os/agents/nope"):
        return UNKNOWN
    return CLOSED if "/workforce" in request.url.path else (404, {"code": "not_found", "message": "No such resource."})


@pytest.mark.parametrize("method", ["get", "deploy", "pause", "resume", "delete", "runs"])
def test_a_wrong_name_is_said_to_be_wrong_and_not_the_key(method: str) -> None:
    error, _ = on_both(method, operator, "nope", mode="auto")
    assert (type(error), error.message) == (FleetNotFoundError, "Unknown agent: nope.")


@pytest.mark.parametrize("method", ["get", "deploy", "pause", "delete"])
def test_other_answers_of_the_workforce_are_kept(method: str) -> None:
    def refused(request: httpx.Request) -> Any:
        forbidden = 403, {"error": {"code": "forbidden", "message": "Only an owner may do this."}}
        return forbidden if "/workforce" in request.url.path else operator(request)

    error, _ = on_both(method, refused, "nope", mode="auto")
    assert (type(error), error.message) == (FleetAuthError, "Only an owner may do this.")

    def there(request: httpx.Request) -> Any:
        return (200, {"id": "nope"}) if "/workforce" in request.url.path else operator(request)

    result, _ = on_both(method, there, "nope", mode="auto")
    assert not isinstance(result, Exception)


@pytest.mark.parametrize("page", ["<!doctype html>\n<html><h1>Not Found</h1></html>", "\n<HTML><body>404</body></HTML>"])
@pytest.mark.parametrize("call", [("list",), ("get", "a"), ("invoke", "a", "hello"), ("runs",), ("schedules.list",)])
def test_an_address_without_fleet_routes_is_named(call: Any, page: str) -> None:
    error, _ = on_both(call[0], lambda request: (404, page), *call[1:], mode="auto")
    assert isinstance(error, FleetNotFoundError)
    assert "OMEGA_CONSOLE_URL and OMEGA_API_KEY" in error.message
    assert "<" not in error.message
    assert error.details == {"raw": page.strip()}


class Recorder:
    """A server on this machine that notes every request."""

    def __init__(self, status: int = 200, **headers: str) -> None:
        self.requests: List[Dict[str, str]] = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self) -> None:
                recorder.requests.append({name.lower(): value for name, value in self.headers.items()})
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(status)
                for name, value in {"Content-Type": "application/json", "Content-Length": "2", **headers}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(b"{}")

            do_GET = do_POST = do_DELETE = answer

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "Recorder":
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture(autouse=True)
def _own_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OMEGA_CONSOLE_URL", "OMEGA_SERVER_URL", "OMEGA_API_KEY", "FI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FI_API_KEY", "platform-key")
    monkeypatch.setenv("FI_SECRET_KEY", "platform-secret")
    monkeypatch.setenv("FI_WORKSPACE_ID", "platform-workspace")


def use(fleet: Any) -> Any:
    """`list()`, `invoke()` and a stream of a sync or async fleet client. Returns the errors."""
    errors = []

    async def wait(call: Any) -> Any:
        found = call()
        if hasattr(found, "__aiter__"):
            return [event async for event in found]
        return await found if hasattr(found, "__await__") else found

    async def run() -> None:
        for call in (fleet.list, lambda: fleet.invoke("a", "hi", wait=False), lambda: fleet.stream_run("r1")):
            try:
                found = await wait(call)
                list(found) if hasattr(found, "__next__") else found
            except FleetError as error:
                errors.append(error)

    asyncio.run(run())
    return errors


@pytest.mark.parametrize("client_class", [Client, AsyncClient])
def test_the_platform_client_needs_the_address_of_a_console(client_class: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMEGA_API_KEY", "console-key")
    monkeypatch.setenv("OMEGA_CONSOLE_URL", "  ")
    with Recorder() as platform, Recorder() as console:
        client = client_class(base_url=platform.url)
        fleet = client.fleet
        assert client.fleet is fleet
        errors = use(fleet)
        assert [error.code for error in errors] == ["missing_address"] * 3
        assert "Set OMEGA_CONSOLE_URL and OMEGA_API_KEY to the address" in errors[0].message
        assert errors[0].message.endswith("Then read `client.fleet` again.")
        assert platform.requests == []
        monkeypatch.setenv("OMEGA_CONSOLE_URL", console.url)
        use(client.fleet)
        assert {r.get("authorization") for r in console.requests} == {"Bearer console-key"}


# Neither a console nor a key, or settings that no request can be made with.
SETTINGS: Any = [
    {},
    {"OMEGA_CONSOLE_URL": "localhost:4100"},
    {"OMEGA_CONSOLE_URL": "http://[::1"},
    {"OMEGA_CONSOLE_URL": "http://127.0.0.1:4100", "OMEGA_API_KEY": "a\nb", "OMEGA_ORG_ID": "a\nb"},
]


def assert_that_tools_can_read(client: Any) -> None:
    """Every attribute of the client can be read, and the first call says what is wrong with the settings of Fleet."""
    inspect.getmembers(client)
    mock.create_autospec(client)
    mock.MagicMock(spec=client)
    assert hasattr(client, "fleet")
    with pytest.raises((FleetError, httpx.InvalidURL)):
        found = client.fleet.approve("a")
        asyncio.run(found) if inspect.iscoroutine(found) else found


@pytest.mark.parametrize("settings", SETTINGS)
@pytest.mark.parametrize("client_class", [Client, AsyncClient, FutureAGIClient, AsyncFutureAGIClient])
def test_tools_that_read_every_attribute_of_a_client_work(
    client_class: Any, settings: Dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    assert_that_tools_can_read(client_class())


# What the platform client was given, and the time limit of Fleet: the time to wait for an answer, or 45 without one.
TIMEOUTS: Any = [
    (5, 5),
    (httpx.Timeout(30, connect=5), 30),
    ((3, 20, 10, 10), 20),
    (httpx.Timeout(None, connect=5), 45),
    (None, 45),
]


@pytest.mark.parametrize("timeout, seconds", TIMEOUTS)
@pytest.mark.parametrize("client_class", [Client, AsyncClient, FutureAGIClient, AsyncFutureAGIClient])
def test_every_timeout_of_the_platform_client_works(
    client_class: Any, timeout: Any, seconds: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_class(timeout=timeout)
    assert_that_tools_can_read(client)
    with Recorder() as console:
        monkeypatch.setenv("OMEGA_CONSOLE_URL", console.url)
        use(client.fleet)
        assert len(console.requests) >= 3
        assert client.fleet.timeout == seconds


@pytest.mark.parametrize("name", ["ALL_PROXY", "SSL_CERT_FILE"])
@pytest.mark.parametrize("client_class", [Client, AsyncClient, FutureAGIClient, AsyncFutureAGIClient])
def test_a_platform_client_that_reads_no_proxy_or_certificate_settings_works(
    client_class: Any, name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    certificates = tmp_path / "certificates.pem"
    certificates.write_text("no certificate")
    monkeypatch.setenv(name, {"ALL_PROXY": "unknown://127.0.0.1:1", "SSL_CERT_FILE": str(certificates)}[name])
    with pytest.raises((ValueError, OSError)) as refused:  # httpx refuses it
        httpx.Client()
    http_class = httpx.AsyncClient if "Async" in client_class.__name__ else httpx.Client
    client = client_class(http_client=http_class(trust_env=False))
    assert_that_tools_can_read(client)
    monkeypatch.setenv("OMEGA_CONSOLE_URL", "http://127.0.0.1:4100")
    with pytest.raises(refused.type):
        found = client.fleet.list()
        asyncio.run(found) if inspect.iscoroutine(found) else found


def test_an_address_is_read_without_blanks_and_named_without_a_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {"OMEGA_CONSOLE_URL": " \t", "OMEGA_SERVER_URL": "http://127.0.0.1:4242/ \n"}.items():
        monkeypatch.setenv(name, value)
    for client_class in (FleetClient, AsyncFleetClient):
        assert client_class().url == client_class("  ").url == "http://127.0.0.1:4242"
        for address in ("console.local", "console.local:4100", "me:hidden@console.local:4100", "ftp://console.local"):
            errors = use(client_class(address, "k", mode="console", max_retries=0))
            text = f"The address {address.rpartition('@')[2]!r} does not begin with http:// or https://."
            assert [error.message for error in errors] == [text] * 3
    monkeypatch.setenv("OMEGA_SERVER_URL", " ")
    assert FleetClient().url == AsyncFleetClient(" ").url == "http://127.0.0.1:4100"


@pytest.mark.parametrize("fleet_client", [FleetClient, AsyncFleetClient, lambda: Client().fleet, lambda: AsyncClient().fleet])
def test_a_console_gets_its_own_key_or_none(fleet_client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    with Recorder() as console:
        monkeypatch.setenv("OMEGA_CONSOLE_URL", console.url)
        use(fleet_client())
        assert len(console.requests) >= 3
        assert [r for r in console.requests if "authorization" in r or "platform-" in str(r)] == []
        console.requests.clear()
        monkeypatch.setenv("OMEGA_API_KEY", "console-key")
        use(fleet_client())
        assert {r.get("authorization") for r in console.requests} == {"Bearer console-key"}
        assert "platform-" not in str(console.requests)


@pytest.mark.parametrize("client_class", [FleetClient, AsyncFleetClient])
@pytest.mark.parametrize("own_http_client", [False, True])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_not_followed(client_class: Any, own_http_client: bool, status: int) -> None:
    options: Dict[str, Any] = {}
    if own_http_client:
        http_class = httpx.Client if client_class is FleetClient else httpx.AsyncClient
        options = {"http_client": http_class(follow_redirects=True), "mode": "console"}
    with Recorder() as other, Recorder(status, Location=f"http://localhost:{other.port}/os/agents") as console:
        errors = use(client_class(console.url, "console-key", **options))
    assert ["a redirect" in error.message for error in errors] == [True, True, True]
    assert (len(console.requests) >= 3, other.requests) == (True, [])


@pytest.mark.parametrize("client_class", [FleetClient, AsyncFleetClient])
def test_a_redirect_of_the_events_alone_is_not_followed(client_class: Any) -> None:
    hosts: List[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.path.endswith("/events"):
            return httpx.Response(307, headers={"Location": "http://localhost:4100/events"})
        return httpx.Response(201, json={"run": {"id": "r1", "status": "running"}})

    http_class = httpx.Client if client_class is FleetClient else httpx.AsyncClient
    http_client = http_class(transport=httpx.MockTransport(answer), follow_redirects=True)
    fleet = client_class("http://127.0.0.1:4100", "k", mode="console", http_client=http_client)

    async def read() -> None:
        events = fleet.stream("a", "hi")
        [event async for event in events] if hasattr(events, "__aiter__") else list(events)

    with pytest.raises(FleetError, match="a redirect"):
        asyncio.run(read())
    assert hosts == ["127.0.0.1", "127.0.0.1"]


@pytest.mark.parametrize("client_class", [FleetClient, AsyncFleetClient])
def test_a_server_that_does_not_answer_is_named(client_class: Any) -> None:
    def refuse(request: httpx.Request) -> Any:
        raise httpx.ConnectError("Connection refused")

    def message(**options: Any) -> str:
        fleet = client_class(max_retries=0, transport=httpx.MockTransport(refuse), **options)
        return use(fleet)[0].message

    assert message(url="http://me:hidden@10.0.0.9:4100") == "http://10.0.0.9:4100: Connection refused."
    assert message(url="http://127.0.0.1:4100").startswith("http://127.0.0.1:4100: Connection refused. Set OMEGA_CONSOLE_URL")


def test_a_wrong_name_is_named_before_the_reason_of_a_pause() -> None:
    for method in ("pause", "resume"):
        error, _ = on_both(method, operator, "nope", reason="r", mode="auto")
        assert error.message == "Unknown agent: nope."

        def there(request: httpx.Request) -> Any:
            return (200, {"id": "nope"}) if "/workforce" in request.url.path else operator(request)

        error, sent = on_both(method, there, "nope", reason="r", mode="auto")
        assert "does not take `reason`" in error.message
        assert [r.method for r in sent if "/workforce" in r.url.path] == ["GET"]


def test_an_agent_server_names_an_unknown_agent_too() -> None:
    def agent_server(request: httpx.Request) -> Any:
        if request.url.path == "/studio/v1/runs":
            return 200, {"runs": []}
        if request.url.path == "/studio/v1/entries/greet":
            return 200, {"id": "greet"}
        return 404, {"code": "entry_not_found", "message": "No entry nope."}

    error, _ = on_both("runs", agent_server, "nope", mode="studio")
    assert (type(error), error.message) == (FleetNotFoundError, "No entry nope.")
    page, _ = on_both("runs", agent_server, "greet", mode="studio")
    assert page == []


def test_other_texts_are_passed_on() -> None:
    error, _ = on_both("list", lambda request: (404, "no such upstream"), mode="console")
    assert error.message == "no such upstream"
    error, _ = on_both("list", lambda request: (500, "<html>Bad day</html>"), mode="console")
    assert error.message == "<html>Bad day</html>"
