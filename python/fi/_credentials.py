"""One credential resolver for every platform module and the ``futureagi-py`` CLI.

Order:

1. explicit arguments (``FutureAGIClient(api_key=..., secret_key=..., base_url=...)``);
2. the process environment: ``FI_API_KEY``, ``FI_SECRET_KEY``, ``FI_BASE_URL``;
3. **one** saved login (``$XDG_CONFIG_HOME/futureagi/login.json``), whose keys are bound to the
   base URL saved with them. ``futureagi-py login`` writes this file. The shared missing-credentials
   error lists that command as a way to supply keys.

The security rules:

  ``FI_BASE_URL``) and differs from the login's base URL, the resolver does not use the saved keys;
- keys from arguments or the environment do not take the saved login's base URL: without
  ``base_url=`` / ``FI_BASE_URL`` they go to the default (``https://api.futureagi.com``). The saved
  login supplies keys only for the base URL stored with them.

This module imports nothing from ``fi.utils`` or ``fi.api``, which other distributions also ship.
Named profiles and the keyring come later.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

from fi.errors import AuthError

API_KEY_ENV = "FI_API_KEY"
SECRET_KEY_ENV = "FI_SECRET_KEY"
BASE_URL_ENV = "FI_BASE_URL"
DEFAULT_BASE_URL = "https://api.futureagi.com"
LOGIN_FILE_ENV = "FI_LOGIN_FILE"  # tests and CI point this somewhere else
PLATFORM_BASE_URL_ENV = "FI_PLATFORM_BASE_URL"
WORKSPACE_ID_ENV = "FI_WORKSPACE_ID"
ORGANIZATION_ID_ENV = "FI_ORGANIZATION_ID"
PLATFORM_TOKEN_ENV = "FI_PLATFORM_TOKEN"

AUTH_FAILURE_HINT = (
    "Check FI_API_KEY and FI_SECRET_KEY, or the fi_api_key and fi_secret_key constructor arguments."
)
PLATFORM_AUTH_FAILURE_HINT = (
    "Check FI_API_KEY and FI_SECRET_KEY, or the api_key and secret_key arguments of fi.platform.Client."
)


def auth_failure_message(message: str, hint: str = AUTH_FAILURE_HINT) -> str:
    """``message`` plus the settings to check after a 401 or 403 answer (names only, no key values)."""
    text = str(message)
    return text if hint in text else f"{text} {hint}"


class CredentialsMissingError(AuthError):
    """No API key / secret key could be resolved (an :class:`fi.errors.AuthError`).

    ``hint`` is one extra sentence a caller adds for its own context: a CLI group names its own
    flag there (``futureagi-py run`` adds ``--no-upload``), so the shared message names no group's
    flag."""

    def __init__(
        self,
        base_url: str,
        missing: tuple[str, ...],
        login_skipped: str | None = None,
        *,
        hint: str | None = None,
    ) -> None:
        self.base_url = base_url
        self.missing = missing
        self.login_skipped = login_skipped
        self.hint = hint
        super().__init__()

    def get_message(self) -> str:
        names = " and ".join(self.missing) or f"{API_KEY_ENV} and {SECRET_KEY_ENV}"
        msg = f"No {names} for {self.base_url}. Set {API_KEY_ENV} and {SECRET_KEY_ENV}, or run `futureagi-py login`."
        if self.hint:
            msg += f" {self.hint}"
        if self.login_skipped:
            msg += f" ({self.login_skipped})"
        return msg

    def get_error_code(self) -> str:
        return "MISSING_AUTH"


class MissingAuthError(CredentialsMissingError):
    """Raised when the client cannot obtain credentials.

    It lives here so the clients import it without ``fi.utils``. This distribution's
    ``fi/utils/errors.py`` re-exports it, so there ``from fi.utils.errors import MissingAuthError``
    is the same class. **That holds only while this distribution's ``fi/utils`` is the one on
    disk**: agent-learning-kit and ai-evaluation ship their own ``fi/utils/errors.py`` with their
    own ``MissingAuthError``, and with one of them installed over futureagi,
    ``except fi.utils.errors.MissingAuthError`` does not catch what the clients raise. Catch
    :class:`fi.errors.AuthError` (or :class:`CredentialsMissingError`) instead.
    """

    def __init__(
        self,
        fi_api_key: Optional[str],
        fi_secret_key: Optional[str],
        cause: Optional[Exception] = None,
        *,
        base_url: Optional[str] = None,
        login_skipped: Optional[str] = None,
    ) -> None:
        self.missing_api_key = fi_api_key is None
        self.missing_secret_key = fi_secret_key is None
        missing = tuple(
            name
            for name, gone in ((API_KEY_ENV, self.missing_api_key), (SECRET_KEY_ENV, self.missing_secret_key))
            if gone
        )
        super().__init__(base_url or "", missing, login_skipped)
        if cause is not None:
            self.__cause__ = cause

    def get_message(self) -> str:
        missing_list = []
        if self.missing_api_key:
            missing_list.append("'fi_api_key'")
        if self.missing_secret_key:
            missing_list.append("'fi_secret_key'")
        msg = (
            "FI Client could not obtain credentials. You can pass your fi_api_key and fi_secret_key "
            "directly to the FI Client, or you can set environment variables which will be read if the "
            "keys are not directly passed. "
            "To set the environment variables use the following variable names: \n"
            f" - {API_KEY_ENV} for the api key\n"
            f" - {SECRET_KEY_ENV} for the secret key\n"
            f"Missing: {', '.join(missing_list)}"
        )
        if self.login_skipped:
            msg += f" ({self.login_skipped})"
        return msg

    def get_error_code(self) -> str:
        return "MISSING_FI_CLIENT_AUTHENTICATION"

    def __repr__(self) -> str:
        return f"MissingAuthError(missing_api_key={self.missing_api_key}, missing_secret_key={self.missing_secret_key})"


@dataclass(frozen=True)
class Credentials:
    api_key: Optional[str] = field(repr=False)
    secret_key: Optional[str] = field(repr=False)
    base_url: str
    keys_source: str  # "argument" | "env" | "login" | "none"
    base_url_source: str  # "argument" | "env" | "login" | "default"
    login_skipped: Optional[str] = None  # why the saved login was not used, if it exists
    # the platform origin and its selectors; each value has its source
    platform_base_url: str = ""
    platform_base_url_source: str = "derived"  # "argument" | "env" | "login" | "derived"
    workspace_id: Optional[str] = None
    workspace_id_source: str = "none"  # "argument" | "env" | "login" | "none"
    organization_id: Optional[str] = None
    organization_id_source: str = "none"
    platform_token: Optional[str] = field(default=None, repr=False)
    platform_token_source: str = "none"  # "argument" | "env" | "none"

    @property
    def complete(self) -> bool:
        return bool(self.api_key) and bool(self.secret_key)

    def require(self) -> "Credentials":
        if not self.complete:
            missing = tuple(
                n for n, v in ((API_KEY_ENV, self.api_key), (SECRET_KEY_ENV, self.secret_key)) if not v
            )
            raise CredentialsMissingError(self.base_url, missing, self.login_skipped)
        return self

    def describe(self) -> str:
        """One header line, not a key value: ``http://host  (keys from env)``."""
        src = {"argument": "keys from arguments", "env": "keys from env", "login": "keys from saved login"}
        return f"{self.base_url}  ({src.get(self.keys_source, 'no keys')})"


