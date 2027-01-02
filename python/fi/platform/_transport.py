"""The one HTTP layer every resource uses: auth, retries, envelope unwrap, errors."""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import random
import time
import uuid
import warnings
from dataclasses import dataclass, field, replace
from importlib.metadata import PackageNotFoundError, version
from typing import IO, Any, Dict, List, Mapping, Optional, Tuple, Union
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter, ValidationError

from fi.utils import _http_guard as _guard
from fi.utils._header_values import trimmed, unusable_header_text
from fi.utils._retry_after import retry_after_seconds
from fi.utils._timeouts import for_call
from fi.utils.errors import EmptyBaseURLError

from ._errors import (
    APIConnectionError,
    APIError,
    ResponseShapeWarning,
    ResponseValidationError,
    error_from_response,
)
from ._pagination import AsyncPager, SyncPager, _get
from ._wire import WireResponse

logger = logging.getLogger(__name__)

# A timeout, a 5xx or a dropped connection may have happened after a write was applied,
# so those are retried only for methods that are safe to repeat. A 429 is no proof that
# nothing happened either: the server may answer it after work (and billing) started, and
# most endpoints ignore Idempotency-Key. So a 429 is retried for the same methods, plus a
# POST or PATCH whose Idempotency-Key the generated code set for an operation the server
# dedupes (see _mark_replay_safe); a caller's own key does not count. READS_WITH_POST
# count as reads here.
RETRY_RATE_LIMITED = {429}
RETRY_IDEMPOTENT = {408, 500, 502, 503, 504}
IDEMPOTENT_METHODS = {"GET", "HEAD", "OPTIONS", "PUT", "DELETE"}
BODY_METHODS = frozenset({"POST", "PATCH"})
# Operations that the server answers without a write. `sql.run` starts a job that runs read-only,
# and the server gives its 429 before it creates the job.
READS_WITH_POST = frozenset({
    "dashboards.query",
    "dashboards.widgets.query",
    "evals.templates.list",
    "file_knowledge_bases.files.list",
    "simulation.environments.actors.validate",
    "simulation.environments.readiness.get_for_scenarios",
    "sql.run",
})
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 5


class NotGiven:
    """The type of `NOT_GIVEN`: an argument the caller did not pass.

    Generated methods default every optional argument to `NOT_GIVEN`, so that an explicit
    `None` can be told apart from an omitted one: `None` is sent as JSON `null` (which is how
    a nullable field is cleared), `NOT_GIVEN` is left out of the request.
    """

    _instance: "NotGiven | None" = None

    def __new__(cls) -> "NotGiven":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "NOT_GIVEN"


NOT_GIVEN = NotGiven()


def _can_retry(op: "Operation", status: int | None, attempt: int, max_retries: int, replay_safe: bool = False) -> bool:
    """`replay_safe` (a generated, server-deduped Idempotency-Key is on the request, the POST only reads, or the
    request is now a GET after a redirect) widens the 429 case only."""
    if attempt >= max_retries:
        return False
    if status is None:  # transport error: the request may have reached the server
        return op.method in IDEMPOTENT_METHODS
    if status in RETRY_RATE_LIMITED:
        return op.method in IDEMPOTENT_METHODS or replay_safe
    return status in RETRY_IDEMPOTENT and op.method in IDEMPOTENT_METHODS


def _reports_completed_batch(response: httpx.Response) -> bool:
    """Whether a 429 says part of a batch already ran: `completed_results` is a non-empty list.

    Resending the same request would run those items again, so the caller gets the 429 with its body.
    `failed_index` is optional; when it is an integer the caller resumes from it, and it is in the body.
    """
    if response.status_code != 429:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    completed = body.get("completed_results")
    return isinstance(completed, list) and len(completed) > 0


@dataclass(frozen=True)
class Operation:
    """What generated code passes in for each call (emitted from the catalog)."""

    id: str
    method: str
    path: str
    unwrap: str | None
    pagination: dict | None
    multipart: bool = False  # body fields go as form data, file params as uploads
    decode: str = "json"  # json | text | auto (JSON when indicated) | bytes (lossless downloads)
    # The contract leaves the {status, result} envelope out of many responses, so by default one
    # is removed whenever present even when `unwrap` names no key. `client.request(unwrap=None)`
    # turns that off: the caller gets the body exactly as sent.
    auto_unwrap: bool = True
    # True: NaN, Infinity and -Infinity (which Python's json reads but JSON does not allow)
    # make the body a non-JSON response, as JavaScript's JSON.parse does.
    strict_json: bool = False


