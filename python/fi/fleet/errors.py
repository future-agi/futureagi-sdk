"""Typed error hierarchy and secret masking for the Fleet SDK (``fi.fleet``)."""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

import httpx

from fi.utils.errors import SDKException

REDACTED = "[REDACTED]"

_SENSITIVE_KEY_FRAGMENTS = (
    "secret",
    "token",
    "password",
    "passwd",
    "authorization",
    "api_key",
    "apikey",
    "x-api-key",
    "signature",
    "private_key",
    "credential",
)

_BEARER_OR_BASIC_RE = re.compile(
    r"(?i)\b(Bearer|Basic)\s+([A-Za-z0-9._~+/=-]{4,})"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(\b(?:authorization|x-api-key|x-secret-key|x-omega-trigger-signature|"
    r"api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"trigger[_-]?secret|signing[_-]?secret|password|passwd|private[_-]?key|"
    r"client[_-]?secret|runAuthorization)[\"']?\s*[:=]\s*[\"']?)([^\"'\s,;}\]]+)"
)
_VENDOR_KEY_RE = re.compile(
    r"\b(?:(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_\-]{35})(?![0-9A-Za-z_\-])"
)
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:api_key|apikey|token|secret|access_token|auth|key)=)([^&\s]+)"
)
_KNOWN_TOKEN_RE = re.compile(
    # Error codes and field names start with fi_ and omega_ as well: these are short lower case words. A key has a digit,
    # a capital letter or a long run of letters somewhere.
    r"\b(?:(?:fi|omega|om)[-_](?=[A-Za-z_.\-]*(?:[0-9A-Z]|[a-z]{20}))|(?:sk|pk|ghp|gho|ghu|ghs|ghr|xox[baprs])[-_])"
    r"[A-Za-z0-9_.\-]{8,}\b"
)
_TOKEN_COUNT_RE = re.compile(r"(?i)tokens|token[_-]?(?:count|limit|budget|usage)")
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)


