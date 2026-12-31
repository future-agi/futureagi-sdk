"""Creating a sandbox and reading its records, against a mock that takes and refuses what the service does."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fi import AsyncFutureAGIClient, FutureAGIClient
from fi._cli import sandbox as commands
from fi._cli.main import main
from fi.platform import AsyncClient, Client
from fi.sandbox import AsyncSandbox, Sandbox, Sandboxes

URL = "http://127.0.0.1:4100/omega/api"
KEYS = {"api_key": "synthetic-key", "secret_key": "synthetic-secret"}
CAPS = {
    "templates": [{"id": "base", "available": True}, {"id": "python-data", "available": True}],
    "sizes": [{"id": "small", "available": True}],
    "defaultTemplate": "base",
}
FIELDS = {"name", "template", "image", "size", "limits", "metadata", "envs"}
ACTIVITY = [
    {"at": f"2026-01-01T00:00:0{second}.000Z", "verb": "sandbox.exec", "outcome": "ok", "detail": {"exitCode": second}}
    for second in (3, 2, 1)
]


class _Service:
    """Keeps the bodies of the creates."""

    def __init__(self) -> None:
        self.created: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        route = f"{request.method} {request.url.path.partition('/workspace/sandboxes')[2]}"
        if route == "POST ":
            return self._create(json.loads(request.content))
        if route == "GET /settings":
            return httpx.Response(200, json={"settings": {}, "caps": CAPS})
        if route == "GET /sb-1/activity":
            return httpx.Response(200, json={"activity": ACTIVITY})
        if route == "POST /sb-1/snapshots/sn-1/restore":
            return httpx.Response(201, json={"sandbox": {"id": "sb-2", "state": "active"}})
        if route == "GET /sb-1/snapshots":
            return httpx.Response(200, json={"snapshots": [{"id": "sn-1", "createdAt": "2026-01-01T00:00:00.000Z"}]})
        states = {"POST /sb-1/hibernate": "hibernated", "POST /sb-1/resume": "active", "DELETE /sb-1": "destroyed"}
        if route == "GET ":
            return httpx.Response(200, json={"sandboxes": [{"id": "sb-1", "state": "active"}]})
        return httpx.Response(200, json={"schemaVersion": "v1", "sandbox": {"id": "sb-1", "state": states[route]}})

    def _create(self, body: dict) -> httpx.Response:
        self.created.append(body)
        refusal = None
        if body.keys() - FIELDS:
            refusal = "unsupported field(s)"
        elif {"template", "image"} <= body.keys():
            refusal = "Choose one of template or image"
        elif body.get("template", "base") not in ("base", "python-data"):
            refusal = "does not exist"
        if refusal:
            return httpx.Response(400, json={"message": refusal})
        return httpx.Response(201, json={"sandbox": {"id": "sb-1", "state": "active"}})


@pytest.fixture
def service() -> _Service:
    return _Service()


def _class(service, **arguments):
    http = httpx.Client(transport=httpx.MockTransport(service))
    return Sandbox.create(client=Client(**KEYS, base_url=URL, http_client=http), **arguments)


def _async_class(service, **arguments):
    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(service))
        return await AsyncSandbox.create(client=AsyncClient(**KEYS, base_url=URL, http_client=http), **arguments)

    return asyncio.run(run())


def _client(service, **arguments):
    http = httpx.Client(transport=httpx.MockTransport(service))
    return FutureAGIClient(**KEYS, platform_base_url=URL, http_client=http).sandboxes.create(**arguments)


def _async_client(service, **arguments):
    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(service))
        return await AsyncFutureAGIClient(**KEYS, platform_base_url=URL, http_client=http).sandboxes.create(**arguments)

    return asyncio.run(run())


CREATORS = pytest.mark.parametrize("create", [_class, _async_class, _client, _async_client])
CLIENTS = pytest.mark.parametrize("create", [_client, _async_client])


@CREATORS
@pytest.mark.parametrize(
    "arguments, sent",
    [
        ({}, {}),
        ({"name": "a"}, {"name": "a"}),
        ({"image": "registry/app:1"}, {"image": "registry/app:1"}),
        ({"template": "python-data", "size": "small"}, {"template": "python-data", "size": "small"}),
        ({"env": {"A": "b"}, "metadata": {"team": "x"}}, {"envs": {"A": "b"}, "metadata": {"team": "x"}}),
        ({"cpu": 2, "memory_gb": 0.5}, {"limits": {"cpus": 2, "memoryMb": 512}}),
    ],
)
def test_create_sends_only_what_was_asked_for(create, service, arguments, sent) -> None:
    assert create(service, **arguments).id == "sb-1"
    assert service.created == [sent]


@CLIENTS
def test_an_argument_goes_before_the_same_field_of_the_body(create, service) -> None:
    create(service, body={"name": "a", "template": "base"}, template="python-data")
    assert service.created == [{"name": "a", "template": "python-data"}]


def test_templates_and_sizes_of_the_server(service) -> None:
    http = httpx.Client(transport=httpx.MockTransport(service))
    offered = Sandbox.templates(client=Client(**KEYS, base_url=URL, http_client=http))
    assert offered == {"templates": CAPS["templates"], "sizes": CAPS["sizes"]}


@pytest.fixture
def api(service, monkeypatch) -> Sandboxes:
    http = httpx.Client(transport=httpx.MockTransport(service))
    sandboxes = Sandboxes(Client(**KEYS, base_url=URL, http_client=http))
    monkeypatch.setattr(commands, "_build_api", lambda _: sandboxes)
    return sandboxes


def test_a_change_of_state_returns_the_record_of_the_sandbox(api) -> None:
    sandbox = Sandbox("sb-1", api)
    assert [sandbox.hibernate(), sandbox.resume(), sandbox.delete()] == [
        {"id": "sb-1", "state": "hibernated"},
        {"id": "sb-1", "state": "active"},
        {"id": "sb-1", "state": "destroyed"},
    ]


def test_logs_with_a_limit_are_the_newest_in_order(api) -> None:
    sandbox = Sandbox("sb-1", api)
    assert [entry["detail"]["exitCode"] for entry in sandbox.logs()["activity"]] == [1, 2, 3]
    assert [entry["detail"]["exitCode"] for entry in sandbox.logs(limit=2)["activity"]] == [2, 3]


@pytest.mark.parametrize(
    "arguments, printed",
    [
        (["create"], "sb-1\tactive"),
        (["create", "--image", "registry/app:1"], "sb-1\tactive"),
        (["list"], "sb-1\tactive"),
        (["templates"], "Templates  base, python-data\nSizes      small"),
        (["hibernate", "sb-1"], "sb-1: hibernated"),
        (["resume", "sb-1"], "sb-1: active"),
        (["logs", "sb-1", "--limit", "1"], '2026-01-01T00:00:03.000Z  sandbox.exec  ok  {"exitCode": 3}'),
        (["snapshot", "list", "sb-1"], "sn-1\t2026-01-01T00:00:00.000Z"),
        (["snapshot", "restore", "sb-1", "sn-1"], "sb-1: restored sn-1 as sb-2"),
    ],
)
def test_the_command_line_names_states_and_new_sandboxes(api, capsys, arguments, printed) -> None:
    assert main(["sandbox", *arguments]) == 0
    assert capsys.readouterr().out == printed + "\n"