def _header_token(value: str, name: str) -> str:
    """Validate without putting credential/lease values in errors."""
    if not isinstance(value, str) or not value or any(ord(c) <= 32 or ord(c) >= 127 for c in value):
        raise ValueError(f"{name} must be a nonempty ASCII token without whitespace")
    return value


@dataclass(frozen=True)
class ApiKeyAuth:
    """Explicit API/secret pair. Does not read environment credentials."""

    api_key: str = field(repr=False)
    secret_key: str = field(repr=False)

    def __post_init__(self) -> None:
        _header_token(self.api_key, "api_key")
        _header_token(self.secret_key, "secret_key")


@dataclass(frozen=True)
class ContextAuth:
    """An isolated consume/report credential, supplied as `credential-id.secret`.

    Purpose and grants are enforced by the server, never inferred by this client.
    No API/secret pair or ambient workspace is used in this mode.
    """

    credential: str = field(repr=False)

    def __post_init__(self) -> None:
        _header_token(self.credential, "credential")


Auth = Union[ApiKeyAuth, ContextAuth]
_AUTH_HEADERS = {"authorization", "x-api-key", "x-secret-key", "proxy-authorization", "cookie"}
_OPERATION_HEADERS = {"idempotency-key", "x-context-resolution"}


@dataclass(frozen=True)
class RequestOptions:
    """Per-call settings. Context auth/scope cannot be overridden by headers.

    A resolution ID is a credential-bound lease, not bearer authority. Keep it
    on every immutable page/chunk/download/access check for the same snapshot.
    Never renew a lease by silently re-resolving a moving label.

    `follow_redirects=False` makes a redirect answer (even one to the client's own
    origin) an `APIError` with its 3xx status instead of a second request.
    """

    headers: Optional[Mapping[str, str]] = field(default=None, repr=False)
    timeout: Optional[float] = None
    max_retries: Optional[int] = None
    resolution_id: Optional[str] = field(default=None, repr=False)
    idempotency_key: Optional[str] = None
    follow_redirects: bool = True
    # The Idempotency-Key that generated code put on these options for an operation the server
    # dedupes; only then may a POST/PATCH answered 429 be sent again. Set by _mark_replay_safe alone:
    # not a constructor argument (init=False), and dataclasses.replace() leaves it unset on the copy,
    # so options rebuilt by anyone else lose it (and with it the 429 retry), never the other way round.
    _replay_key: Optional[str] = field(default=None, init=False, repr=False, compare=False)


def _mark_replay_safe(options: RequestOptions, key: str) -> RequestOptions:
    """Mark generated options as safe to send again after a 429, for exactly `key`: the transport
    retries only while the Idempotency-Key it sends is this one."""
    object.__setattr__(options, "_replay_key", key)
    return options


def _replay_safe(options: RequestOptions | None, headers: Mapping[str, str]) -> bool:
    """Whether the request about to be sent carries the Idempotency-Key generated code marked."""
    key = options._replay_key if options is not None else None
    return key is not None and any(name.lower() == "idempotency-key" and value == key for name, value in headers.items())


def operation_options(options: RequestOptions | None, headers: Mapping[str, Any], *, required: tuple[str, ...] = ()) -> RequestOptions:
    """Merge generated, allowlisted operation headers without overwriting a caller's key.

    Generated code passes `headers` only for catalog operations that declare them; an Idempotency-Key
    given here (not one already in `options`) makes a 429 on the call safe to retry with that key."""
    merged = dict(options.headers or {}) if options else {}
    generated_key: str | None = None
    for name, value in headers.items():
        if name.lower() not in _OPERATION_HEADERS:
            raise ValueError("operation headers may only carry idempotency or resolution IDs")
        if value is None or value is NOT_GIVEN:
            if name in required:
                raise ValueError(f"{name} is required")
            continue
        _header_token(value, name)
        existing = [v for k, v in merged.items() if k.lower() == name.lower()]
        typed = (options.resolution_id if name.lower() == "x-context-resolution" else options.idempotency_key) if options else None
        if any(v != value for v in existing) or (typed is not None and typed != value):
            raise ValueError(f"conflicting {name} values")
        merged = _merge_headers(merged, {name: value})
        if name.lower() == "idempotency-key":
            generated_key = value
    result = replace(options or RequestOptions(), headers=merged)
    return _mark_replay_safe(result, generated_key) if generated_key is not None else result


