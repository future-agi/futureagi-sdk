"""The spending limits are read out of the answer of the server, and the next change can build on them."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List

import httpx

from fi.fleet import AsyncFleetClient, FleetClient

CAP: Dict[str, Any] = {
    "capId": "cap_1",
    "scope": {"kind": "org"},
    "window": {"kind": "daily", "timezone": "UTC", "resetsAt": None},
    "availability": "available",
    "limit": 1_000_000,
    "editable": True,
}


def test_snapshot_has_the_caps_and_the_revision_for_the_next_change() -> None:
    changes: List[Dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        caps = {"revision": "rev_1", "availability": "available", "caps": [CAP]}
        if request.method == "PATCH":
            changes.append(json.loads(request.content))
            caps = {**caps, "revision": "rev_2", "caps": [{**CAP, "limit": 5_000_000}]}
        return httpx.Response(200, json={"schemaVersion": "omega-workspace/v1", "costCaps": caps})

    # The example of the docstring.
    client = FleetClient("http://127.0.0.1:4100", api_key="session", transport=httpx.MockTransport(answer))
    snapshot = client.budgets.get(agent_id="agent_1")
    daily = next(cap for cap in snapshot.caps if cap.editable and cap.window["kind"] == "daily")
    updated = client.budgets.set({
        "agent_id": "agent_1",
        "expected_revision": snapshot.revision,
        "changes": [{"cap_id": daily.cap_id, "limit": 5_000_000}],
    })
    assert (snapshot.revision, snapshot.caps[0].limit) == ("rev_1", 1_000_000)
    assert (updated.revision, updated.caps[0].limit) == ("rev_2", 5_000_000)
    assert changes[0]["expectedRevision"] == "rev_1"
    assert changes[0]["changes"] == [{"capId": "cap_1", "limit": 5_000_000}]

    async def read() -> Any:
        async with AsyncFleetClient(
            "http://127.0.0.1:4100", api_key="session", transport=httpx.MockTransport(answer)
        ) as other:
            return await other.budgets.get()

    assert asyncio.run(read()) == snapshot
