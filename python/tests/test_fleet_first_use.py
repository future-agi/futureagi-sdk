"""The errors that somebody meets who uses fi.fleet for the first time say what is wrong."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from fi.fleet import FleetAuthError, FleetNotFoundError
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


def test_other_texts_are_passed_on() -> None:
    error, _ = on_both("list", lambda request: (404, "no such upstream"), mode="console")
    assert error.message == "no such upstream"
    error, _ = on_both("list", lambda request: (500, "<html>Bad day</html>"), mode="console")
    assert error.message == "<html>Bad day</html>"