def with_idempotency_key(options: RequestOptions | None, key: str | None) -> RequestOptions:
    """The call's options with an `Idempotency-Key` header: the key given, else one already in the
    headers, else the options' own idempotency_key, else a new one. Set once per call, so every retry
    of it sends the same key (and never a second key beside the options' own)."""
    headers = dict((options.headers if options else None) or {})
    given = next((value for name, value in headers.items() if name.lower() == "idempotency-key"), None)
    headers = {name: value for name, value in headers.items() if name.lower() != "idempotency-key"}
    headers["Idempotency-Key"] = key or given or (options.idempotency_key if options else None) or str(uuid.uuid4())
    return _mark_replay_safe(replace(options or RequestOptions(), headers=headers), headers["Idempotency-Key"])


# What a caller may pass for a file parameter: a path, raw bytes, an open binary
# file, or an explicit (filename, bytes-or-file) pair.
FileInput = Union[str, "os.PathLike[str]", bytes, IO[bytes], Tuple[str, Union[bytes, IO[bytes]]]]


def _file_tuple(value: FileInput) -> Tuple[str, bytes]:
    """Read a file input into (filename, bytes) so a retried request can resend it."""
    if isinstance(value, tuple):
        name, data = value
        return name, data if isinstance(data, bytes) else data.read()
    if isinstance(value, bytes):
        return "upload", value
    if isinstance(value, (str, os.PathLike)):
        with open(value, "rb") as fh:
            return os.path.basename(os.fspath(value)), fh.read()
    name = getattr(value, "name", None)
    return (os.path.basename(str(name)) if name else "upload"), value.read()


def _files(files: Dict[str, Any] | None) -> List[Tuple[str, Tuple[str, bytes]]] | None:
    """{field: FileInput | [FileInput]} -> httpx `files` list; unset (None) fields are dropped."""
    if not files:
        return None
    out: List[Tuple[str, Tuple[str, bytes]]] = []
    for file_field, value in files.items():
        if value is None or value is NOT_GIVEN:
            continue
        for item in value if isinstance(value, list) else [value]:
            out.append((file_field, _file_tuple(item)))
    return out or None


def _form(body: Any) -> Any:
    """Form fields are strings; booleans and numbers are rendered the way DRF parses them."""
    if not isinstance(body, dict):
        return body
    return {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in body.items() if v is not None and v is not NOT_GIVEN}


def _merge_headers(*layers: Mapping[str, str] | None) -> dict[str, str]:
    """Later layers replace earlier ones whatever the letter case: `x-workspace-id` set per call
    replaces the client's `X-Workspace-Id` instead of being sent next to it (header names are
    case-insensitive, and a server given both may combine or reject them)."""
    by_name: dict[str, tuple[str, str]] = {}
    for layer in layers:
        for key, value in (layer or {}).items():
            by_name[key.lower()] = (key, value)
    return {key: value for key, value in by_name.values()}


def _origin(url: str) -> str:
    u = httpx.URL(url)
    if not u.scheme or not u.host:
        raise ValueError("URL has no scheme or host")
    return f"{u.scheme}://{u.host}:{u.port or (443 if u.scheme == 'https' else 80)}".lower()


def _is_context_or_lease(config: Config, headers: Mapping[str, str]) -> bool:
    return isinstance(config.auth, ContextAuth) or any(k.lower() == "x-context-resolution" for k in headers)


def _follow_redirect(base_url: str, response: httpx.Response, method: str) -> tuple[str, str]:
    """(url, method) to follow a redirect with. Only a target on the client's own origin is
    followed: the credentials travel in custom headers (`X-Api-Key`, `X-Secret-Key`) that
    neither httpx nor browsers strip on a cross-origin redirect, so one is refused instead."""
    raw_location = response.headers.get("location") or ""
    try:
        target = str(response.request.url.join(raw_location))
        target_origin = _origin(target)
    except (httpx.InvalidURL, ValueError) as exc:
        raise APIConnectionError(
            f"{response.status_code} redirect to (unreadable) was not followed: it leaves {base_url} and the API keys would go with it"
        ) from exc
    if target_origin != _origin(base_url):
        raise APIConnectionError(
            f"{response.status_code} redirect to {target_origin} was not followed: it leaves {base_url} and the API keys would go with it"
        )
    if response.status_code == 303 or (response.status_code in (301, 302) and method == "POST"):
        method = "GET"  # the way browsers and httpx re-issue these
    return target, method


def _log_redirected_write(transport: SyncTransport | AsyncTransport, status: int, method: str, target: str) -> None:
    """One line for each client: its writes work, but each of them takes a second request."""
    if method not in BODY_METHODS or transport._logged_redirected_write:
        return
    transport._logged_redirected_write = True
    address = httpx.URL(target).copy_with(username="", password="", query=None, fragment=None)
    logger.warning("%s redirect: %s was sent again to %s. Check that FI_BASE_URL is the final address of your server.", status, method, address)


