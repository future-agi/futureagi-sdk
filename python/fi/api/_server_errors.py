"""What the server says when it refuses a request, as an SDK error."""

import copy
import json
from typing import Any, Optional

import requests

from fi.utils.errors import InvalidAuthError, SDKException

_KEY_HEADERS = ("X-Api-Key", "X-Secret-Key", "Authorization")

# A 403 with one of these codes is about the keys, like a 401.
_KEY_REFUSALS = (None, "authentication_failed", "not_authenticated")

_MAX_REASON = 2000  # characters


class RequestRefused(SDKException, requests.HTTPError):
    """An HTTP error status with the server's reason. ``response`` is the answer, as on ``requests.HTTPError``."""

    def __init__(self, message: Optional[str] = None, response: Optional[requests.Response] = None) -> None:
        super().__init__(message)
        self.response = response
        self.request = getattr(response, "request", None)

    def get_message(self) -> str:
        return self.custom_message or "The server refused the request."

    def get_error_code(self) -> str:
        return "REQUEST_REFUSED"

    def __reduce__(self):
        # A pickled error may be stored elsewhere, so it does not take the keys of the request with it.
        response = copy.copy(self.response)
        request = getattr(response, "request", None)
        if getattr(request, "headers", None):
            response.request = copy.copy(request)
            response.request.headers = type(request.headers)(
                {name: value for name, value in request.headers.items() if name.title() not in _KEY_HEADERS}
            )
        return type(self), (self.custom_message, response)


def _json(response: requests.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _body(response: requests.Response) -> dict:
    body = _json(response)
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
    body = _json(response)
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


def request_refused(response: requests.Response) -> RequestRefused:
    """The error of any other status."""
    phrase = getattr(response, "reason", None)
    status = f"HTTP {response.status_code} {phrase}" if isinstance(phrase, str) and phrase else f"HTTP {response.status_code}"
    return RequestRefused(f"{status}: {server_reason(response) or 'the server gave no reason'}", response)
