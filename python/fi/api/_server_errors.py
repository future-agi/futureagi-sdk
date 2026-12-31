"""What the server says when it refuses a request, as an SDK error."""

import copy
import json
from typing import Any, Optional

import requests

from fi.utils.errors import InvalidAuthError

_KEY_HEADERS = ("X-Api-Key", "X-Secret-Key", "Authorization")

# A 403 with one of these codes is about the keys, like a 401.
_KEY_REFUSALS = (None, "authentication_failed", "not_authenticated")

_MAX_REASON = 2000  # characters


class RequestRefused(requests.HTTPError):
    """An HTTP error status with the server's reason. ``response`` is the answer, as on ``requests.HTTPError``.

    It is no ``SDKException``: callers may have a branch for each of the two.
    """

    def __init__(self, message: str, response: Optional[requests.Response] = None) -> None:
        super().__init__(message, response=response)

    def __reduce__(self):
        # A pickled error may be stored elsewhere, so it does not take the keys of the request with it.
        return type(self), (str(self), _without_request_secrets(self.response))


class InvalidAuthHTTPError(InvalidAuthError, RequestRefused):
    """A 401 that is an ``InvalidAuthError`` and also the ``requests.HTTPError`` some clients raised for it before."""

    def __init__(self, message: Optional[str] = None, response: Optional[requests.Response] = None) -> None:
        InvalidAuthError.__init__(self, message)
        self.response = response
        self.request = getattr(response, "request", None)

    __reduce__ = RequestRefused.__reduce__  # named here, so that one of SDKException cannot take its place


def _without_request_secrets(response: Optional[requests.Response]) -> Optional[requests.Response]:
    """A copy of ``response`` for pickle: its requests have no keys, and no hooks, which pickle refuses."""
    if not isinstance(response, requests.Response):
        return None
    kept = copy.copy(response)
    kept.history = [_without_request_secrets(earlier) for earlier in response.history]
    if isinstance(response.request, requests.PreparedRequest):
        kept.request = copy.copy(response.request)
        kept.request.hooks = requests.hooks.default_hooks()
        kept.request.headers = type(response.request.headers)(
            {name: value for name, value in response.request.headers.items() if name.title() not in _KEY_HEADERS}
        )
    return kept


def server_answer(response: requests.Response) -> Any:
    """The JSON of the answer, or None when it holds none."""
    try:
        return response.json()
    except ValueError:
        return None


def _body(response: requests.Response) -> dict:
    body = server_answer(response)
    return body if isinstance(body, dict) else {}


def without_keys(text: str, response: requests.Response) -> str:
    """``text`` without the keys the request was sent with, which a server or proxy may echo."""
    headers = getattr(getattr(response, "request", None), "headers", None) or {}
    for name in _KEY_HEADERS:
        value = headers.get(name)
        if value:
            value = value.decode("latin-1") if isinstance(value, bytes) else value
            for secret in (value, value.partition(" ")[2]):
                if secret:
                    text = text.replace(secret, "***")
    return text


def server_reason(response: requests.Response) -> Optional[str]:
    """The reason in the server's answer, or None when it gives none (an HTML page of a proxy, for example)."""
    body = server_answer(response)
    reasons = [body.get(key) for key in ("message", "detail", "error", "result")] if isinstance(body, dict) else []
    # Without one of these keys the answer itself is the reason, for example {"name": ["This field is required."]}.
    value: Any = next((reason for reason in reasons if reason), None) or body
    if body is None:
        value = str(getattr(response, "text", "") or "").strip()
        if value[:1] in ("<", "{", "[") or value == "null":  # a page or broken JSON, and not a sentence
            return None
    if not value:
        return None
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = without_keys(text, response)
    return text if len(text) <= _MAX_REASON else text[:_MAX_REASON] + "..."


def auth_error(response: requests.Response) -> InvalidAuthError:
    """The error of a 401 or 403. A 403 for another reason than the keys (a missing role, for example) names it."""
    if response.status_code == 403 and _body(response).get("code") not in _KEY_REFUSALS:
        return InvalidAuthError(server_reason(response))
    return InvalidAuthError()


def http_auth_error(response: requests.Response) -> InvalidAuthError:
    """``auth_error`` for the prompt and annotation clients, where a 401, and no 403, is a ``requests.HTTPError`` too."""
    return InvalidAuthHTTPError(response=response) if response.status_code == 401 else auth_error(response)


def request_refused(response: requests.Response) -> RequestRefused:
    """The error of any other status, where the client raises ``requests.HTTPError``."""
    phrase = getattr(response, "reason", None)
    status = f"HTTP {response.status_code} {phrase}" if isinstance(phrase, str) and phrase else f"HTTP {response.status_code}"
    return RequestRefused(f"{status}: {server_reason(response) or 'the server gave no reason'}", response)