def _follows(options: RequestOptions | None) -> bool:
    """Whether a redirect is followed for this call; `follow_redirects=False` turns the 3xx
    into an `APIError` instead."""
    return options is None or options.follow_redirects


@dataclass
class Config:
    api_key: str | None = field(repr=False)
    secret_key: str | None = field(repr=False)
    base_url: str
    timeout: float
    max_retries: int
    workspace_id: str | None = None
    strict_responses: bool = False
    default_headers: Optional[Mapping[str, str]] = field(default=None, repr=False)
    auth: Optional[Auth] = None
    allow_insecure_http: Optional[bool] = None

    def __post_init__(self) -> None:
        self.api_key, self.secret_key = trimmed(self.api_key), trimmed(self.secret_key)
        if self.auth is not None:
            if not isinstance(self.auth, (ApiKeyAuth, ContextAuth)):
                raise TypeError("auth must be ApiKeyAuth or ContextAuth")
            if self.api_key is not None or self.secret_key is not None:
                raise ValueError("auth cannot be combined with api_key or secret_key")
            url = httpx.URL(self.base_url)
            if url.username or url.password:
                raise ValueError("explicit auth does not allow URL credentials")
        elif not self.api_key or not self.secret_key:
            raise ValueError("api_key and secret_key are required without auth")
        self.headers()  # Fail at construction, not after a caller starts staging files.

    def validate_headers(self, headers: Mapping[str, str] | None) -> None:
        if self.auth is None:
            return  # Retain legacy header-override behavior for existing clients.
        for name, value in (headers or {}).items():
            if name.lower() in _AUTH_HEADERS:
                raise ValueError("explicit auth does not allow authentication header overrides")
            if isinstance(self.auth, ContextAuth) and name.lower() == "x-workspace-id":
                if self.workspace_id is None or value != self.workspace_id:
                    raise ValueError("Context auth does not allow workspace header overrides")

    def validate_http_client(self, client: httpx.Client | httpx.AsyncClient) -> None:
        if self.auth is not None:
            self.validate_headers(client.headers)
            if client.auth is not None or client.cookies:
                raise ValueError("explicit auth requires an HTTP client without auth or cookies")

    def headers(self, options: RequestOptions | None = None) -> dict[str, str]:
        self.validate_headers(self.default_headers)
        self.validate_headers(options.headers if options else None)
        try:
            sdk_version = version("futureagi")
        except PackageNotFoundError:
            sdk_version = "0.0.0"
        headers = {"User-Agent": f"futureagi-python/{sdk_version}"}
        if isinstance(self.auth, ContextAuth):
            headers["Authorization"] = f"Context {self.auth.credential}"
        else:
            pair = self.auth if isinstance(self.auth, ApiKeyAuth) else self
            headers.update({"X-Api-Key": pair.api_key, "X-Secret-Key": pair.secret_key})
        if self.workspace_id:
            headers["X-Workspace-Id"] = self.workspace_id
        headers = _merge_headers(headers, self.default_headers, options.headers if options else None)
        typed = {
            "X-Context-Resolution": options.resolution_id if options else None,
            "Idempotency-Key": options.idempotency_key if options else None,
        }
        for name, value in typed.items():
            if value is None:
                continue
            _header_token(value, name)
            # Defaults are not allowed to hide a different operation/snapshot identity.
            for layer in (self.default_headers, options.headers if options else None):
                if any(k.lower() == name.lower() and v != value for k, v in (layer or {}).items()):
                    raise ValueError(f"conflicting {name} values")
            headers = _merge_headers(headers, {name: value})
        return headers

    def timeout_for(self, options: RequestOptions | None) -> float:
        return options.timeout if options and options.timeout is not None else self.timeout

    def retries_for(self, options: RequestOptions | None) -> int:
        return options.max_retries if options and options.max_retries is not None else self.max_retries


def raw_operation(method: str, path: str, *, unwrap: str | None = "result", multipart: bool = False, decode: str = "json") -> Operation:
    """An ad-hoc operation for an endpoint the catalog does not describe (`client.request`)."""
    if not path.startswith("/"):
        raise ValueError(f"path must start with '/', got {path!r}")
    if decode not in ("json", "text", "auto", "bytes"):
        raise ValueError(f"decode must be 'json', 'text', 'auto' or 'bytes', got {decode!r}")
    return Operation(
        id=f"raw:{method.upper()} {path}", method=method.upper(), path=path, unwrap=unwrap, pagination=None, multipart=multipart, decode=decode,
        auto_unwrap=unwrap is not None,  # unwrap=None is an explicit "give me the whole body"
    )


