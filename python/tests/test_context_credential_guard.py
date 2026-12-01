"""A Context credential is a key: it is never sent over plain http to a host that is not loopback
unless the caller opts in. Runs without ``FI_ALLOW_INSECURE_HTTP``."""

from __future__ import annotations

import fi.platform as fp
import pytest
from fi.utils import _http_guard as guard


@pytest.fixture(autouse=True)
def _no_opt_in(monkeypatch):
    monkeypatch.delenv("FI_ALLOW_INSECURE_HTTP", raising=False)


@pytest.mark.parametrize(
    "value, holds_key",
    [
        ("Context cred-1.secret", True),
        ("context cred-1.secret", True),
        ("Context", False),
        ("Context   ", False),
        ("Bearer token", True),
        ("Digest username=x", False),
    ],
)
def test_authorization_schemes_that_hold_a_key(value, holds_key):
    assert guard.carries_key({"Authorization": value}) is holds_key


def test_context_credential_is_refused_over_plain_http_to_another_host():
    # A client the SDK creates is judged, and the refusal comes before any connection is made.
    with fp.Client(base_url="http://backend.test", auth=fp.ContextAuth("cred-1.secret"), max_retries=0) as client:
        with pytest.raises(ValueError) as exc:
            client.request("GET", "/model-hub/skills/contexts/")
    assert "cred-1.secret" not in str(exc.value)


def test_context_credential_to_plain_http_loopback_is_allowed_and_sent_directly():
    keyed = guard.carries_key({"Authorization": "Context cred-1.secret"})
    assert guard.requires_direct("http://127.0.0.1:8000/x", keyed, None, ValueError) == "loopback"
