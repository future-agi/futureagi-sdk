"""The spending limits are read out of the answer of the server, and the next change can build on them."""

from __future__ import annotations

import asyncio
import inspect
import json
import textwrap
from typing import Any, Dict, List

import httpx

from fi.fleet import AsyncFleetClient, FleetBudgetsClient, FleetClient


def cap(cap_id: str, scope: Dict[str, Any], window: str) -> Dict[str, Any]:
    kind = {"kind": window, "timezone": "UTC", "resetsAt": None} if window != "per_run" else {"kind": window}
    return {
        "capId": cap_id, "scope": scope, "window": kind, "availability": "available", "limit": 1_000_000,
        "editable": True,
    }


# In the order of a console: the organization, the workspace, then the agent that was asked for.
CAPS: List[Dict[str, Any]] = [
    cap("org_daily", {"kind": "org"}, "daily"),
    cap("workspace_daily", {"kind": "workspace"}, "daily"),
    cap("agent_daily", {"kind": "agent", "agentId": "agent_1"}, "daily"),
    cap("agent_run", {"kind": "agent", "agentId": "agent_1"}, "per_run"),
]


def test_snapshot_has_the_caps_and_the_revision_for_the_next_change() -> None:
    changes: List[Dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        caps = {"revision": f"rev_{len(changes) + 1}", "availability": "available", "caps": CAPS}
        if request.method == "PATCH":
            changes.append(json.loads(request.content))
            wanted = {change["capId"]: change["limit"] for change in changes[-1]["changes"]}
            saved = [{**row, "limit": wanted.get(row["capId"], row["limit"])} for row in CAPS]
            caps = {**caps, "revision": f"rev_{len(changes) + 1}", "caps": saved}
        return httpx.Response(200, json={"schemaVersion": "omega-workspace/v1", "costCaps": caps})

    client = FleetClient("http://127.0.0.1:4100", api_key="session", transport=httpx.MockTransport(answer))
    snapshot = client.budgets.get(agent_id="agent_1")
    assert (snapshot.revision, len(snapshot.caps), snapshot.caps[0].limit) == ("rev_1", 4, 1_000_000)

    # The example of the docstring, as it is written there, changes the limit of the agent and no other.
    exec(textwrap.dedent(inspect.getdoc(FleetBudgetsClient).split("::\n", 1)[1]), {"client": client})
    assert changes[0]["expectedRevision"] == "rev_1"
    assert changes[0]["changes"] == [{"capId": "agent_daily", "limit": 5_000_000}]

    updated = client.budgets.set({
        "agent_id": "agent_1", "expected_revision": "rev_2", "changes": [{"cap_id": "agent_run", "limit": None}]
    })
    assert (updated.revision, updated.caps[3].limit) == ("rev_3", None)

    async def read() -> Any:
        async with AsyncFleetClient(
            "http://127.0.0.1:4100", api_key="session", transport=httpx.MockTransport(answer)
        ) as other:
            return await other.budgets.get()

    assert asyncio.run(read()).caps == snapshot.caps