_DOT_SEGMENTS = frozenset({".", "..", "%2e", "%2e%2e", ".%2e", "%2e."})


def _path_segment(where: str, name: str, value: Any) -> str:
    """One path parameter as it goes into the URL: quoted, and refused when it would not stay a segment of its own.
    `where` names the call in the error (an operation id)."""
    # An empty value drops a path segment, which reaches another route (often a list) instead of failing.
    if not str(value if value is not None else "").strip():
        raise ValueError(f"{where}: {name} is empty")
    segment = quote(str(value), safe="")
    # quote() leaves "." as it is, and URL normalisation removes a "." segment and resolves a ".." segment
    # (also when written %2E) against the one before it, so the request could reach the parent route instead
    # (a child's DELETE would go to its parent's DELETE).
    if segment.lower() in _DOT_SEGMENTS:
        raise ValueError(f'{where}: {name} cannot be "." or ".."')
    return segment


def _url(op: Operation, path: dict | None) -> str:
    url = op.path
    for name, value in (path or {}).items():
        url = url.replace("{" + name + "}", _path_segment(op.id, name, value))
    return url


def _clean(params: Any, *, keep_none: bool = False) -> Any:
    """Drop the fields the caller did not pass (`NOT_GIVEN`). A JSON body keeps an explicit
    `None` as `null` (that is how a nullable field is cleared); a query string has no null, so
    there `None` is dropped too. A non-dict body (e.g. a list) is sent as is."""
    if not isinstance(params, dict):
        return params
    return {k: v for k, v in params.items() if v is not NOT_GIVEN and (keep_none or v is not None)}


def _payload(op: Operation, body: Any, files: Dict[str, Any] | None) -> Dict[str, Any]:
    """httpx keyword arguments for the request body: JSON, or form fields plus uploads."""
    if op.multipart:
        return {"data": _form(body), "files": _files(files)}
    if files:
        raise TypeError(f"{op.id}: files are only accepted by multipart operations")
    return {"json": _clean(body, keep_none=True)}


def _not_json(token: str) -> Any:
    """`parse_constant` for `Operation.strict_json`: NaN and the infinities are not JSON."""
    raise ValueError(f"{token} is not a JSON value")


def _decode(op: Operation, response: httpx.Response) -> Any:
    if op.decode == "bytes" and response.status_code != 204:
        return response.content
    if response.status_code == 204 or not response.content:
        return None
    content_type = response.headers.get("content-type", "")
    if op.decode == "text" or (op.decode == "auto" and "json" not in content_type):
        return response.text  # e.g. a CSV export: the body is the result
    try:
        data = response.json(parse_constant=_not_json) if op.strict_json else response.json()
    except ValueError:
        content_type = response.headers.get("content-type", "unknown")
        raise APIError(
            f"{response.status_code} non-JSON response ({content_type})", response=response, body=response.text
        ) from None
    if op.unwrap and isinstance(data, dict) and op.unwrap in data:
        return data[op.unwrap]
    # The backend wraps most successes in {status, result}, but the contract often leaves
    # the envelope out, so unwrap it whenever it is exactly that shape.
    if op.auto_unwrap and isinstance(data, dict) and data.keys() == {"status", "result"} and data["status"] is True:
        return data["result"]
    return data


@functools.lru_cache(maxsize=None)
def _adapter(model: Any) -> TypeAdapter:
    return TypeAdapter(model)


def _parse_older_text(op: Operation, model: Any, data: Any, strict: bool) -> Any:
    """The answer to a write of a server that sends a text where the contract has an object since 0.9.0, read as
    0.9.0 read it; `None` for every other answer. The write is done, so it must not end in an error."""
    if op.id == "experiments.create" and isinstance(data, str):
        return data
    if op.id == "annotation_queues.items.add" and isinstance(data, dict):
        refused = data.get("errors")
        if refused and isinstance(refused, list) and all(isinstance(text, str) for text in refused):
            result = _adapter(model).validate_python({**data, "errors": []}, context={"strict": strict})
            result.errors = refused
            return result
    return None


