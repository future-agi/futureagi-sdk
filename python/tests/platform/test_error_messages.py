"""The text of an APIError names what the server said is wrong."""

from __future__ import annotations

import httpx
import pytest
from fi.platform._errors import error_from_response

SIDE = {"field": "side", "message": "This must be one of: caller, world."}
MAX_ACTIVE = {"field": "max_active", "message": "This must be 1 or more."}


@pytest.mark.parametrize(
    "body, text",
    [
        pytest.param(
            {"error": "limits_invalid", "message": "Fix the limits marked before saving.", "problems": [MAX_ACTIVE]},
            "400 Fix the limits marked before saving. max_active: This must be 1 or more.",
            id="a general message",
        ),
        pytest.param(
            {"error": "actor_invalid", "message": SIDE["message"], "problems": [SIDE, MAX_ACTIVE]},
            "400 side: This must be one of: caller, world.; max_active: This must be 1 or more.",
            id="the first problem as the message",
        ),
        pytest.param({"problems": [SIDE]}, "400 side: This must be one of: caller, world.", id="no message"),
        pytest.param({"message": "Refused.", "problems": []}, "400 Refused.", id="no problems"),
        pytest.param(
            {"message": "Refused.", "problems": ["text", None, {"field": "side"}, {"message": "no field"}]},
            "400 Refused.",
            id="problems without a field and a message",
        ),
        pytest.param({"message": "Refused.", "problems": "text"}, "400 Refused.", id="problems that are not a list"),
    ],
)
def test_a_refusal_names_the_fields_the_server_lists(body, text):
    error = error_from_response(httpx.Response(400, json=body))
    assert str(error) == text and error.body == body
