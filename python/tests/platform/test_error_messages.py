"""The text of an APIError names what the server said is wrong."""

from __future__ import annotations

import httpx
import pytest
from fi.platform._errors import error_from_response

SIDE = {"field": "side", "message": "This must be one of: caller, world."}
MAX_ACTIVE = {"field": "max_active", "message": "This must be 1 or more."}
ID = {"field": "id", "message": "The id 'M 1' is not valid; use 1 to 64 lowercase letters, digits or underscores."}
NAME = {"field": "name", "message": "Give them a name."}
UNKNOWN_LIMIT = {"field": None, "message": "This is not an actor limit."}
LIMITS = "Fix the limits marked before saving."
APPROVAL = "no actor in this scenario may take approvals.put, so the approval could never be recorded"
FAULT = f"Scenario refund-001 has a test condition the test world cannot apply: {APPROVAL}"


def _fault(scenario, index, field, message):
    return {"scenario": scenario, "index": index, "field": field, "message": message}


@pytest.mark.parametrize(
    "body, text",
    [
        pytest.param(
            {"problems": [MAX_ACTIVE], "error": "limits_invalid", "message": LIMITS, "retryable": False},
            "400 Fix the limits marked before saving. max_active: This must be 1 or more.",
            id="a general message",
        ),
        pytest.param(
            {"problems": [UNKNOWN_LIMIT, UNKNOWN_LIMIT], "error": "limits_invalid", "message": LIMITS, "retryable": False},
            "400 Fix the limits marked before saving. This is not an actor limit.",
            id="reasons without a field",
        ),
        pytest.param(
            {"problems": [SIDE], "error": "actor_invalid", "message": SIDE["message"], "retryable": False},
            "400 side: This must be one of: caller, world.",
            id="the only reason as the message",
        ),
        pytest.param(
            {"problems": [ID, NAME], "error": "actor_invalid", "message": f"{ID['message']} {NAME['message']}", "retryable": False},
            f"400 id: {ID['message']}; name: Give them a name.",
            id="all reasons as the message",
        ),
        pytest.param(
            {
                "problems": [_fault("refund-001", 0, "approval", APPROVAL)],
                "error": "fault_invalid",
                "message": f"{FAULT}. Ask the builder chat to fix it",
                "retryable": False,
            },
            f"400 {FAULT}. Ask the builder chat to fix it",
            id="the only reason inside a sentence",
        ),
        pytest.param(
            {
                "problems": [_fault("refund-001", 0, "approval", APPROVAL), _fault("refund-002", 0, "approval", APPROVAL)],
                "error": "fault_invalid",
                "message": f"{FAULT} (and 1 more). Ask the builder chat to fix it",
                "retryable": False,
            },
            f"400 {FAULT} (and 1 more). Ask the builder chat to fix it",
            id="the same reason for two scenarios inside a sentence",
        ),
        pytest.param(
            {
                "problems": [
                    _fault("refund-001", 0, "approval", APPROVAL),
                    _fault("refund-002", 1, "action", "wipe is not one of this agent's tools"),
                    _fault("refund-003", 0, None, "a scenario's test conditions could not be read"),
                ],
                "error": "fault_invalid",
                "message": f"{FAULT} (and 2 more). Ask the builder chat to fix it",
                "retryable": False,
            },
            f"400 {FAULT} (and 2 more). Ask the builder chat to fix it. refund-002 action: wipe is not one of this agent's tools; "
            "refund-003: a scenario's test conditions could not be read",
            id="one reason inside a sentence and others",
        ),
        pytest.param({"problems": [SIDE]}, "400 side: This must be one of: caller, world.", id="no message"),
        pytest.param({"message": "Refused.", "problems": []}, "400 Refused.", id="no problems"),
        pytest.param(
            {"message": "Refused.", "problems": ["text", None, {"field": "side"}, {"field": "side", "message": ["a"]}]},
            "400 Refused.",
            id="problems without a text",
        ),
        pytest.param({"message": "Refused.", "problems": "text"}, "400 Refused.", id="problems that are not a list"),
    ],
)
def test_a_refusal_gives_each_reason_once_with_its_field(body, text):
    error = error_from_response(httpx.Response(400, json=body))
    assert str(error) == text and error.body == body
