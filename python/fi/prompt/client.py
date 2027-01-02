import copy
import hashlib as _hashlib
import json as _json
import re
import time
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from collections.abc import Mapping, Sequence
from typing import Union, Tuple, Any, Callable, Dict, List, Optional

import requests as _requests

from fi.api._server_errors import InvalidAuthHTTPError, RequestRefused, http_auth_error, request_refused, server_reason
from fi.api.auth import APIKeyAuth, ResponseHandler
from fi.utils._lists import as_list
from fi.utils._user_agent import handwritten_user_agent
from fi.api.types import HttpMethod, RequestConfig, Timeout
from fi.prompt.types import ModelConfig, PromptTemplate
from fi.utils.constants import DEFAULT_TIMEOUT
from fi.utils.errors import InvalidAuthError, SDKException, TemplateAlreadyExists
from fi.utils.errors import PromptLabelAssignmentFailed, TemplateNotFound
from fi.utils.logging import logger
from fi.utils.routes import Routes
from fi.api.auth import _ANSWERED_ATTR
from fi.prompt.cache import MAX_TTL_SEC, PromptCache, prompt_cache
from fi.prompt.label_management import LabelManagementMixin
from fi.utils import _http_guard as _guard
from fi.utils._default_property import default_property as _default_property


def _model_config_to_wire(config: ModelConfig) -> Dict:
    """Send every model setting that has a value, using the backend's model key.

    Settings left as None are omitted rather than sent as null, so a saved
    prompt never stores null where the backend later expects a value such as
    a list of tools. Values nested inside a setting are sent unchanged.
    """
    if config is None:
        raise ValueError("Set the model_configuration of the template before you save it.")
    raw = config.model_dump() if hasattr(config, "model_dump") else vars(config)
    payload = {key: value for key, value in raw.items() if value is not None}
    payload["model"] = payload.pop("model_name")
    return payload


class SimpleJsonResponseHandler(ResponseHandler[Dict, Dict]):
    """Simply parses JSON and handles common errors."""

    @classmethod
    def _parse_success(cls, response) -> Dict:
        return response.json()

    @classmethod
    def _handle_error(cls, response) -> None:
        # 401 (no valid keys) and 403 (keys without access) are both an authentication failure, as elsewhere in the SDK.
        if response.status_code in (401, 403):
            raise http_auth_error(response)
        if response.status_code == 404:
            reason = server_reason(response) or "The server has no such prompt template, version or label."
            raise TemplateNotFound(_template_name_param(response), message=reason)
        raise request_refused(response)


class VersionListRefused(RequestRefused, ValueError):
    """The server refused to list the versions of a template."""


class VersionListAuthError(InvalidAuthHTTPError, ValueError):
    """The keys may not list the versions of a template."""


class VersionListNotFound(TemplateNotFound, ValueError):
    """The server has no such template to list the versions of."""


class VersionListResponseHandler(SimpleJsonResponseHandler):
    """For the version list of a template: each error is also a ``ValueError``, which released callers catch."""

    @classmethod
    def _handle_error(cls, response) -> None:
        try:
            super()._handle_error(response)
        except InvalidAuthError as exc:
            raise VersionListAuthError(str(exc), response) from None
        except TemplateNotFound as exc:
            raise VersionListNotFound(exc.template_name, message=str(exc)) from None
        except RequestRefused as exc:
            raise VersionListRefused(str(exc), response) from None


class PromptResponseHandler(ResponseHandler[Dict, PromptTemplate]):
    """Handles responses for prompt requests"""

    @classmethod
    def _parse_success(cls, response) -> Dict:
        """Handles responses for prompt requests"""
        data = response.json()

        if isinstance(data, dict) and data.get("status") is False:

            cls._handle_error(response)

        # Handle search endpoint
        if "search=" in response.url:
            results = data.get("results", [])
            name = response.url.split("search=")[1]
            for item in results:
                if item["name"] == name:
                    return item["id"]
            raise ValueError(f"No template found with the given name: {name}")

        # Handle GET template by ID endpoint
        if response.request.method == HttpMethod.GET.value:
            # Unwrap common {"result": {...}} envelope if present
            if isinstance(data, dict) and "result" in data and isinstance(data["result"], dict):
                data = data["result"]
            pc = data.get("prompt_config") or [{}]
            if isinstance(pc, list):
                prompt_config_raw = pc[0] if pc else {}
            else:
                prompt_config_raw = pc
            cfg_src = (prompt_config_raw or {}).get("configuration", {})
            cfg = {
                "model_name": cfg_src.get("model_name") or cfg_src.get("model"),
                "temperature": cfg_src.get("temperature"),
                "frequency_penalty": cfg_src.get("frequency_penalty"),
                "presence_penalty": cfg_src.get("presence_penalty"),
                "max_tokens": cfg_src.get("max_tokens"),
                "top_p": cfg_src.get("top_p"),
                "response_format": cfg_src.get("response_format"),
                "tool_choice": cfg_src.get("tool_choice"),
                "tools": cfg_src.get("tools"),
            }
            model_config = ModelConfig(
                model_name=cfg["model_name"] or "unavailable",
                temperature=cfg["temperature"] if cfg["temperature"] is not None else 0,
                frequency_penalty=cfg["frequency_penalty"] if cfg["frequency_penalty"] is not None else 0,
                presence_penalty=cfg["presence_penalty"] if cfg["presence_penalty"] is not None else 0,
                max_tokens=cfg["max_tokens"],
                top_p=cfg["top_p"] if cfg["top_p"] is not None else 0,
                response_format=cfg["response_format"],
                tool_choice=cfg["tool_choice"],
                tools=cfg["tools"],
            )
            template_data = {
                "id": data.get("id"),
                "name": data.get("name"),
                "description": data.get("description", ""),
                "messages": (prompt_config_raw or {}).get("messages", []),
                "model_configuration": model_config,
                "variable_names": data.get("variable_names", {}),
                "version": data.get("version"),
                "is_default": data.get("is_default", True),
                "evaluation_configs": data.get("evaluation_configs", []),
                "status": data.get("status"),
                "error_message": data.get("error_message"),
                "metadata": data.get("metadata"),
                "placeholders": (prompt_config_raw or {}).get("placeholders", {}),
            }
            template = PromptTemplate(**template_data)
            template._is_draft = data.get("is_draft") is True
            return template

        if response.request.method == HttpMethod.POST.value and response.url.endswith(
            Routes.create_template.value
        ):
            return data["result"]

        # Return raw data for other endpoints
        return data

    @classmethod
    def _handle_error(cls, response) -> None:
        # 401 (no valid keys) and 403 (keys without access) are both an authentication failure, as elsewhere in the SDK.
        if response.status_code in (401, 403):
            raise http_auth_error(response)
        if response.status_code == 404:
            raise TemplateNotFound(_template_name_param(response))
        if response.status_code == 400:
            detail = None
            try:
                detail = response.json()
            except Exception:
                detail = None

            # The server's error envelope puts the code at the top level ("code"), and keeps a dict "result"
            # with "error_code" and "name" when the view gives one; older servers send "error_code" at the top.
            if isinstance(detail, dict):
                result = detail.get("result") if isinstance(detail.get("result"), dict) else {}
                codes = (detail.get("code"), detail.get("error_code"), result.get("error_code"))
                if "TEMPLATE_ALREADY_EXIST" in codes:
                    raise TemplateAlreadyExists(detail.get("name") or result.get("name") or "<unknown>")

            # Handle specific "No version found for label" error from get-by-name
            if (
                isinstance(detail, dict)
                and isinstance(detail.get("result"), str)
                and "No version found for label" in detail["result"]
            ):
                template_name = _template_name_param(response)
                label_name = _template_query_param(response, "label") or detail.get("label")
                if not label_name:
                    match = _MISSING_LABEL.search(detail["result"])
                    if match:
                        label_name = match.group(1)
                if label_name:
                    raise TemplateNotFound(
                        template_name,
                        message=f"Prompt template '{template_name}' has no version with label '{label_name}'.",
                    )
                raise TemplateNotFound(
                    template_name,
                    message=f"Prompt template '{template_name}': {detail['result']}",
                )

            # The server reports a deleted template, or a version it does not
            # have, as HTTP 400 with these words rather than 404. They are
            # definite answers, so a cached copy must not outlive them. The
            # "Failed to retrieve template" prefix alone is not: that route
            # puts it on every error it catches.
            if isinstance(detail, dict):
                text = " ".join(
                    value for value in (detail.get("result"), detail.get("message"), detail.get("detail"))
                    if isinstance(value, str)
                )
                if "No PromptTemplate matches the given query" in text:
                    raise TemplateNotFound(_template_name_param(response))
                if _MISSING_VERSION.search(text):
                    raise TemplateNotFound(_template_name_param(response))

            message = detail.get("message") if isinstance(detail, dict) else None
            raise SDKException(server_reason(response) if message else "Bad request – please verify request body.")
        if response.status_code >= 400:
            raise request_refused(response)


