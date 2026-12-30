"""Keys and ids are checked before a request is made, and errors never show a key."""

from __future__ import annotations

from typing import Any, Dict

import httpx
import pytest

from fi.fleet import REDACTED, AsyncFleetClient, FleetClient, FleetError, FleetValidationError, mask_secrets, mask_value
from tests._fleet_calls import on_both

KEY = "abcd1234efgh5678"


@pytest.mark.parametrize("client_class", [FleetClient, AsyncFleetClient])
@pytest.mark.parametrize(
    ("options", "name"),
    [
        ({"api_key": KEY + "\u00e9"}, "api_key"),
        ({"api_key": KEY + "\nx"}, "api_key"),
        ({"headers": {"X-Api-Key": KEY + "\r\nx"}}, "X-Api-Key"),
        ({"org_id": KEY + "\u00e9"}, "X-Omega-Org"),
        ({"workspace_id": KEY + "\x00"}, "X-Omega-Workspace"),
    ],
)
def test_a_damaged_key_is_named_and_not_shown(client_class: Any, options: Dict[str, Any], name: str) -> None:
    with pytest.raises(FleetValidationError) as caught:
        client_class("http://127.0.0.1:4100", **options)
    error = caught.value
    assert f"The value of {name} cannot be sent" in str(error)
    assert KEY not in f"{error!s} {error!r} {error.args!r} {error.__cause__!r} {error.__context__!r}"


def test_white_space_around_a_key_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMEGA_API_KEY", f"{KEY}\n")
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"agents": []})

    for api_key in (f" {KEY}\n", None):
        FleetClient("http://127.0.0.1:4100", api_key=api_key, transport=httpx.MockTransport(answer)).list()
    assert seen == [f"Bearer {KEY}"] * 2


@pytest.mark.parametrize("client_class", [FleetClient, AsyncFleetClient])
def test_a_header_without_a_text_is_refused(client_class: Any) -> None:
    # As from `os.environ.get` of a variable that is not set.
    with pytest.raises(FleetValidationError) as caught:
        client_class("http://127.0.0.1:4100", headers={"X-Team": None})
    assert (caught.value.code, caught.value.message) == (
        "invalid_header", "The value of X-Team is None: pass a string, or leave the header out."
    )
    with pytest.raises(FleetValidationError) as caught:
        client_class("http://127.0.0.1:4100", headers={"X-Api-Key": 839201})
    assert "X-Api-Key is no text" in str(caught.value)
    assert "839201" not in str(caught.value)
    client_class("http://127.0.0.1:4100", headers={"X-Team": b"blue"})


def test_an_idempotency_key_is_checked() -> None:
    error, sent = on_both("invoke", lambda request: (201, {}), "a", "hi", idempotency_key="k\nx")
    assert (error.code, sent) == ("invalid_header", [])


@pytest.mark.parametrize("value", ["", " ", ".", "..", None])
@pytest.mark.parametrize(
    "method", ["get", "deploy", "delete", "get_run", "logs", "fork", "approve", "pause", "schedules.delete", "triggers.delete"]
)
def test_an_id_that_would_reach_another_route_is_refused(method: str, value: Any) -> None:
    error, sent = on_both(method, lambda request: (200, {}), value)
    assert isinstance(error, FleetValidationError)
    assert sent == []


def test_an_empty_trigger_secret_is_refused() -> None:
    error, sent = on_both("triggers.fire", lambda request: (202, {}), "t1", {"a": 1}, secret="")
    assert "`secret` of the trigger is empty" in error.message
    assert sent == []


def test_keys_are_masked_in_text() -> None:
    aws, google = "AKIA" + "ABCDEFGH12345678", "AIza" + "a1B2-" * 7
    for text in (f'{{"api_key": "{KEY}"}}', f"used {aws} here", f"used {google} here"):
        masked = mask_secrets(text)
        assert REDACTED in masked
        assert not any(secret in masked for secret in (KEY, aws, google))
    assert mask_secrets("abcdefgh", ["abcd", "abcdefgh"]) == REDACTED


def test_secrets_from_a_generator_are_masked_everywhere() -> None:
    error = FleetError(message=KEY, details={"a": [KEY, {"b": KEY}]}, secrets=(key for key in [KEY]))
    assert KEY not in f"{error} {error.details}"


def test_error_codes_and_token_counts_stay_readable() -> None:
    refusal = {"error": {"code": "omega_human_session_required", "message": "Sign in.", "detail": {"tokens": 128}}}
    error, _ = on_both("approve", lambda request: (403, refusal), "a1")
    assert (error.code, error.details) == ("omega_human_session_required", {"tokens": 128})
    assert mask_value({"token": KEY, "tokens": 128}) == {"token": REDACTED, "tokens": 128}
    assert mask_value({"inputTokens": 5, "token_count": 7, "maxTokens": 1.5}) == {
        "inputTokens": 5, "token_count": 7, "maxTokens": 1.5
    }
    assert mask_value({"token": 839201, "accessToken": 839201, "has_token": True}) == {
        "token": REDACTED, "accessToken": REDACTED, "has_token": REDACTED
    }
    for key in ("omega_live_a1b2c3d4e5", "omega_live_AbCdEfGhIjKl", "fi_" + "abcdefghij" * 3):
        assert mask_secrets(f"used {key} here") == f"used {REDACTED} here"
    for code in ("omega_human_session_required", "omega_os_agents_unavailable", "fi_workspace_required"):
        assert mask_secrets(code) == code