def _parse(op: Operation, model: Any, data: Any, strict: bool) -> Any:
    """Validate into the generated model (or `List[model]`); untyped responses pass through.

    A response that does not match the contract never breaks a call by default: the
    caller gets the raw JSON and a ResponseShapeWarning. Tests run strict to catch drift,
    which then also holds the response to the contract's required fields.
    """
    if model is None:
        return data
    if data is None and not (strict and isinstance(model, type) and issubclass(model, WireResponse)):
        return data
    try:
        older = _parse_older_text(op, model, data, strict)
        if older is not None:
            warnings.warn(f"{op.id}: the server did not send an object, but the text of an older release", ResponseShapeWarning, stacklevel=4)
            return older
        # strict: the generated models also check the contract's required fields (see models._Model)
        return _adapter(model).validate_python(data, context={"strict": strict})
    except ValidationError as exc:
        if strict:
            raise ResponseValidationError(op.id, exc, data) from exc
        warnings.warn(f"{op.id}: response does not match the contract; returning raw JSON", ResponseShapeWarning, stacklevel=4)
        return data


def _check_page(op: Operation, data: Any, strict: bool) -> Any:
    """A page without its items list means the contract's page shape is wrong; never
    let that look like an empty result."""
    if isinstance(_get(data, op.pagination["items"]), list):
        return data
    message = f"{op.id}: page has no {op.pagination['items']!r} list"
    if strict:
        raise ResponseValidationError(op.id, ValueError(message), data)
    warnings.warn(message, ResponseShapeWarning, stacklevel=4)
    return data


def _check_send(config: Config, url: str, headers: Mapping[str, str], client: Any, owned: bool) -> None:
    """Refuse a request that carries a key over plain http unless it is to loopback or opted in; a client the caller
    supplied must not be able to route it through a proxy. A caller's client that answers in the process (such as
    ``httpx.MockTransport``) makes no connection and is not judged.

    Each request is judged twice: as written, before httpx rewrites the host (IDNA, IPv4 forms), and as the client
    built it, with its URL merged onto the client's ``base_url`` and its headers holding the client's defaults. The
    proxy is the one the client picks for that URL (its environment proxies, ``NO_PROXY`` and ``trust_env``)."""
    if not owned and _guard.in_process_transport(client, url):
        return
    if _guard.requires_direct(url, _guard.carries_key(headers), config.allow_insecure_http, ValueError) and not owned:
        _guard.refuse_proxied_client(client, url, ValueError)


def _never_sendable(config: Config, exc: httpx.TransportError, request: httpx.Request) -> str | None:
    """What the caller has to correct when httpx refused to send `request`; another attempt cannot help."""
    if isinstance(exc, httpx.UnsupportedProtocol) and not config.base_url:
        return str(EmptyBaseURLError())
    return unusable_header_text(exc, request.headers)


# A wait of up to a minute is kept as the server asks for it. For a longer one the call is tried again after 30 seconds:
# a job that went through a short maintenance with futureagi 0.9.0 must not end at the first answer.
_LONGEST_WAIT_SECONDS = 60.0
_MAX_RETRY_AFTER_SECONDS = 30.0


def _parse_retry_after(response: httpx.Response | None) -> float | None:
    """The wait the server asks for. A date more than 30 seconds ahead is left out: the normal backoff applies."""
    if response is None:
        return None
    return retry_after_seconds(response.headers.get("retry-after"), latest=_MAX_RETRY_AFTER_SECONDS)


def _retry_after_exceeds_budget(response: httpx.Response | None) -> bool:
    """Whether the server asks for more than 30 seconds. The sandbox client for platform tokens stops then."""
    parsed = _parse_retry_after(response)
    return parsed is not None and parsed > _MAX_RETRY_AFTER_SECONDS


def _backoff(attempt: int, response: httpx.Response | None) -> float:
    parsed = _parse_retry_after(response)
    if parsed is not None:
        return parsed if parsed <= _LONGEST_WAIT_SECONDS else _MAX_RETRY_AFTER_SECONDS
    return min(0.5 * 2**attempt, 8.0) * (0.75 + random.random() / 2)