def mask_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Mask known credential/token formats and explicit secret values in ``text``."""
    if not text:
        return text

    masked = text
    known = [secret for secret in extra_secrets if isinstance(secret, str) and len(secret) >= 4]
    for secret in sorted(known, key=len, reverse=True):  # one may contain another
        masked = masked.replace(secret, REDACTED)

    masked = _BEARER_OR_BASIC_RE.sub(rf"\1 {REDACTED}", masked)
    masked = _KV_SECRET_RE.sub(rf"\1{REDACTED}", masked)
    masked = _QUERY_SECRET_RE.sub(rf"\1{REDACTED}", masked)
    masked = _JWT_RE.sub(REDACTED, masked)
    masked = _KNOWN_TOKEN_RE.sub(REDACTED, masked)
    masked = _VENDOR_KEY_RE.sub(REDACTED, masked)
    return masked


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS)


def mask_value(value: Any, extra_secrets: Iterable[str] = ()) -> Any:
    """Recursively redact secrets inside structured error details."""
    if value is None:
        return None
    extra_secrets = tuple(extra_secrets)
    if isinstance(value, str):
        return mask_secrets(value, extra_secrets=extra_secrets)
    if isinstance(value, dict):
        sanitized: dict[Any, Any] = {}
        for k, v in value.items():
            is_number = isinstance(v, (int, float)) and not isinstance(v, bool)
            if is_number and isinstance(k, str) and _TOKEN_COUNT_RE.search(k):
                sanitized[k] = v
            elif isinstance(k, str) and _is_sensitive_key(k):
                sanitized[k] = REDACTED
            else:
                sanitized[k] = mask_value(v, extra_secrets=extra_secrets)
        return sanitized
    if isinstance(value, list):
        return [mask_value(item, extra_secrets=extra_secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(mask_value(item, extra_secrets=extra_secrets) for item in value)
    return value


class FleetError(SDKException):
    """Base error raised by ``FleetClient`` and ``AsyncFleetClient``."""

    status_code: Optional[int]
    code: str
    message: str
    details: Any
    request_id: Optional[str]

    def __init__(
        self,
        status_code: Optional[int] = None,
        code: str = "fleet_error",
        message: str = "Fleet API request failed",
        details: Any = None,
        *,
        secrets: Iterable[str] = (),
        request_id: Optional[str] = None,
    ) -> None:
        self.status_code = status_code
        secrets = tuple(secrets)
        self.code = mask_secrets(str(code), extra_secrets=secrets)
        self.message = mask_secrets(str(message), extra_secrets=secrets)
        self.details = mask_value(details, extra_secrets=secrets)
        self.request_id = request_id
        super().__init__(self.message)

    def __str__(self) -> str:
        if self.status_code is not None:
            return f"[{self.status_code} {self.code}] {self.message}"
        return f"[{self.code}] {self.message}"

    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}("
            f"status_code={self.status_code!r}, "
            f"code={self.code!r}, "
            f"message={self.message!r})"
        )

    def get_error_code(self) -> str:
        return self.code


class FleetAuthError(FleetError):
    """Raised on HTTP 401 or 403 authentication/authorization failures."""


class FleetNotFoundError(FleetError):
    """Raised on HTTP 404 resource-not-found responses."""


class FleetConflictError(FleetError):
    """Raised on HTTP 409 state, version, or idempotency conflicts."""


class FleetValidationError(FleetError):
    """Raised on HTTP 400 or 422 request validation errors."""


class FleetBudgetExceededError(FleetError):
    """Raised on HTTP 402 budget, cap, or quota exhaustion responses."""


class FleetRateLimitError(FleetError):
    """Raised on HTTP 429 rate-limit responses."""


class FleetServerError(FleetError):
    """Raised on HTTP 5xx server or upstream failures."""


_STATUS_CLASS_MAP: dict[int, type[FleetError]] = {
    400: FleetValidationError,
    401: FleetAuthError,
    402: FleetBudgetExceededError,
    403: FleetAuthError,
    404: FleetNotFoundError,
    409: FleetConflictError,
    422: FleetValidationError,
    429: FleetRateLimitError,
}


SET_BOTH = "Set OMEGA_CONSOLE_URL and OMEGA_API_KEY to the address and the key of an Omega console or agent server."


def is_error_answer(response: httpx.Response) -> bool:
    """Whether ``response`` is a refusal, a redirect (never followed) or a web page, not a Fleet answer."""
    return response.status_code >= 300 or response.headers.get(
        "content-type", ""
    ).lower().startswith("text/html")


def error_from_response(
    response: httpx.Response,
    *,
    extra_secrets: Iterable[str] = (),
) -> FleetError:
    """Build a typed, secret-redacted ``FleetError`` subclass from an HTTP response."""
    if response.status_code < 400:
        what = "a redirect" if response.status_code >= 300 else "an HTML page"
        return FleetError(
            status_code=response.status_code,
            code="unexpected_answer",
            message=f"The server answered with {what}. Check that the url is the address of the console or agent server.",
        )
    status_code = response.status_code
    request_id = response.headers.get("x-omega-request-id") or response.headers.get(
        "x-request-id"
    )

    body: Any = None
    try:
        body = response.json()
    except (ValueError, json.JSONDecodeError):
        try:
            body = response.text
        except Exception:
            body = None

    code = f"http_{status_code}"
    message = f"HTTP {status_code}"
    details: Any = None

    if isinstance(body, dict):
        raw_error = body.get("error")
        if isinstance(raw_error, dict):
            if isinstance(raw_error.get("code"), str) and raw_error["code"]:
                code = raw_error["code"]
            if isinstance(raw_error.get("message"), str) and raw_error["message"]:
                message = raw_error["message"]
            details = raw_error.get("detail") or raw_error.get("details") or body
        else:
            if isinstance(body.get("code"), str) and body["code"]:
                code = body["code"]
            elif isinstance(raw_error, str) and raw_error:
                code = raw_error
            if isinstance(body.get("message"), str) and body["message"]:
                message = body["message"]
            elif isinstance(raw_error, str) and raw_error:
                message = raw_error
            details = body.get("detail") or body.get("details") or body
    elif isinstance(body, str) and body.strip():
        message = body.strip()
        details = {"raw": message}
        if status_code in (404, 405) and message[:14].lower().startswith(("<!doctype html", "<html")):
            message = (
                f"This address has no Fleet routes, it answered with a web page. {SET_BOTH}"
            )

    exc_cls = _STATUS_CLASS_MAP.get(status_code)
    if exc_cls is None:
        exc_cls = FleetServerError if status_code >= 500 else FleetError

    return exc_cls(
        status_code=status_code,
        code=code,
        message=message,
        details=details,
        secrets=extra_secrets,
        request_id=request_id,
    )


__all__ = [
    "REDACTED",
    "FleetAuthError",
    "FleetBudgetExceededError",
    "FleetConflictError",
    "FleetError",
    "FleetNotFoundError",
    "FleetRateLimitError",
    "FleetServerError",
    "FleetValidationError",
    "error_from_response",
    "mask_secrets",
    "mask_value",
]