def config_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "futureagi"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "futureagi"


def login_path() -> Path:
    override = os.environ.get(LOGIN_FILE_ENV)
    return Path(override) if override else config_dir() / "login.json"


def load_login(path: Path | None = None) -> Optional[dict]:
    path = path or login_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("base_url"):
        return None
    return data


def normalize_url(url: str) -> str:
    return url.strip().rstrip("/").lower()


def _pick(
    arg: Optional[str], env: Mapping[str, str], env_name: str, login: Optional[dict], key: str
) -> tuple[Optional[str], str]:
    if arg:
        return arg, "argument"
    if env.get(env_name):
        return env[env_name], "env"
    if login and login.get(key):
        return str(login[key]), "login"
    return None, "none"


def resolve(
    api_key: Optional[str] = None,
    secret_key: Optional[str] = None,
    base_url: Optional[str] = None,
    *,
    platform_base_url: Optional[str] = None,
    workspace_id: Optional[str] = None,
    organization_id: Optional[str] = None,
    platform_token: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
    login_file: Path | None = None,
) -> Credentials:
    """Resolve keys, base URL and the platform origin. It does not raise; call
    :meth:`Credentials.require` to insist."""
    env = os.environ if environ is None else environ
    login = load_login(login_file)
    keys = _resolve_keys(api_key, secret_key, base_url, env, login)
    # the login's platform values belong to the identity that saved them: only with its own keys
    # (keys_source "login" also means the login is bound to the base URL in use)
    bound = (
        login
        if login
        and keys.keys_source == "login"
        and normalize_url(str(login["base_url"])) == normalize_url(keys.base_url)
        else None
    )
    p_url, p_src = _pick(platform_base_url, env, PLATFORM_BASE_URL_ENV, bound, "platform_base_url")
    ws, ws_src = _pick(workspace_id, env, WORKSPACE_ID_ENV, bound, "workspace_id")
    org, org_src = _pick(organization_id, env, ORGANIZATION_ID_ENV, bound, "organization_id")
    token, token_src = _pick(platform_token, env, PLATFORM_TOKEN_ENV, None, "")
    return Credentials(
        keys.api_key,
        keys.secret_key,
        keys.base_url,
        keys.keys_source,
        keys.base_url_source,
        login_skipped=keys.login_skipped,
        platform_base_url=(p_url or "").rstrip("/"),
        platform_base_url_source=p_src if p_url else "derived",
        workspace_id=ws,
        workspace_id_source=ws_src,
        organization_id=org,
        organization_id_source=org_src,
        platform_token=token,
        platform_token_source=token_src,
    )