# "No version 'v2' found for this template" (and "... for template 'x'").
_MISSING_VERSION = re.compile(r"No version '[^']*' found for (?:this template|template ')")

# "No version found for label 'staging'" (or without quotes).
_MISSING_LABEL = re.compile(r"No version found for label\s+'?([^']+?)'?\s*$")

# The by-name route's answer when more than one template has the name ("... get() returned more than one
# PromptTemplate -- it returned 2!").
_DUPLICATE_NAMES = "returned more than one PromptTemplate"

# The server's message when it refuses to create a template under a name it already has.
_TEMPLATE_EXISTS_TEXT = "A template with this name already exists."


def _template_query_param(response, key: str) -> Optional[str]:
    """Read a query parameter from the request URL, or None if missing."""
    import urllib.parse as _up

    request = getattr(response, "request", None)
    url = getattr(request, "url", None) or getattr(response, "url", "") or ""
    qs = _up.parse_qs(_up.urlparse(url).query)
    return qs.get(key, [None])[0] or None


def _template_name_param(response) -> str:
    """The request's 'name' query parameter, for a not-found message."""
    return _template_query_param(response, "name") or "unknown"


def _status_of(exc: BaseException) -> Optional[int]:
    response = getattr(exc, "response", None) if isinstance(exc, _requests.exceptions.HTTPError) else None
    return getattr(response, "status_code", None)


def _template_access_denied(exc: BaseException) -> bool:
    """The server answered that this caller may not have the template, or that it does not exist."""
    return isinstance(exc, (InvalidAuthError, TemplateNotFound)) or _status_of(exc) in (401, 403, 404)


def _template_fetch_transient(exc: BaseException) -> bool:
    """A failure that says nothing about the template: no answer, a rate limit or a server error."""
    if isinstance(exc, (_requests.exceptions.ConnectionError, _requests.exceptions.Timeout)):
        return True
    status = _status_of(exc)
    return status is not None and (status == 429 or status >= 500)


