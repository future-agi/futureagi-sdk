"""One call on both fleet clients against answers made in the test."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List, Tuple

import httpx

from fi.fleet import AsyncFleetClient, FleetClient, FleetError

Answer = Tuple[int, Any]


def on_both(
    method: str, answer: Callable[[httpx.Request], Answer], *args: Any, mode: str = "console", **options: Any
) -> Tuple[Any, List[httpx.Request]]:
    """Call ``method`` (such as ``"schedules.create"``) on the sync and the async client. Returns what it returned, or
    the ``FleetError`` it raised, and its requests, after checking that both clients did the same."""
    outcomes = []
    for client_class in (FleetClient, AsyncFleetClient):
        requests: List[httpx.Request] = []

        def handle(request: httpx.Request, requests: List[httpx.Request] = requests) -> httpx.Response:
            requests.append(request)
            status, body = answer(request)
            return httpx.Response(status, text=body) if isinstance(body, str) else httpx.Response(status, json=body)

        client = client_class(
            "http://127.0.0.1:4100", api_key="test-key", mode=mode, retry_base_delay=0, poll_interval=0,
            transport=httpx.MockTransport(handle),
        )
        call: Any = client
        for name in method.split("."):
            call = getattr(call, name)

        async def run(call: Any = call) -> Any:
            found = call(*args, **options)
            return await found if hasattr(found, "__await__") else found

        try:
            result: Any = asyncio.run(run())
        except FleetError as error:
            result = error
        outcomes.append((result, requests))
    (first, sent), (second, sent_async) = outcomes
    assert [(r.method, str(r.url), r.content) for r in sent] == [(r.method, str(r.url), r.content) for r in sent_async]
    assert str(first) == str(second)
    return first, sent


def body(request: httpx.Request) -> Dict[str, Any]:
    return json.loads(request.content)