class SyncTransport:
    _logged_redirected_write = False

    def __init__(self, config: Config, http_client: httpx.Client | None = None) -> None:
        self.config = config
        # A caller's client is used as given (absolute URLs, per-request timeout) and never
        # closed here; only a client we created is ours to configure and close.
        self._owns_http = http_client is None
        # Redirects are followed here, not by httpx: only to the client's own origin (see _follow_redirect).
        # Every request also says so itself, because a caller's client may have follow_redirects=True.
        self._http = http_client or self._new_http()
        self._pid = os.getpid()
        config.validate_http_client(self._http)

    @staticmethod
    def _new_http() -> httpx.Client:
        return httpx.Client(follow_redirects=False, mounts=_guard.direct_mounts())

    def request(self, op: Operation, *, path=None, query=None, body=None, files=None, options: RequestOptions | None = None, before_send=None) -> Any:
        """One HTTP call for `op`: auth, retries, envelope unwrap, typed errors. Returns decoded JSON.

        `before_send`, when given, is called with every built request (each attempt and
        redirect) immediately before it is sent; an exception it raises stops the call.
        """
        if self._owns_http and self._pid != os.getpid() and not self._http.is_closed:
            # In a forked child: the open connections are the parent's, and both would read from them.
            self._http, self._pid = self._new_http(), os.getpid()
        url, method = self.config.base_url + _url(op, path), op.method
        payload = _payload(op, body, files)
        headers, timeout, retries = self.config.headers(options), self.config.timeout_for(options), self.config.retries_for(options)
        replay_safe = op.id in READS_WITH_POST or _replay_safe(options, headers)  # judged on the headers every attempt sends
        attempt = redirects = 0
        while True:
            self.config.validate_http_client(self._http)
            _check_send(self.config, url, headers, self._http, self._owns_http)
            request = self._http.build_request(method, url, params=_clean(query), headers=headers, timeout=for_call(timeout, self.config.timeout), **payload)
            _check_send(self.config, str(request.url), request.headers, self._http, self._owns_http)
            if before_send is not None:
                before_send(request)
            try:
                response = self._http.send(request, follow_redirects=False, **({"auth": None} if self.config.auth is not None else {}))
            except httpx.TransportError as exc:
                if refused := _never_sendable(self.config, exc, request):
                    raise APIConnectionError(refused) from None
                if isinstance(exc, httpx.RemoteProtocolError) and "location header" in str(exc).lower():
                    if _is_context_or_lease(self.config, headers):
                        raise APIConnectionError("Context credentials and resolution leases cannot follow redirects") from exc
                    raise APIConnectionError(
                        f"redirect to (unreadable) was not followed: it leaves {self.config.base_url} and the API keys would go with it"
                    ) from exc
                if _can_retry(op, None, attempt, retries):
                    time.sleep(_backoff(attempt, None))
                    attempt += 1
                    continue
                raise APIConnectionError(str(exc)) from exc
            if 300 <= response.status_code < 400 and response.status_code != 304 and _is_context_or_lease(self.config, headers):
                raise APIConnectionError("Context credentials and resolution leases cannot follow redirects")
            if response.status_code in REDIRECT_STATUSES and response.headers.get("location") and _follows(options):
                redirects += 1
                if redirects > MAX_REDIRECTS:
                    raise APIConnectionError(f"{op.id}: more than {MAX_REDIRECTS} redirects")
                url, method = _follow_redirect(self.config.base_url, response, method)
                _log_redirected_write(self, response.status_code, method, url)
                query = None  # the target URL carries whatever query it needs
                if method != op.method:
                    payload = {}  # re-issued as a GET: no body
                continue
            # A write re-issued as a GET after a redirect (the only method change _follow_redirect makes) repeats only that GET.
            if (
                _can_retry(op, response.status_code, attempt, retries, replay_safe or method in IDEMPOTENT_METHODS)
                and not _reports_completed_batch(response)
            ):
                time.sleep(_backoff(attempt, response))
                attempt += 1
                continue
            if response.status_code >= 300:  # a redirect without a target is not a result
                raise error_from_response(response, strict_json=op.strict_json, route=f"{op.method} {op.path}")
            return _decode(op, response)

    def raw(self, method: str, path: str, *, query=None, body=None, files=None, unwrap: str | None = "result", multipart: bool = False, decode: str = "json", options: RequestOptions | None = None) -> Any:
        """Call an endpoint the catalog does not describe; the usual auth, retries and errors apply."""
        return self.request(raw_operation(method, path, unwrap=unwrap, multipart=multipart, decode=decode), query=query, body=body, files=files, options=options)

    def call(self, op: Operation, *, path=None, query=None, body=None, files=None, model=None, options: RequestOptions | None = None, before_send=None) -> Any:
        data = self.request(op, path=path, query=query, body=body, files=files, options=options, before_send=before_send)
        return _parse(op, model, data, self.config.strict_responses)

    def paginate(self, op: Operation, *, path=None, query=None, model=None, options: RequestOptions | None = None) -> SyncPager:
        spec = op.pagination

        def fetch(page: int) -> Any:
            data = self.request(op, path=path, query={**(query or {}), spec["page_param"]: page}, options=options)
            return _check_page(op, data, self.config.strict_responses)

        return SyncPager(fetch, spec, lambda item: _parse(op, model, item, self.config.strict_responses))

    def close(self) -> None:
        if self._owns_http:
            self._http.close()