def _template_cache_scope(
    client: APIKeyAuth,
    *,
    headers: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """The parts of a template cache key that tie it to one client: its base URL, its effective plain http opt-in
    and a digest of its effective auth and workspace headers (raw header values are not kept in the cache)."""
    effective = dict(client._default_headers if headers is None else headers)
    normalized = sorted((name.lower(), value) for name, value in effective.items())
    opted_in = "1" if _guard.insecure_http_allowed(client._allow_insecure_http) else "0"
    digest = _hashlib.sha256(_json.dumps(normalized, separators=(",", ":")).encode("utf-8")).hexdigest()
    return [client._base_url, opted_in, digest]


_active_cache_scope: ContextVar[Optional["_PromptRequestScope"]] = ContextVar(
    "_prompt_active_cache_scope", default=None
)


class _PromptRequestScope:
    def __init__(self, client: APIKeyAuth):
        self.client = client
        self.value: Optional[List[str]] = _template_cache_scope(client)
        self.header_names = {name.lower() for name in client._default_headers}
        self._token = _active_cache_scope.set(self)

    def observe_response(self, response) -> None:
        history = getattr(response, "history", None)
        if not history:
            return
        initial_req = getattr(history[0], "request", None)
        final_req = getattr(response, "request", None)
        if initial_req is None or final_req is None:
            return
        self._observe_redirect(initial_req.headers, final_req.headers)

    def observe_no_answer(self, exc: BaseException) -> None:
        """No final response: the identity is that of the request that got no answer, which ``requests`` names."""
        session = self.client._session_for_headers()
        if session is None:  # not known, so no copy covers it
            self.value = None
        elif getattr(exc, _ANSWERED_ATTR, False):  # a redirect was followed first, and may have changed the identity
            self._observe_redirect({**session.headers, **self.client._request_headers()}, exc.request.headers)

    def _observe_redirect(self, sent: Mapping[str, str], redirected: Mapping[str, str]) -> None:
        initial = {name.lower(): value for name, value in sent.items()}
        final = {name.lower(): value for name, value in redirected.items()}
        # Keep explicitly configured headers and changes made by redirects, not
        # unchanged transport defaults (User-Agent, Content-Length, etc.). This
        # preserves the same key as a direct request under the final identity.
        names = self.header_names | {
            name for name, value in final.items() if initial.get(name) != value
        }
        self.value = _template_cache_scope(
            self.client,
            headers={name: value for name, value in final.items() if name in names},
        )

    def close(self) -> None:
        _active_cache_scope.reset(self._token)


def _scoped_request(client: APIKeyAuth, config: RequestConfig, response_handler=None):
    scope = _active_cache_scope.get()
    if scope is None or scope.client is not client:
        return client.request(config, response_handler=response_handler)

    received = False

    class ScopedResponseHandler:
        @staticmethod
        def parse(response):
            nonlocal received
            # HttpClient invokes this back on the caller's thread, after
            # Requests has followed every redirect and before HTTP errors
            # or response parsing can trigger stale-cache fallback.
            scope.observe_response(response)
            received = True
            return (
                response_handler.parse(response=response)
                if response_handler
                else response
            )

    try:
        return client.request(config, response_handler=ScopedResponseHandler)
    except Exception as exc:
        if (
            not received
            and isinstance(
                exc,
                (_requests.exceptions.ConnectionError, _requests.exceptions.Timeout),
            )
            and getattr(exc, "request", None) is not None
        ):
            # A failed transport may have followed redirects without a final
            # response. Only a copy kept for the identity it ended with may
            # cover it, never one of an earlier identity.
            scope.observe_no_answer(exc)
        raise


def _template_missing(exc: BaseException) -> bool:
    """The server answered that the template, or the version or label asked for, does not exist."""
    return isinstance(exc, TemplateNotFound) or _status_of(exc) == 404


_default_version_warned: set = set()
_default_version_lock = threading.Lock()


def _may_use_default_version(allow_default_fallback: Optional[bool], has_chain: bool) -> bool:
    """Whether a lookup that names no version or label may use the server's choice when none is labelled 'production'.

    The caller's own word counts. Without one it may, unless the caller gave a chain, which says what to try.
    """
    return not has_chain if allow_default_fallback is None else bool(allow_default_fallback)


def _accept_default_version(name: str, template: PromptTemplate) -> PromptTemplate:
    """Take the version the server chose for a caller who named none, with one warning per prompt name."""
    with _default_version_lock:
        is_first = name not in _default_version_warned
        _default_version_warned.add(name)
    if is_first:
        draft = " This is an uncommitted draft and can change at any time; commit it before you label it."
        logger.warning(
            "No version of prompt '%s' is labelled 'production', so version '%s' is used.%s To choose one, label it "
            "with Prompt.assign_label_to_template_version(template_name=..., version=..., label='production'), or "
            "ask for one with version=... or label=...",
            name,
            template.version,
            draft if template._is_draft else "",
        )
    return template


@dataclass(frozen=True)
class PromptFallbackSelector:
    """Single candidate selector for caller-defined prompt fallback chains.

    Precedence within a selector:
    1. ``default=True`` queries the server default endpoint (``get_template_by_name``).
    2. Otherwise ``version`` and ``label`` (or ``environment`` mapped to ``label`` when ``label`` is unset)
       are queried on ``prompt_label_get_by_name`` (``version`` > ``label`` > ``environment``).
    """

    version: Optional[str] = None
    label: Optional[str] = None
    environment: Optional[str] = None
    default: bool = False


FallbackSelectorInput = Union[PromptFallbackSelector, Mapping[str, Any]]


def _normalize_fallback_selector(raw: FallbackSelectorInput) -> Tuple[Optional[str], Optional[str], bool, str]:
    if isinstance(raw, PromptFallbackSelector):
        ver = raw.version.strip() if isinstance(raw.version, str) and raw.version.strip() else None
        lbl_raw = raw.label if (isinstance(raw.label, str) and raw.label.strip()) else raw.environment
        lbl = lbl_raw.strip() if isinstance(lbl_raw, str) and lbl_raw.strip() else None
        use_default = bool(raw.default)
    elif isinstance(raw, Mapping):
        ver_val = raw.get("version")
        lbl_val = raw.get("label") or raw.get("environment")
        ver = str(ver_val).strip() if ver_val is not None and str(ver_val).strip() else None
        lbl = str(lbl_val).strip() if lbl_val is not None and str(lbl_val).strip() else None
        use_default = bool(raw.get("default", False))
    else:
        raise ValueError(
            f"Unsupported prompt fallback selector type: {type(raw).__name__}. "
            "Expected PromptFallbackSelector or mapping."
        )

    if use_default:
        return (None, None, True, "default")
    if not ver and not lbl:
        raise ValueError(
            "Each prompt fallback selector must specify at least one of version, label, environment, or default=True."
        )
    parts: List[str] = []
    if ver:
        parts.append(f"version={ver}")
    if lbl:
        parts.append(f"label={lbl}")
    return (ver, lbl, False, ",".join(parts))


def _build_selector_chain(
    *,
    version: Optional[str],
    label: Optional[str],
    environment: Optional[str],
    fallback_selector: Optional[FallbackSelectorInput],
    fallback_chain: Optional[Sequence[FallbackSelectorInput]],
    allow_default_fallback: bool,
) -> Tuple[List[Tuple[Optional[str], Optional[str], bool, str]], bool]:
    has_custom = fallback_selector is not None or bool(fallback_chain)
    primary_ver = version.strip() if isinstance(version, str) and version.strip() else None
    primary_lbl_raw = label if (isinstance(label, str) and label.strip()) else environment
    primary_lbl = primary_lbl_raw.strip() if isinstance(primary_lbl_raw, str) and primary_lbl_raw.strip() else None

    raw_items: List[FallbackSelectorInput] = []
    if primary_ver or primary_lbl:
        raw_items.append(PromptFallbackSelector(version=primary_ver, label=primary_lbl))
    else:
        raw_items.append(PromptFallbackSelector(label="production"))

    if fallback_selector is not None:
        raw_items.append(fallback_selector)
    if fallback_chain:
        raw_items.extend(as_list(fallback_chain))
    if allow_default_fallback:
        raw_items.append(PromptFallbackSelector(default=True))

    deduped: List[Tuple[Optional[str], Optional[str], bool, str]] = []
    seen: set[Tuple[Optional[str], Optional[str], bool]] = set()
    for item in raw_items:
        norm = _normalize_fallback_selector(item)
        key = (norm[0], norm[1], norm[2])
        if key not in seen:
            seen.add(key)
            deduped.append(norm)
    return deduped, has_custom


def _template_cache_key(
    client: APIKeyAuth,
    name: str,
    version: Optional[str],
    label: Optional[str],
    allow_default_fallback: bool,
    *,
    environment: Optional[str] = None,
    fallback_selector: Optional[FallbackSelectorInput] = None,
    fallback_chain: Optional[Sequence[FallbackSelectorInput]] = None,
    scope: Optional[Sequence[str]] = None,
) -> str:
    """The cache key of one ``Prompt.get_template_by_name`` lookup."""
    resolved_label = label or environment
    effective_scope = _template_cache_scope(client) if scope is None else list(scope)
    chain, has_custom = _build_selector_chain(
        version=version,
        label=label,
        environment=environment,
        fallback_selector=fallback_selector,
        fallback_chain=fallback_chain,
        allow_default_fallback=allow_default_fallback,
    )
    if not has_custom and environment is None:
        may_use_default = bool(allow_default_fallback and not (version or label))
        return _json.dumps(
            ["prompt-template", name, version or None, label or None, may_use_default, *effective_scope]
        )
    serialized_chain = [[v, lbl, d] for (v, lbl, d, _desc) in chain]
    return _json.dumps(
        ["prompt-template", name, version or None, resolved_label or None, serialized_chain, *effective_scope]
    )


def _fetch_template(
    client: APIKeyAuth,
    name: str,
    version: Optional[str],
    label: Optional[str],
    allow_default_fallback: bool,
    *,
    environment: Optional[str] = None,
    fallback_selector: Optional[FallbackSelectorInput] = None,
    fallback_chain: Optional[Sequence[FallbackSelectorInput]] = None,
    wait_on_rate_limit: bool = True,
) -> PromptTemplate:
    """Fetch, with ``client``, the template a ``Prompt.get_template_by_name`` lookup asks for.

    Precedence:
    1. Explicit primary selector (``version`` > ``label`` > ``environment``), or ``label='production'`` when unset.
    2. Caller-provided ``fallback_selector`` and ordered ``fallback_chain`` candidates.
    3. Server default version endpoint when ``allow_default_fallback=True`` (see ``_may_use_default_version``).

    Without a custom chain, a version or label that the caller named and that is missing raises ``TemplateNotFound``,
    and any denial or server error is raised immediately. With a custom chain, missing or unauthorized candidates advance
    through the chain and fail with an actionable error summarizing the exhausted chain if none succeed.
    """

    def get(route: Routes, params: Dict[str, str]) -> PromptTemplate:
        return _scoped_request(
            client,
            RequestConfig(
                method=HttpMethod.GET,
                url=client._base_url + "/" + route.value,
                params=params,
                wait_on_rate_limit=wait_on_rate_limit,
            ),
            response_handler=PromptResponseHandler,
        )

    selectors, has_custom = _build_selector_chain(
        version=version,
        label=label,
        environment=environment,
        fallback_selector=fallback_selector,
        fallback_chain=fallback_chain,
        allow_default_fallback=allow_default_fallback,
    )

    if not has_custom:
        resolved_label = label or environment
        if version or resolved_label:
            params = {"name": name}
            if version:
                params["version"] = version
            if resolved_label:
                params["label"] = resolved_label
            return get(Routes.prompt_label_get_by_name, params)

        try:
            return get(Routes.prompt_label_get_by_name, {"name": name, "label": "production"})
        except Exception as exc:  # noqa: BLE001 - only a missing label falls back; anything else is re-raised
            if not (allow_default_fallback and _template_missing(exc)):
                raise
        return _accept_default_version(name, get(Routes.get_template_by_name, {"name": name}))

    attempts: List[str] = []
    saw_auth_error: Optional[InvalidAuthError] = None
    last_exc: Optional[BaseException] = None

    for idx, (cand_ver, cand_lbl, use_default, desc) in enumerate(selectors):
        try:
            if use_default:
                tpl = get(Routes.get_template_by_name, {"name": name})
            else:
                params = {"name": name}
                if cand_ver:
                    params["version"] = cand_ver
                if cand_lbl:
                    params["label"] = cand_lbl
                tpl = get(Routes.prompt_label_get_by_name, params)
            if idx > 0:
                logger.warning(
                    "Prompt template '%s' resolved via fallback selector '%s' after prior candidates failed (%s).",
                    name,
                    desc,
                    "; ".join(attempts),
                )
            return tpl
        except InvalidAuthError as exc:
            saw_auth_error = exc
            last_exc = exc
            attempts.append(f"{desc}: unauthorized")
            continue
        except Exception as exc:  # noqa: BLE001 - advance chain only on missing candidates
            if _template_missing(exc):
                last_exc = exc
                attempts.append(f"{desc}: not found")
                continue
            raise

    summary = f"Tried selectors [{'; '.join(attempts)}] for prompt template '{name}'."
    if saw_auth_error is not None:
        raise InvalidAuthError(
            f"Unauthorized while resolving prompt template '{name}' across configured fallback chain. {summary} "
            "Verify API credentials/permissions or adjust fallback_chain selectors."
        ) from saw_auth_error
    raise TemplateNotFound(
        name,
        message=(
            f"Prompt template '{name}' could not be resolved across configured fallback chain. {summary} "
            "Pass a valid version/label/environment, extend fallback_chain, or supply a fallback PromptTemplate."
        ),
    ) from last_exc


def _template_refresh(
    cache: PromptCache,
    cache_key: str,
    client: APIKeyAuth,
    name: str,
    version: Optional[str],
    label: Optional[str],
    allow_insecure_http: Optional[bool],
    allow_default_fallback: bool,
    *,
    environment: Optional[str] = None,
    fallback_selector: Optional[FallbackSelectorInput] = None,
    fallback_chain: Optional[Sequence[FallbackSelectorInput]] = None,
) -> Callable[[], Optional[PromptTemplate]]:
    """A function for the cache's refresh workers that fetches the template cached under ``cache_key`` again."""
    api_key = client._fi_api_key
    secret_key = client._fi_secret_key
    base_url = client._base_url
    timeout = client._default_timeout

    def refresh() -> Optional[PromptTemplate]:
        own = APIKeyAuth(
            fi_api_key=api_key,
            fi_secret_key=secret_key,
            fi_base_url=base_url,
            allow_insecure_http=allow_insecure_http,
            timeout=timeout,
        )
        request_scope = _PromptRequestScope(own)
        try:
            if (
                _template_cache_key(
                    own,
                    name,
                    version,
                    label,
                    allow_default_fallback,
                    environment=environment,
                    fallback_selector=fallback_selector,
                    fallback_chain=fallback_chain,
                )
                != cache_key
            ):
                return None
            template = _fetch_template(
                own,
                name,
                version,
                label,
                allow_default_fallback,
                environment=environment,
                fallback_selector=fallback_selector,
                fallback_chain=fallback_chain,
            )
            if request_scope.value is None:
                return None
            effective_key = _template_cache_key(
                own,
                name,
                version,
                label,
                allow_default_fallback,
                environment=environment,
                fallback_selector=fallback_selector,
                fallback_chain=fallback_chain,
                scope=request_scope.value,
            )
            if effective_key != cache_key:
                cache.set(effective_key, template.model_copy(deep=True))
                return None
            return template
        except Exception as exc:  # noqa: BLE001 - any answer drops the cached copy; the error is re-raised
            if not _template_fetch_transient(exc) and request_scope.value is not None:
                effective_key = _template_cache_key(
                    own,
                    name,
                    version,
                    label,
                    allow_default_fallback,
                    environment=environment,
                    fallback_selector=fallback_selector,
                    fallback_chain=fallback_chain,
                    scope=request_scope.value,
                )
                cache.discard(effective_key)
            raise
        finally:
            request_scope.close()
            own.close()

    return refresh


class Prompt(APIKeyAuth, LabelManagementMixin):
    # Use global prompt_cache; keep TTL alias for backward compat
    CACHE_TTL_SEC: int = prompt_cache._ttl_sec

    @staticmethod
    def _dict_to_prompt_template(item: Dict) -> PromptTemplate:
        """Safely convert backend JSON to PromptTemplate."""

        prompt_config_raw = item.get("prompt_config")

        if prompt_config_raw:
            pc = prompt_config_raw[0] if isinstance(prompt_config_raw, list) else prompt_config_raw
            cfg_raw = pc.get("configuration", {})
            cfg = {
                "model_name": cfg_raw.get("model_name") or cfg_raw.get("model"),
                "temperature": cfg_raw.get("temperature"),
                "frequency_penalty": cfg_raw.get("frequency_penalty"),
                "presence_penalty": cfg_raw.get("presence_penalty"),
                "max_tokens": cfg_raw.get("max_tokens"),
                "top_p": cfg_raw.get("top_p"),
                "response_format": cfg_raw.get("response_format"),
                "tool_choice": cfg_raw.get("tool_choice"),
                "tools": cfg_raw.get("tools"),
            }
            model_config = ModelConfig(
                model_name=cfg["model_name"] or "unavailable",
                temperature=cfg["temperature"] if cfg["temperature"] is not None else 0,
                frequency_penalty=cfg["frequency_penalty"] if cfg["frequency_penalty"] is not None else 0,
                presence_penalty=cfg["presence_penalty"] if cfg["presence_penalty"] is not None else 0,
                max_tokens=cfg["max_tokens"],
                top_p=cfg["top_p"] if cfg["top_p"] is not None else 0,
                response_format=cfg["response_format"] if cfg["response_format"] is not None else None,
                tool_choice=cfg["tool_choice"] if cfg["tool_choice"] is not None else None,
                tools=cfg["tools"] if cfg["tools"] is not None else None,
            )
            messages = pc.get("messages", [])
        else:
            # Backend list endpoint doesn't include promptConfig; leave these
            # attributes unset so we don't mislead users with fake defaults.
            model_config = None
            messages = None

        return PromptTemplate(
            id=item.get("id"),
            name=item.get("name"),
            description=item.get("description", ""),
            messages=messages or [],
            model_configuration=model_config or ModelConfig(),
            variable_names=item.get("variable_names", {}),
            version=item.get("version"),
            is_default=item.get("is_default", True),
            evaluation_configs=item.get("evaluation_configs", []),
            status=item.get("status"),
            error_message=item.get("error_message"),
            metadata=item.get("metadata"),
            placeholders=item.get("placeholders", {}),
        )

    @classmethod
    def list_templates(
        cls,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        *,
        allow_insecure_http: Optional[bool] = None,
        timeout: Timeout = DEFAULT_TIMEOUT,
    ) -> Dict:
        """Return the raw JSON payload from GET /model-hub/prompt-templates/.
        """

        auth_client = APIKeyAuth(
            fi_api_key=fi_api_key,
            fi_secret_key=fi_secret_key,
            fi_base_url=fi_base_url,
            allow_insecure_http=allow_insecure_http,
            timeout=timeout,
            user_agent=handwritten_user_agent(),
        )

        try:
            return auth_client.request(
                config=RequestConfig(
                    method=HttpMethod.GET,
                    url=auth_client._base_url + "/" + Routes.list_templates.value,
                ),
                response_handler=SimpleJsonResponseHandler,
            )
        finally:
            auth_client.close()

    def __init__(
        self,
        template: Optional[PromptTemplate] = None,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        **kwargs,
    ):
        """Work with ``template``. One without an ``id`` is looked up by its name.

        When the server has that name, a template with messages or model settings of its own keeps them and takes
        only the server's ``id`` and ``version``; ``open()`` loads the server's prompt in its place. A template
        with only a name is replaced by the server's prompt at once.
        """
        kwargs.setdefault("user_agent", handwritten_user_agent())
        super().__init__(
            fi_api_key=fi_api_key,
            fi_secret_key=fi_secret_key,
            fi_base_url=fi_base_url,
            **kwargs,
        )

        # Labels requested for a draft, by template id; they are assigned on commit
        self._pending_labels: Dict[str, List[str]] = {}
        # and those of templates that are not created yet, with the template object
        self._new_template_labels: List[Tuple[PromptTemplate, List[str]]] = []
        self._resolved_label: Optional[str] = None
        self._last_generation_id: Optional[str] = None
        # The caller's own template that took the id of a stored one; open() still has to load that one.
        self._own_template: Optional[PromptTemplate] = None

        if template and not template.id:
            try:
                stored = self._fetch_template_by_name(template.name)
                if template.messages or "model_configuration" in template.model_fields_set:
                    # A copy, so that the caller can use the same template with other keys.
                    self._own_template = template.model_copy(update={"id": stored.id, "version": stored.version})
                    logger.warning(
                        "The server already has the prompt '%s' (version %s). The messages and model settings of your "
                        "template are kept; call open() to load the server's.",
                        template.name,
                        stored.version,
                    )
                self.template = self._own_template or stored
            except TemplateNotFound:
                logger.warning(
                    "Template not found in the backend. Create a new template before running."
                )
                self.template = template
            except Exception as exc:  # noqa: BLE001 - logged here; create() repeats the lookup and raises the error
                # The constructor raises nothing for a lookup that failed (a refused plain-http request included).
                # This is not read as "not found": create() looks the name up again and raises the error.
                logger.warning(
                    "Could not check whether template '%s' exists in the backend (%s).",
                    template.name,
                    type(exc).__name__,
                )
                self.template = template
        else:
            self.template = template

    def generate(self, requirements: str) -> "Prompt":
        """Submit a generation job and return self for chaining.

        Queued responses leave messages unchanged; ``last_generation_id``
        identifies the submitted job. Legacy immediate prompt results still
        update the last message.
        """
        if not self.template:
            raise ValueError("No template configured")
        response = self.request(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=self._base_url + "/" + Routes.generate_prompt.value,
                json={"statement": requirements},
            ),
            response_handler=PromptResponseHandler,
        )
        self._apply_generation_response(response)
        return self

    def improve(self, requirements: str) -> "Prompt":
        """Submit an improvement job and return self for chaining.

        As with ``generate()``, queued responses expose ``last_generation_id``
        without replacing the current messages.
        """
        if not self.template:
            raise ValueError("No template configured")

        existing_prompt = (
            self.template.messages[-1].content if self.template.messages else ""
        )

        improved_response = self.request(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=self._base_url + "/" + Routes.improve_prompt.value,
                json={
                    "existing_prompt": existing_prompt,
                    "improvement_requirements": requirements,
                },
            ),
            response_handler=PromptResponseHandler,
        )
        self._apply_generation_response(improved_response)
        return self

    @_default_property
    def last_generation_id(self) -> Optional[str]:
        """Job ID from the latest successful generate/improve response, if present."""
        return self._last_generation_id

    def _apply_generation_response(self, response) -> None:
        result = response.get("result", response) if isinstance(response, dict) else None
        self._last_generation_id = (
            result.get("generation_id") if isinstance(result, dict) else None
        )
        # Retain support for older backends returning an immediate prompt.
        if isinstance(result, dict) and "prompt" in result and self.template.messages:
            self.template.messages[-1].content = result["prompt"]

    def create(self, *, label: Optional[str] = None) -> "Prompt":
        """Create a draft prompt template and return self for chaining.

        If a label is provided, it will be assigned after the draft is committed
        (labels cannot be assigned to drafts). The label is remembered and
        applied on the next commit of this template version.
        """
        if not self.template:
            raise ValueError("template must be set")

        if self.template.id:
            raise TemplateAlreadyExists(self.template.name)
        template = self.template

        if self.template.name:
            # A name the server holds more than once is reported as already existing. When the lookup gets no usable
            # answer (a transport failure, 429 or 5xx), the create goes ahead, and the server refuses a name it has.
            # Any other error (a denial, a refused plain-http request) is raised as it is and nothing is created.
            try:
                self._fetch_template_by_name(self.template.name)
            except TemplateNotFound:
                pass
            except SDKException as exc:
                if type(exc) is SDKException and _DUPLICATE_NAMES in str(exc):
                    raise TemplateAlreadyExists(self.template.name) from exc
                raise
            except Exception as exc:
                if not _template_fetch_transient(exc):
                    raise
                logger.warning(
                    "Could not check whether template '%s' exists (%s); the create request is sent without the check.",
                    self.template.name,
                    type(exc).__name__,
                )
            else:
                raise TemplateAlreadyExists(self.template.name)

        method = HttpMethod.POST
        url = self._base_url + "/" + Routes.create_template.value

        messages, placeholders = self._prepare_messages_and_placeholders()

        json = {
            "name": self.template.name,
            "description": self.template.description or "",
            "prompt_config": [
                {
                    "messages": messages,
                    "configuration": _model_config_to_wire(self.template.model_configuration),
                    "placeholders": list(placeholders.keys()),
                }
            ],
            "variable_names": self.template.variable_names,
            "evaluation_configs": self.template.evaluation_configs or [],
            "metadata": self.template.metadata or {},
            "placeholders": placeholders,
        }

        try:
            response = self.request(
                config=RequestConfig(
                    method=method,
                    url=url,
                    json=json,
                ),
                response_handler=PromptResponseHandler,
            )
        except TemplateAlreadyExists as exc:
            if exc.template_name == "<unknown>":
                raise TemplateAlreadyExists(self.template.name) from exc
            raise
        except SDKException as exc:
            # A server that refuses a duplicate name with only the message text (no code) means the same thing.
            if type(exc) is SDKException and str(exc) == _TEMPLATE_EXISTS_TEXT:
                raise TemplateAlreadyExists(self.template.name) from exc
            raise

        template.id = response["id"]
        template.name = response["name"]
        template.version = response.get("template_version") or response.get("created_version") or "v1"
        template.metadata = response.get("metadata", {})

        # Remember labels for assignment on commit (cannot assign on drafts)
        self._move_waiting_labels(template, template)
        if label is not None:
            self._queue_label(label, template)

        return self

    def _create_new_draft(self, *, label: Optional[str] = None) -> None:
        """
        Calls the internal add-new-draft endpoint to create a new version
        and updates the client's state with the new version number.
        """
        if not self.template or not self.template.id:
            raise ValueError("Template must be created before creating a new version.")

        url = (
            self._base_url
            + "/"
            + Routes.add_new_draft.value.format(template_id=self.template.id)
        )

        messages, placeholders = self._prepare_messages_and_placeholders()

        model_config = _model_config_to_wire(self.template.model_configuration)

        draft_entry = {
            "prompt_config": [
                {
                    "messages": messages,
                    "configuration": model_config,
                    "placeholders": list(placeholders.keys()),
                }
            ],
            "variable_names": self.template.variable_names,
            "evaluation_configs": self.template.evaluation_configs or [],
            "metadata": self.template.metadata or {},
            "placeholders": placeholders,
        }

        body = {"new_prompts": [draft_entry]}

        response = self.request(
            config=RequestConfig(method=HttpMethod.POST, url=url, json=body),
            response_handler=PromptResponseHandler,
        )

        if isinstance(response, dict) and response:
            result = response.get("result")
            if isinstance(result, list) and result:
                new_version_data = result[0]
                self.template.version = new_version_data.get("template_version")
        else:
            logger.error(
                "Failed to create new version, unexpected response format from server."
            )

    def delete(self) -> bool:
        """Delete the current template (requires `self.template.id`).

        Returns True on HTTP 2xx, and with a warning on HTTP 404: the server
        has no such template any more. Other HTTP errors are raised and leave
        the template and cache unchanged. If the template has no `id`, a
        ValueError is raised.
        """
        if not self.template or not self.template.id:
            raise ValueError("Template ID missing; cannot delete.")

        request_scope = _PromptRequestScope(self)
        try:
            response = _scoped_request(
                self,
                RequestConfig(
                    method=HttpMethod.DELETE,
                    url=self._base_url
                    + "/"
                    + Routes.delete_template.value.format(template_id=self.template.id),
                ),
                response_handler=None,
            )

            if response.status_code == 404:
                logger.warning(
                    "The server has no prompt template '%s' (%s), so there was nothing to delete.",
                    self.template.name,
                    self.template.id,
                )
            elif response.status_code >= 400:
                raise request_refused(response)
            elif not 200 <= response.status_code < 300:
                raise SDKException(f"Template deletion did not succeed (HTTP {response.status_code}).")
            scope = request_scope.value
        finally:
            request_scope.close()

        if self.template.name and scope is not None:
            try:
                prompt_cache.invalidate_scoped_template(self.template.name, scope=scope)
            except Exception:
                logger.warning("Prompt cache invalidation failed after delete()", exc_info=True)

        # Clear local reference so user knows it's gone.
        self.template = None
        return True

    @classmethod
    def delete_template_by_name(
        cls,
        name: str,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        *,
        allow_insecure_http: Optional[bool] = None,
        timeout: Timeout = DEFAULT_TIMEOUT,
    ) -> bool:
        """Delete a template by its exact name, preserving cache on HTTP failure.
        """

        client = APIKeyAuth(
            fi_api_key=fi_api_key,
            fi_secret_key=fi_secret_key,
            fi_base_url=fi_base_url,
            allow_insecure_http=allow_insecure_http,
            timeout=timeout,
            user_agent=handwritten_user_agent(),
        )

        try:
            tmpl: PromptTemplate = client.request(
                config=RequestConfig(
                    method=HttpMethod.GET,
                    url=client._base_url + "/" + Routes.get_template_by_name.value,
                    params={"name": name},
                ),
                response_handler=PromptResponseHandler,
            )
            if not getattr(tmpl, "id", None):
                raise SDKException(f"The server returned no id for template '{name}'; nothing was deleted.")

            request_scope = _PromptRequestScope(client)
            try:
                response = _scoped_request(
                    client,
                    RequestConfig(
                        method=HttpMethod.DELETE,
                        url=client._base_url
                        + "/"
                        + Routes.delete_template.value.format(template_id=tmpl.id),
                    ),
                    response_handler=None,
                )
                if response.status_code >= 400:
                    raise request_refused(response)
                if not 200 <= response.status_code < 300:
                    raise SDKException(f"Template deletion did not succeed (HTTP {response.status_code}).")
                scope = request_scope.value
            finally:
                request_scope.close()

            if scope is not None:
                try:
                    prompt_cache.invalidate_scoped_template(name, scope=scope)
                except Exception:
                    logger.warning("Prompt cache invalidation failed after delete_template_by_name()", exc_info=True)

            return True
        finally:
            client.close()

    # Keep existing methods but update them to work with PromptTemplate
    def _fetch_template_by_name(self, name: str) -> PromptTemplate:
        """Fetch a template by exact name alone (the server's default version, else its latest one).

        The label route answers a name without a label or version with HTTP 400, so it is not used here. The
        constructor and ``create()`` do not wait at a rate limit for this check of the name.
        """
        response = self.request(
            config=RequestConfig(
                method=HttpMethod.GET,
                url=self._base_url + "/" + Routes.get_template_by_name.value,
                params={"name": name},
                wait_on_rate_limit=False,
            ),
            response_handler=PromptResponseHandler,
        )
        return response
    
    def _fetch_template_version_history(self):
        """Fetch template version history"""
        logger.info(f"Fetching template version history for {self.template.name}")

        # The history is paginated; read every page so no version is missed.
        results = []
        for page in range(1, 1001):
            # The handler checks the status, so an error page raises instead of ending the walk.
            data = self.request(
                config=RequestConfig(
                    method=HttpMethod.GET,
                    url=self._base_url + "/" + Routes.get_template_version_history.value,
                    params={"template_id": self.template.id, "page": page},
                ),
                response_handler=VersionListResponseHandler,
            )
            results.extend(data.get("results", []))
            if not data.get("next"):
                break
        if not results:
            raise ValueError(f"No template found with name: {self.template.name}")

        return results

    # ------------------------------------------------------------------
    # Public helpers
    # ------------------------------------------------------------------

    def list_template_versions(self):
        """Return full version history as provided by the backend.

        Each element in the returned list is the raw JSON entry that includes
        at least these keys: ``template_version``, ``is_draft`` and
        ``created_at``.
        """
        return self._fetch_template_version_history()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _current_version_is_draft(self) -> bool:
        """Check backend state to know if the current version is still draft."""
        if not self.template.id:
            return True  # not created yet: a label waits for the first commit
        # One filtered lookup (server-side ``template_version``), not a walk of the whole history.
        entry = self._find_version_entry(str(self.template.id), str(self.template.version))
        if entry is not None:
            return bool(entry.get("is_draft"))
        # If not found assume draft (conservative)
        return True

    def _fetch_model_details(self, model_name: str):
        if not model_name:
            raise ValueError("Model name is required")
        """Fetch model details"""
        response = self.request(
            config=RequestConfig(
                method=HttpMethod.GET,
                url=self._base_url + "/" + Routes.get_model_details.value,
                params={"model_name": model_name}
            )
        )

        results = response.json().get("results", [])
        if not results:
            raise ValueError(f"No model found with name: {model_name}")

        return results[0]

    # Public convenience
    @classmethod
    def get_template_by_name(
        cls,
        name: str,
        label: Optional[str] = None,
        version: Optional[str] = None,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        *,
        environment: Optional[str] = None,
        fallback_selector: Optional[FallbackSelectorInput] = None,
        fallback_chain: Optional[Sequence[FallbackSelectorInput]] = None,
        refresh_in_background: bool = False,
        allow_insecure_http: Optional[bool] = None,
        fallback: Optional[PromptTemplate] = None,
        allow_default_fallback: Optional[bool] = None,
        ttl_sec: Optional[int] = None,
        timeout: Timeout = DEFAULT_TIMEOUT,
    ) -> "Prompt":
        """
        Retrieve a prompt template by its exact name.

        If a version or label is specified, that version is fetched, and ``TemplateNotFound`` is raised when it does
        not exist. If neither is provided, the version with the 'production' label is fetched. When no version has
        that label, the server chooses: the default version, else the newest committed one, else the newest draft.
        One warning per prompt name then says which version is used, and whether it is an uncommitted draft.
        ``allow_default_fallback=False`` raises ``TemplateNotFound`` instead. With ``fallback_selector`` or
        ``fallback_chain`` the server chooses only when ``allow_default_fallback=True`` is passed.

        ``fallback`` is a ``PromptTemplate`` to use when the server answers that the template, or the version or
        label asked for, does not exist, and has no version to choose either. A deep copy of it is then returned
        (nothing is fetched for it) with a warning, and it is not cached, so the next call asks the server again.

        The returned ``Prompt`` holds a template of its own: a deep copy of the cached template, or of the
        ``fallback``. When this call fetches the template, it returns what it fetched and caches a deep copy. So
        changing the returned template (its messages, metadata or any other field, including through the
        ``Prompt``'s methods) changes neither the cached template nor what other calls return, and a later store
        in the cache does not change a template already returned.

        Templates are cached per name, version or label, and caller (keys, base URL and plain http opt-in) for
        ``ttl_sec`` seconds, 5 minutes by default. Within that time a call is answered from the cache. The next
        call after it fetches the template again and returns the result. It returns the cached copy, however old,
        with a warning, only when that fetch gets no answer (a connection error, timeout, 429 or 5xx); after a
        429 it does so at once, and waits to ask again only when there is no cached copy. Every other error is
        raised, and an answer that the keys are refused or the template is gone also drops the cached copy.

        With ``refresh_in_background=True`` a call does not wait for that fetch during one more TTL: it returns
        the cached copy at once, and a background worker fetches the template again for the calls after it. So
        a call can return a copy fetched up to twice its TTL ago. A call made later than that, or when no cache
        worker runs in this process (for example in a process forked after the cache was created), fetches itself.

        ``ttl_sec`` sets how long the template this call (or its background fetch) stores stays fresh. It does not
        change entries other calls stored. It must be a number of seconds from 0 to one day (86400); a negative,
        NaN, infinite or larger value raises ``ValueError``. With ``ttl_sec=0`` the call neither uses nor stores a cached copy:
        it always fetches in the foreground, does not return a copy another call cached (fresh or stale, even
        when its fetch gets no answer), and stores nothing. It still drops the cached copy when the server
        refuses the template or answers that it is gone.

        ``timeout`` is a number of seconds or a ``(connect, read)`` pair, for this call and for the ``Prompt`` it
        returns. With a number, opening a connection takes at most 10 seconds.
        """
        if fallback is not None and not isinstance(fallback, PromptTemplate):
            raise TypeError("fallback must be a PromptTemplate")
        # The chained comparison is also False for NaN.
        if ttl_sec is not None and not (0 <= ttl_sec <= MAX_TTL_SEC):
            raise ValueError(f"ttl_sec must be a number of seconds from 0 to {MAX_TTL_SEC} (one day)")
        use_cache = ttl_sec != 0
        allow_default_fallback = _may_use_default_version(
            allow_default_fallback, fallback_selector is not None or bool(fallback_chain)
        )

        client = APIKeyAuth(
            fi_api_key=fi_api_key,
            fi_secret_key=fi_secret_key,
            fi_base_url=fi_base_url,
            allow_insecure_http=allow_insecure_http,
            timeout=timeout,
            user_agent=handwritten_user_agent(),
        )
        cache = prompt_cache
        cache_key = _template_cache_key(
            client,
            name,
            version,
            label,
            allow_default_fallback,
            environment=environment,
            fallback_selector=fallback_selector,
            fallback_chain=fallback_chain,
        )

        def prompt_for(template: PromptTemplate) -> "Prompt":
            instance = cls(
                template=template,
                fi_api_key=fi_api_key,
                fi_secret_key=fi_secret_key,
                fi_base_url=fi_base_url,
                allow_insecure_http=allow_insecure_http,
                timeout=timeout,
            )
            instance._resolved_label = label
            return instance

        # The cache keeps the templates it is given and returns them as they are. A Prompt changes its template in
        # place, so each call is handed a deep copy of a cached template, and a template this call fetched is
        # cached as a deep copy: no caller's change reaches the cache or another caller.
        fresh = cache.get(cache_key) if use_cache else None
        if fresh is not None:
            client.close()
            return prompt_for(fresh.model_copy(deep=True))

        # With ttl_sec=0 no cached copy is used, not even when the fetch below gets no answer.
        stale, servable = cache.get_stale_in_window(cache_key) if use_cache else (None, False)
        if refresh_in_background and stale is not None and servable:
            # Expired less than one TTL ago: answer with the cached copy now and fetch the template again on a cache
            # worker. In every other case, also with no worker running in this process, fetch here; the copy then
            # only covers a fetch that gets no answer.
            refresh = _template_refresh(
                cache,
                cache_key,
                client,
                name,
                version,
                label,
                allow_insecure_http,
                allow_default_fallback,
                environment=environment,
                fallback_selector=fallback_selector,
                fallback_chain=fallback_chain,
            )
            if cache.refresh_async(cache_key, refresh, ttl_sec=ttl_sec):
                client.close()
                return prompt_for(stale.model_copy(deep=True))

        request_scope = _PromptRequestScope(client)
        try:
            template = _fetch_template(
                client,
                name,
                version,
                label,
                allow_default_fallback,
                environment=environment,
                fallback_selector=fallback_selector,
                fallback_chain=fallback_chain,
                wait_on_rate_limit=stale is None,
            )
            if use_cache and request_scope.value is not None:
                effective_key = _template_cache_key(
                    client,
                    name,
                    version,
                    label,
                    allow_default_fallback,
                    environment=environment,
                    fallback_selector=fallback_selector,
                    fallback_chain=fallback_chain,
                    scope=request_scope.value,
                )
                cache.set(effective_key, template.model_copy(deep=True), ttl_sec=ttl_sec)
            return prompt_for(template)

        except Exception as exc:
            effective_key = (
                _template_cache_key(
                    client,
                    name,
                    version,
                    label,
                    allow_default_fallback,
                    environment=environment,
                    fallback_selector=fallback_selector,
                    fallback_chain=fallback_chain,
                    scope=request_scope.value,
                )
                if request_scope.value is not None
                else None
            )
            if _template_access_denied(exc):
                # 401/403: this caller lost access; 404: the template is gone.
                # Drop the cached copy so no later call serves it either.
                if effective_key is not None:
                    cache.discard(effective_key)
                if fallback is not None and _template_missing(exc):
                    logger.warning(
                        "Prompt template '%s' was not found (%s); using the fallback template passed by the caller.",
                        name,
                        exc,
                    )
                    # Built without a template, then given the fallback, so that nothing is fetched by name for it.
                    prompt = cls(
                        template=None,
                        fi_api_key=fi_api_key,
                        fi_secret_key=fi_secret_key,
                        fi_base_url=fi_base_url,
                        allow_insecure_http=allow_insecure_http,
                        timeout=timeout,
                    )
                    prompt.template = fallback.model_copy(deep=True)
                    return prompt
                raise
            # A stale copy covers only a fetch that got no usable answer, and
            # only under the identity of that fetch, never a refusal.
            if use_cache and effective_key is not None and _template_fetch_transient(exc):
                effective_stale = (
                    stale if effective_key == cache_key else cache.get_stale(effective_key)
                )
                if effective_stale is not None:
                    logger.warning(
                        "Using stale cached template '%s' due to fetch failure: %s",
                        name,
                        exc,
                    )
                    return prompt_for(effective_stale.model_copy(deep=True))
            raise
        finally:
            request_scope.close()
            client.close()

    def open(
        self,
        *,
        label: Optional[str] = None,
        version: Optional[str] = None,
        environment: Optional[str] = None,
        fallback_selector: Optional[FallbackSelectorInput] = None,
        fallback_chain: Optional[Sequence[FallbackSelectorInput]] = None,
        allow_default_fallback: Optional[bool] = None,
    ) -> "Prompt":
        """Open an existing prompt template by name using optional fallback selectors, or create it if absent."""
        if not self.template:
            raise ValueError("Template must be provided before calling open().")
        has_explicit_lookup = any(
            v is not None for v in (label, version, environment, fallback_selector)
        ) or bool(fallback_chain)
        if self.template.id and not has_explicit_lookup and self.template is not self._own_template:
            return self
        name = self.template.name
        resolved_default = _may_use_default_version(
            allow_default_fallback, fallback_selector is not None or bool(fallback_chain)
        )
        had_existing_template = bool(self.template.id)
        before = self.template
        if name:
            try:
                self.template = _fetch_template(
                    self,
                    name,
                    version,
                    label,
                    resolved_default,
                    environment=environment,
                    fallback_selector=fallback_selector,
                    fallback_chain=fallback_chain,
                )
                self._move_waiting_labels(before, self.template)
                return self
            except TemplateNotFound as exc:
                # An explicitly selected label/version is a lookup on an existing
                # template.  Falling through to create() would turn a missing label
                # into the misleading TemplateAlreadyExists error when the template
                # already has an id.
                if had_existing_template and has_explicit_lookup:
                    selector = label or environment or version or "the requested selector"
                    selector_kind = "label" if (label or environment) else "version"
                    raise TemplateNotFound(
                        name,
                        cause=exc,
                        message=f"Prompt template '{name}' has no version with {selector_kind} '{selector}'.",
                    ) from exc
                pass
        return self.create(label=label or environment)

    def commit_current_version(self, message: str = "", *, set_default: bool = False, label: Optional[str] = None) -> bool:
        """Commit the current draft version.

        Parameters
        ----------
        message : str, optional
            Commit message describing this version. Defaults to empty string.
        set_default : bool, optional
            If True, mark this version as the default one for the template.
        label : str, optional
            Label to assign to this version (e.g., "production", "staging").
        """
        if not self.template or not self.template.id:
            raise ValueError("Template must exist before it can be committed.")
        if not self.template.version:
            raise ValueError("Cannot commit because template version is unknown.")

        body = {
            "version_name": self.template.version,
            "message": message,
            "set_default": set_default,
            "is_draft": False,
            "metadata": self.template.metadata or {},
        }

        self.request(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=self._base_url + "/" + Routes.commit_template.value.format(template_id=self.template.id),
                json=body,
            ),
            response_handler=SimpleJsonResponseHandler,
        )

        # Perform label assignment after successful commit if requested. A label that fails does not stop the others.
        if label:
            self._queue_label(label)
        labels = self._pending_labels.pop(str(self.template.id), [])
        failures: Dict[str, Exception] = {}
        for label_to_assign in labels:
            try:
                self._assign_label_by_name(label_to_assign)
            except Exception as exc:
                logger.error("Failed to assign label '%s' to version %s after commit: %s", label_to_assign, self.template.version, exc)
                failures[label_to_assign] = exc

        # After successful commit we refresh status info using history
        if not self._current_version_is_draft():
            self.template.status = "committed"
        if failures:
            # The commit went through; do not report plain success while a label is missing.
            first = next(iter(failures))
            raise PromptLabelAssignmentFailed(
                first, self.template.version, cause=failures[first], failed_labels=list(failures)
            )
        return True

    def create_new_version(
        self,
        *,
        template: Optional[PromptTemplate] = None,
        commit_message: str = "Auto-commit via SDK",
        set_default: bool = False,
        label: Optional[str] = None,
    ) -> "Prompt":
        """Commit current draft (if any) then create a fresh draft version.

        The helper guarantees we never leave an uncommitted draft behind.
        Returns self so the call can be chained (e.g. ``client.create_new_version().generate(...)``).
        """
        if not self.template:
            raise ValueError("Template must be configured before creating a new version.")

        # If caller supplied a new template object, merge its data into the current
        if template is not None:
            self._apply_template_updates(template)

        # If the current version is still in draft (backend-checked), commit it first.
        label_failure: Optional[PromptLabelAssignmentFailed] = None
        if self._current_version_is_draft():
            try:
                self.commit_current_version(message=commit_message, set_default=set_default, label=label)
            except PromptLabelAssignmentFailed as exc:
                # The commit went through; keep going so the next draft is still opened.
                label_failure = exc

        # Now create a fresh draft version
        try:
            self._create_new_draft()
        except Exception as draft_exc:
            if label_failure is None:
                raise
            # Keep the label failure visible: raise it, chained from the draft error.
            raise PromptLabelAssignmentFailed(
                label_failure.label,
                label_failure.version,
                cause=label_failure.__cause__,
                draft_error=draft_exc,
                failed_labels=label_failure.failed_labels,
            ) from draft_exc
        if label_failure is not None:
            raise PromptLabelAssignmentFailed(
                label_failure.label,
                label_failure.version,
                cause=label_failure.__cause__,
                new_draft_open=True,
                failed_labels=label_failure.failed_labels,
            )
        return self

    # ------------------------------------------------------------------
    # Draft update helpers
    # ------------------------------------------------------------------

    def _apply_template_updates(self, tpl: PromptTemplate) -> None:
        """Replace editable fields of ``self.template`` with those from *tpl*."""
        mutable_fields = (
            "messages",
            "description",
            "variable_names",
            "model_configuration",
            "evaluation_configs",
        )

        for field in mutable_fields:
            new_val = getattr(tpl, field, None)
            if new_val is not None:
                setattr(self.template, field, new_val)

    def save_current_draft(self) -> bool:
        """Push the current in-memory template state to the backend draft version."""
        if not self.template or not self.template.id:
            raise ValueError("Template must be created before it can be updated.")
        # Ensure the current version is still a draft according to backend
        if not self._current_version_is_draft():
            raise ValueError("Current version is already committed; create a new draft version first.")

        # Prepare messages and configuration just like in _create_new_draft
        messages, placeholders = self._prepare_messages_and_placeholders()

        model_cfg = _model_config_to_wire(self.template.model_configuration)

        body = {
            "is_run": False,  # purely save changes
            "is_sdk": True,
            "version": self.template.version,
            "prompt_config": [
                {
                    "messages": messages,
                    "configuration": model_cfg,
                    "placeholders": list(placeholders.keys()),
                }
            ],
            "variable_names": self.template.variable_names,
            "evaluation_configs": self.template.evaluation_configs or [],
            "metadata": self.template.metadata or {},
            "placeholders": placeholders,
        }

        self.request(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=self._base_url + "/" + Routes.run_template.value.format(template_id=self.template.id),
                json=body,
            ),
            response_handler=SimpleJsonResponseHandler,
        )

        return True

    @staticmethod
    def _is_plain_text_block(part: Any) -> bool:
        return (
            isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
            and set(part.keys()) <= {"type", "text"}
        )

    @classmethod
    def _render_nested_content(cls, value: Any, substitute) -> Any:
        if isinstance(value, str):
            return substitute(value)
        if isinstance(value, list):
            return [cls._render_nested_content(part, substitute) for part in value]
        if isinstance(value, dict):
            return {key: cls._render_nested_content(part, substitute) for key, part in value.items()}
        return copy.deepcopy(value)

    @classmethod
    def _normalize_compiled_content(cls, content: Any, substitute) -> Any:
        """Normalize content blocks and apply variable substitution without stringifying lists."""
        if content is None:
            return None
        if isinstance(content, str):
            return substitute(content)
        if isinstance(content, list):
            if not content:
                return ""
            if all(cls._is_plain_text_block(part) for part in content):
                return "".join(substitute(part["text"]) for part in content)
            return [cls._render_nested_content(part, substitute) for part in content]
        if isinstance(content, dict):
            return cls._render_nested_content(content, substitute)
        return substitute(str(content))

    @classmethod
    def _is_empty_system_message(cls, role: Any, content: Any) -> bool:
        if role != "system":
            return False
        if content is None:
            return True
        if isinstance(content, str):
            return content.strip() == ""
        if isinstance(content, list):
            return len(content) == 0 or (
                all(cls._is_plain_text_block(part) for part in content)
                and all(part["text"].strip() == "" for part in content)
            )
        return False

    @classmethod
    def _compile_message(cls, message: Any, substitute) -> Optional[dict]:
        if isinstance(message, dict):
            result = copy.deepcopy(message)
        elif hasattr(message, "model_dump"):
            # variable_names is SDK bookkeeping, not a provider message field.
            result = message.model_dump(exclude={"variable_names"})
        else:
            result = {
                "role": getattr(message, "role", None),
                "content": getattr(message, "content", None),
            }
        role = result.get("role")
        if role is None:
            raise ValueError("Message object missing 'role' attribute")
        normalized = cls._normalize_compiled_content(result.get("content"), substitute)
        if cls._is_empty_system_message(role, normalized):
            return None
        result["content"] = normalized
        return result

    def compile(self, **kwargs) -> list[dict]:
        """Return a fully-rendered list of chat messages by substituting variables and placeholders."""

        if not self.template or not self.template.messages:
            raise ValueError("Template must be loaded before compilation.")

        import re

        def _substitute_vars(text: str) -> str:
            """Replace {{var}} occurrences inside *text* using *kwargs*."""

            def _repl(match):
                var_name = match.group(1).strip()
                return str(kwargs.get(var_name, match.group(0)))

            return re.sub(r"\{\{\s*(\w+)\s*\}\}", _repl, text)

        compiled: list[dict] = []

        for msg in self.template.messages:
            # Allow both pydantic objects (MessageBase) and raw dicts
            if isinstance(msg, dict) and msg.get("type") == "placeholder":
                ph_name = msg.get("name")
                if ph_name in kwargs and isinstance(kwargs[ph_name], list):
                    # Insert each provided chat message
                    for ph_msg in kwargs[ph_name]:
                        if isinstance(ph_msg, dict) and "role" in ph_msg and "content" in ph_msg:
                            rendered = self._compile_message(ph_msg, _substitute_vars)
                            if rendered is not None:
                                compiled.append(rendered)
                        else:
                            raise ValueError(
                                f"Each chat message for placeholder '{ph_name}' must include 'role' and 'content'."
                            )
                else:
                    # Keep unresolved placeholders without sharing mutable data.
                    compiled.append(copy.deepcopy(msg))
            else:
                rendered = self._compile_message(msg, _substitute_vars)
                if rendered is not None:
                    compiled.append(rendered)

        from fi.prompt._tracing import stamp_current_span

        stamp_current_span(
            self.template,
            label=self._resolved_label,
        )
        return compiled

    def trace_context(
        self,
        *,
        variables: Optional[dict[str, Any]] = None,
        label: Optional[str] = None,
    ):
        """Return a scoped OTel context manager/decorator for this prompt version.

        Propagates ``gen_ai.prompt.template.*`` attributes into OpenTelemetry
        context for child LLM spans without leaking across calls. Acts as a
        no-op when OpenTelemetry is not installed.
        """
        from fi.prompt._tracing import PromptTraceContext

        return PromptTraceContext(self, variables=variables, label=label)

    def _prepare_messages_and_placeholders(self) -> tuple[list[dict], dict]:
        """Extract placeholder entries from messages and return (messages, placeholders)."""
        if not self.template:
            return [], {}

        messages: list[dict] = []
        placeholders: dict = {}

        # Check if there's a system message in the template messages
        has_system_message = any(
            (hasattr(msg, "role") and getattr(msg, "role") == "system")
            or (isinstance(msg, dict) and msg.get("role") == "system")
            for msg in (self.template.messages or [])
        )

        # Add a default empty system prompt if none exists
        if not has_system_message:
            messages.append(
                {"role": "system", "content": [{"type": "text", "text": ""}]}
            )

        for message in self.template.messages or []:
            message_dict = (
                message.model_dump()
                if hasattr(message, "model_dump")
                else dict(message)
                if isinstance(message, dict)
                else message.__dict__
            )

            # Placeholder entry – move to placeholders map and skip adding to messages
            if message_dict.get("type") == "placeholder":
                name = message_dict.get("name")
                if name:
                    # Initialize with empty array; runtime chat history can be supplied separately
                    placeholders.setdefault(name, [])
                continue

            # Normalize string content -> structured parts
            if isinstance(message_dict.get("content"), str):
                message_dict["content"] = [
                    {"type": "text", "text": message_dict["content"]}
                ]
            messages.append(message_dict)

        return messages, placeholders
