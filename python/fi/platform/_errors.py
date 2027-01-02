"""One error hierarchy for every resource."""

from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING, Any

from fi.utils.errors import SDKException

if TYPE_CHECKING:
    import httpx


class FutureAGIError(SDKException):
    """Base class for every error this SDK raises.

    It derives from the package's existing `SDKException`, so one `except` covers
    errors from both the legacy modules and `fi.Client`.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)


class APIConnectionError(FutureAGIError):
    """The request never got a response (DNS, TLS, timeout, connection reset)."""


class ResponseValidationError(FutureAGIError):
    """The response did not match the API contract (raised only with `strict_responses=True`)."""

    def __init__(self, op_id: str, error: Exception, data: Any) -> None:
        super().__init__(f"{op_id}: response does not match the contract: {error}")
        self.op_id = op_id
        self.data = data


class ResponseShapeWarning(UserWarning):
    """The response did not match the contract; the raw JSON was returned instead of a model.

    With `strict_responses=True`: a field that servers of an older release do not send is missing.
    """


def _detach_response(response: Any) -> Any:
    """Return a copy of an httpx.Response without its live request or redirect history.

    `httpx.Response.request` retains authentication headers and the serialized
    request body. Detaching it preserves status, response headers, and response
    body on `APIError` without exposing credentials or request payloads through
    error inspection, logging, or pickling. Of the request, the copy tells the method
    and the address (without login, query and fragment), and how long the answer took.
    """
    import httpx

    if not isinstance(response, httpx.Response):
        return response
    try:
        content = response.content
    except Exception:
        content = b""
    headers = httpx.Headers(response.headers)
    # `content` is already decoded; with these headers httpx would decode it again.
    for name in ("content-encoding", "content-length"):
        headers.pop(name, None)
    copied = httpx.Response(status_code=response.status_code, headers=headers, content=content)
    with contextlib.suppress(RuntimeError):  # a response made without a request has neither
        address = response.request.url.copy_with(username="", password="", query=None, fragment=None)
        copied.request = httpx.Request(response.request.method, address)
        copied.elapsed = response.elapsed
    return copied


class APIError(FutureAGIError):
    """The API answered with an error status.

    `type`, `code` and `detail` come from the backend's error envelope
    (`{status: false, type, code, detail, ...}`) when it is present. A simulation
    environment refusal (`{error, message, retryable}`) gives its `error` as `code`.
    """

    status_code: int

    def __init__(self, message: str, *, response: httpx.Response, body: Any) -> None:
        super().__init__(message)
        self.response = _detach_response(response)
        self.status_code = response.status_code
        self.body = body
        envelope = body if isinstance(body, dict) else {}
        self.type: str | None = envelope.get("type")
        code = envelope.get("code")
        if not isinstance(code, str):
            code = envelope["error"] if isinstance(envelope.get("error"), str) else None
        self.code: str | None = code
        self.detail: Any = envelope.get("detail")
        self.request_id: str | None = response.headers.get("x-request-id")


class BadRequestError(APIError): ...
class AuthenticationError(APIError): ...
class PermissionDeniedError(APIError): ...
class PaymentRequiredError(APIError): ...  # feature not on the organization's plan
class NotFoundError(APIError): ...
class ConflictError(APIError): ...
class UnprocessableEntityError(APIError): ...
class RateLimitError(APIError): ...
class InternalServerError(APIError): ...


_BY_STATUS: dict[int, type[APIError]] = {
    400: BadRequestError,
    401: AuthenticationError,
    402: PaymentRequiredError,
    403: PermissionDeniedError,
    404: NotFoundError,
    409: ConflictError,
    422: UnprocessableEntityError,
    429: RateLimitError,
}


def _not_json(token: str) -> Any:
    """`parse_constant` for a strict-JSON operation: NaN and the infinities are not JSON."""
    raise ValueError(f"{token} is not a JSON value")


def _with_problems(message: str | None, problems: Any) -> str | None:
    """`message` with the `problems` a refusal lists (`[{field, message}]`), so that the text gives each reason once,
    with the scenario and field the server names."""
    reasons = [
        (" ".join(where for where in (problem.get("scenario"), problem.get("field")) if where and isinstance(where, str)), problem["message"])
        for problem in (problems if isinstance(problems, list) else [])
        if isinstance(problem, dict) and isinstance(problem.get("message"), str) and problem["message"]
    ]
    texts = [text for _, text in reasons]
    # Some refusals already carry one reason, or all of them joined with a space, as their message.
    if message in (*texts, " ".join(texts)):
        message = None
    # Others have a reason inside a longer sentence.
    listed = "; ".join(dict.fromkeys(f"{where}: {text}" if where else text for where, text in reasons if text not in (message or "")))
    if not message or not listed:
        return message or listed or None
    message = message.rstrip()
    return f"{message}{' ' if message.endswith(('.', '!', '?', ':')) else '. '}{listed}"


def error_from_response(response: httpx.Response, *, strict_json: bool = False, route: str | None = None) -> APIError:
    """The typed error for a non-2xx answer. With `strict_json` (the operation's policy), a
    body holding NaN or Infinity is read as text: the status and subclass stay, but no
    envelope field (type, code, detail, message) is taken from it. `route` (`GET /path/`) is
    named when a 404 has no JSON body, which is how the backend answers a route it does not have."""
    try:
        body: Any = response.json(parse_constant=_not_json) if strict_json else response.json()
    except ValueError:
        body = response.text
    message = None
    if isinstance(body, dict):
        message = body.get("message") or body.get("error") or body.get("detail")
        if message is not None and not isinstance(message, str):
            message = json.dumps(message, default=str)  # DRF field errors: {"field": ["..."]}
        message = _with_problems(message, body.get("problems"))
    if route and response.status_code == 404 and isinstance(body, str):
        message = (
            f"The server has no route for {route}. It may be an older release than this SDK expects, "
            "or an id in the path may be malformed."
        )
    if not isinstance(message, str):
        message = f"HTTP {response.status_code}"
    cls = _BY_STATUS.get(response.status_code) or (InternalServerError if response.status_code >= 500 else APIError)
    return cls(f"{response.status_code} {message}", response=response, body=body)