def _resolve_keys(
    api_key: Optional[str],
    secret_key: Optional[str],
    base_url: Optional[str],
    env: Mapping[str, str],
    login: Optional[dict],
) -> Credentials:
    """The key/base-URL resolution (arguments, env, then the bound saved login)."""
    if base_url:
        url, url_src = base_url, "argument"
    elif env.get(BASE_URL_ENV):
        url, url_src = env[BASE_URL_ENV], "env"
    elif login:
        url, url_src = str(login["base_url"]), "login"
    else:
        url, url_src = DEFAULT_BASE_URL, "default"
    url = url.rstrip("/")

    for given, src, pair in (
        (api_key or secret_key, "argument", (api_key, secret_key)),
        (env.get(API_KEY_ENV) or env.get(SECRET_KEY_ENV), "env", (env.get(API_KEY_ENV), env.get(SECRET_KEY_ENV))),
    ):
        if not given:
            continue
        note = None
        if url_src == "login":  # the login's server is used only with the login's own keys (S12)
            note = (
                f"keys from {'arguments' if src == 'argument' else 'the environment'} go to "
                f"{DEFAULT_BASE_URL}; the saved login's server {url} is used only with its own keys "
                f"(set {BASE_URL_ENV} to choose a server)"
            )
            url, url_src = DEFAULT_BASE_URL, "default"
        return Credentials(pair[0], pair[1], url, src, url_src, login_skipped=note)

    skipped = None
    if login:
        bound = str(login["base_url"])
        if url_src in ("argument", "env") and normalize_url(bound) != normalize_url(url):
            skipped = (
                f"the saved login is bound to {bound.rstrip('/')}; its keys are not sent to {url} "
                f"(base URL from {'FI_BASE_URL' if url_src == 'env' else 'base_url='})"
            )
        elif login.get("api_key") and login.get("secret_key"):
            return Credentials(login["api_key"], login["secret_key"], url, "login", url_src)
    return Credentials(None, None, url, "none", url_src, login_skipped=skipped)