class AsyncTransport:
    _logged_redirected_write = False

    def __init__(self, config: Config, http_client: httpx.AsyncClient | None = None) -> None:
        self.config = config
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(follow_redirects=False, mounts=_guard.direct_async_mounts())
        config.validate_http_client(self._http)

    async def request(self, op: Operation, *, path=None, query=None, body=None, files=None, options: RequestOptions | None = None, before_send=None) -> Any:
        url, method = self.config.base_url + _url(op, path), op.method
        payload = _payload(op, body, files)
        headers, timeout, retries = self.config.headers(options), self.config.timeout_for(options), self.config.retries_for(options)
        replay_safe = op.id in READS_WITH_POST or _replay_safe(options, headers)  # judged on the headers every attempt sends
        attempt = redirects = 0
        while True:
            self.config.validate_http_client(self._http)
            _check_send(self.config, url, headers, self._http, self._owns_http)
            request = self._http.build_request(method, url, params=_clean(query), headers=headers, timeout=for_call(timeout, self.config.timeout), **payload)
            _check_send(self.config, str(request.url), request.headers, self._http, self._owns_http)
            if before_send is not None:
                before_send(request)
            try:
                response = await self._http.send(request, follow_redirects=False, **({"auth": None} if self.config.auth is not None else {}))
            except httpx.TransportError as exc:
                if refused := _never_sendable(self.config, exc, request):
                    raise APIConnectionError(refused) from None
                if isinstance(exc, httpx.RemoteProtocolError) and "location header" in str(exc).lower():
                    if _is_context_or_lease(self.config, headers):
                        raise APIConnectionError("Context credentials and resolution leases cannot follow redirects") from exc
                    raise APIConnectionError(
                        f"redirect to (unreadable) was not followed: it leaves {self.config.base_url} and the API keys would go with it"
                    ) from exc
                if _can_retry(op, None, attempt, retries):
                    await asyncio.sleep(_backoff(attempt, None))
                    attempt += 1
                    continue
                raise APIConnectionError(str(exc)) from exc
            if 300 <= response.status_code < 400 and response.status_code != 304 and _is_context_or_lease(self.config, headers):
                raise APIConnectionError("Context credentials and resolution leases cannot follow redirects")
            if response.status_code in REDIRECT_STATUSES and response.headers.get("location") and _follows(options):
                redirects += 1
                if redirects > MAX_REDIRECTS:
                    raise APIConnectionError(f"{op.id}: more than {MAX_REDIRECTS} redirects")
                url, method = _follow_redirect(self.config.base_url, response, method)
                _log_redirected_write(self, response.status_code, method, url)
                query = None  # the target URL carries whatever query it needs
                if method != op.method:
                    payload = {}
                continue
            # A write re-issued as a GET after a redirect (the only method change _follow_redirect makes) repeats only that GET.
            if (
                _can_retry(op, response.status_code, attempt, retries, replay_safe or method in IDEMPOTENT_METHODS)
                and not _reports_completed_batch(response)
            ):
                await asyncio.sleep(_backoff(attempt, response))
                attempt += 1
                continue
            if response.status_code >= 300:
                raise error_from_response(response, strict_json=op.strict_json, route=f"{op.method} {op.path}")
            return _decode(op, response)

    async def raw(self, method: str, path: str, *, query=None, body=None, files=None, unwrap: str | None = "result", multipart: bool = False, decode: str = "json", options: RequestOptions | None = None) -> Any:
        return await self.request(raw_operation(method, path, unwrap=unwrap, multipart=multipart, decode=decode), query=query, body=body, files=files, options=options)

    async def acall(self, op: Operation, *, path=None, query=None, body=None, files=None, model=None, options: RequestOptions | None = None, before_send=None) -> Any:
        data = await self.request(op, path=path, query=query, body=body, files=files, options=options, before_send=before_send)
        return _parse(op, model, data, self.config.strict_responses)

    def apaginate(self, op: Operation, *, path=None, query=None, model=None, options: RequestOptions | None = None) -> AsyncPager:
        spec = op.pagination

        async def fetch(page: int) -> Any:
            data = await self.request(op, path=path, query={**(query or {}), spec["page_param"]: page}, options=options)
            return _check_page(op, data, self.config.strict_responses)

        return AsyncPager(fetch, spec, lambda item: _parse(op, model, item, self.config.strict_responses))

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()
