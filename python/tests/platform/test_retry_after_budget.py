"""How long the platform client waits when the server names a `Retry-After`, and which POSTs it sends again after a 429."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fi.platform import (
    AsyncClient,
    Client,
    InternalServerError,
    RateLimitError,
    RequestOptions,
)
from fi.platform._transport import with_idempotency_key

KEYS = {"api_key": "synthetic-key", "secret_key": "synthetic-secret", "base_url": "https://api.futureagi.test"}
ID = "11111111-1111-4111-8111-111111111111"


class _Server:
    """Answers `status` with `retry_after` `times` times, then 200."""

    def __init__(self, status: int, retry_after: str, times: int = 1) -> None:
        self.status, self.retry_after, self.times = status, retry_after, times
        self.calls: list[httpx.Request] = []
        self.waits: list[float] = []

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if len(self.calls) <= self.times:
            return httpx.Response(self.status, json={"detail": "busy"}, headers={"Retry-After": self.retry_after})
        return httpx.Response(200, json={"status": True, "result": {}})

    def run(self, mode: str, call: Any, **settings: Any) -> Any:
        transport = httpx.MockTransport(self._answer)
        try:
            if mode == "sync":
                with patch("fi.platform._transport.time.sleep") as sleep:
                    return call(Client(**KEYS, **settings, http_client=httpx.Client(transport=transport)))

            async def scenario() -> Any:
                return await call(AsyncClient(**KEYS, **settings, http_client=httpx.AsyncClient(transport=transport)))

            with patch("fi.platform._transport.asyncio.sleep", new_callable=AsyncMock) as sleep:
                return asyncio.run(scenario())
        finally:
            self.waits = [entry.args[0] for entry in sleep.call_args_list]


def _read(client: Any) -> Any:
    return client.request("GET", "/x/")


def _keyed_write(client: Any) -> Any:
    body = {"kind": "github", "repository": "example/agent"}
    return client.request("POST", "/simulate/agents/scan/", body=body, options=with_idempotency_key(None, "scan-key"))


both = pytest.mark.parametrize("mode", ["sync", "async"])


@both
@pytest.mark.parametrize("status, call", [(429, _read), (503, _read), (429, _keyed_write)], ids=["429", "503", "keyed write"])
@pytest.mark.parametrize("asked, waited", [("5", 5.0), ("30", 30.0), ("31", 31.0), ("45", 45.0), ("60", 60.0), ("61", 30.0), ("3600", 30.0)])
def test_the_client_waits_and_tries_again(mode, status, call, asked, waited):
    server = _Server(status, asked)
    assert server.run(mode, call) == {}
    assert (len(server.calls), server.waits) == (2, [waited])


@both
def test_a_server_that_stays_busy_ends_in_the_error(mode):
    server = _Server(429, "120", times=9)
    with pytest.raises(RateLimitError):
        server.run(mode, _read)
    assert (len(server.calls), server.waits) == (3, [30.0, 30.0])


@both
def test_without_retries_a_long_wait_is_an_error_at_once(mode):
    server = _Server(429, "45")
    with pytest.raises(RateLimitError):
        server.run(mode, _read, max_retries=0)
    assert (len(server.calls), server.waits) == (1, [])


READS_WITH_POST = {
    "dashboards.query": lambda client, **kw: client.dashboards.query(
        workflow="observe", project_ids=[ID], time_range={"preset": "7D"}, metrics=[], granularity="day", **kw
    ),
    "dashboards.widgets.query": lambda client, **kw: client.dashboards.widgets.query(ID, ID, **kw),
    "evals.templates.list": lambda client, **kw: client.evals.templates.list(**kw),
    "file_knowledge_bases.files.list": lambda client, **kw: client.file_knowledge_bases.files.list(kb_id=ID, **kw),
    "simulation.environments.actors.validate": lambda client, **kw: client.simulation.environments.actors.validate(
        ID, op="remove", actor_id="a", **kw
    ),
    "simulation.environments.readiness.get_for_scenarios": lambda client, **kw: (
        client.simulation.environments.readiness.get_for_scenarios(ID, scenario_ids=["s"], **kw)
    ),
    "sql.run": lambda client, **kw: client.sql.run(project_id=ID, sql="select 1", start="2026-01-01", end="2026-01-02", **kw),
}


@both
@pytest.mark.parametrize("name", READS_WITH_POST)
def test_a_post_that_only_reads_is_sent_again_after_a_429(mode, name):
    server = _Server(429, "0")
    server.run(mode, READS_WITH_POST[name])
    assert [request.method for request in server.calls] == ["POST", "POST"]
    assert server.calls[0].content == server.calls[1].content


@both
@pytest.mark.parametrize("name", READS_WITH_POST)
def test_a_post_that_only_reads_is_sent_once_otherwise(mode, name):
    fault = _Server(503, "0")  # the work may have started
    with pytest.raises(InternalServerError):
        fault.run(mode, READS_WITH_POST[name])
    once = _Server(429, "0")
    with pytest.raises(RateLimitError):
        once.run(mode, lambda client: READS_WITH_POST[name](client, options=RequestOptions(max_retries=0)))
    assert (len(fault.calls), len(once.calls)) == (1, 1)


@both
def test_a_post_that_writes_is_still_sent_once_after_a_429(mode):
    server = _Server(429, "0")
    with pytest.raises(RateLimitError):
        server.run(mode, lambda client: client.datasets.create(new_dataset_name="x"))
    assert len(server.calls) == 1
