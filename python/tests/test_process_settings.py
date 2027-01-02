"""The package leaves the settings of the process alone: other code in the program reads the same environment, proxies,
warnings filters and log settings with it as without it."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading

import pytest
from fi.api.auth import HttpClient
from fi.datasets import Dataset
from fi.kb import KnowledgeBase
from fi.prompt import Prompt
from fi.utils._http_guard import requests_direct_proxies
from requests_futures.sessions import FuturesSession
from tests.test_keyed_request_paths import KEYED, ok, send, sites  # noqa: F401
from tests.test_plain_http_key_guards import KEY, SECRET, _attempt, net  # noqa: F401

KEYS = {"fi_api_key": KEY, "fi_secret_key": SECRET}
KB = b'{"status": true, "result": {"kb_id": "00000000-0000-4000-8000-000000000003", "kb_name": "docs", "file_ids": []}}'


@pytest.fixture
def behind_a_proxy(monkeypatch, net):  # noqa: F811
    """A program whose environment names a proxy for every scheme."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{net.proxy.port}")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    return net


@pytest.fixture
def writes(monkeypatch, behind_a_proxy) -> list[str]:
    """The names of the environment variables that are set or removed from here on."""
    seen: list[str] = []
    environ = type(os.environ)
    for method in ("__setitem__", "__delitem__"):
        original = getattr(environ, method)

        def recorded(self, name, *value, original=original):
            if name != "PYTEST_CURRENT_TEST":
                seen.append(name)
            return original(self, name, *value)

        monkeypatch.setattr(environ, method, recorded)
    return seen


CALLS = {
    "http-client": lambda base: send(HttpClient(base_url=base, default_headers=KEYED), f"{base}/v1/ping"),
    "http-client-redirected": lambda base: send(HttpClient(base_url=base, default_headers=KEYED), f"{base}/hop"),
    "dataset": lambda base: Dataset.get_dataset_config("d", fi_base_url=base, **KEYS),
    "prompt": lambda base: Prompt.list_templates(fi_base_url=base, **KEYS),
    "knowledge-base": lambda base: KnowledgeBase(fi_base_url=base, **KEYS).create_kb("docs"),
}


def _route(method: str, path: str):
    if path == "/hop":
        return 302, {"Location": "/v1/ping"}, b""
    return ok(KB if method == "POST" else b'{"status": true, "result": {"datasets": []}}')


@pytest.mark.parametrize("call", CALLS)
def test_a_call_sets_no_environment_variable_and_uses_no_proxy(sites, behind_a_proxy, writes, call) -> None:  # noqa: F811
    site = sites(_route)
    _attempt(lambda: CALLS[call](site.base))
    assert site.requests
    assert writes == []
    assert behind_a_proxy.proxy.connections == 0


def test_calls_on_many_threads_leave_the_environment_as_it_was(sites, behind_a_proxy) -> None:  # noqa: F811
    site = sites(_route)
    before = dict(os.environ)
    interval = sys.getswitchinterval()
    seen: set[str | None] = set()
    errors: list[Exception] = []

    def work() -> None:
        client = HttpClient(base_url=site.base, default_headers=KEYED)
        for _ in range(15):
            try:
                send(client, f"{site.base}/v1/ping")
            except Exception as exc:
                errors.append(exc)
            seen.add(os.environ.get("no_proxy"))

    threads = [threading.Thread(target=work) for _ in range(8)]
    sys.setswitchinterval(1e-6)  # threads switch as often as they can
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(interval)
    after = dict(os.environ)
    for name in after.keys() - before.keys():
        del os.environ[name]  # for the tests that follow
    assert errors == []
    assert (after, seen) == (before, {None})


@pytest.mark.parametrize("own_proxy", [False, True], ids=["environment", "session"])
def test_a_redirect_to_https_uses_the_proxy_of_the_session_only(sites, behind_a_proxy, own_proxy) -> None:  # noqa: F811
    """As before: past a proxy of the environment, and through one that the caller's session names."""
    target = behind_a_proxy.target
    site = sites(lambda method, path: (307, {"Location": f"https://localhost:{target.port}/x"}, b""))
    session = FuturesSession()
    if own_proxy:
        session.proxies = {"https": f"http://127.0.0.1:{behind_a_proxy.proxy.port}"}
    _attempt(lambda: send(HttpClient(base_url=site.base, default_headers=KEYED, session=session), f"{site.base}/x"))
    assert (target.connections > 0, behind_a_proxy.proxy.connections > 0) == (not own_proxy, own_proxy)


def test_the_proxies_of_a_direct_call_hold_only_empty_entries() -> None:
    proxies = requests_direct_proxies("http://localhost:8000/x")
    assert set(proxies) == {"http", "https", "all", "http://localhost", "all://localhost"}
    assert set(proxies.values()) == {""}


def test_importing_the_package_changes_no_setting_of_the_process() -> None:
    program = """
        import importlib, logging, os, pkgutil, signal, socket, sys, warnings
        # What the package depends on. (Before Python 3.11, anyio brings a backport that sets sys.excepthook.)
        import anyio, httpx, pandas, pydantic, requests, requests_futures.sessions, tqdm

        def settings():
            umask = os.umask(0)
            os.umask(umask)
            return {
                "environment": dict(os.environ),
                "warnings filters": list(warnings.filters),
                "logging": (list(logging.root.handlers), logging.root.level, logging.root.manager.disable, logging.getLoggerClass()),
                "socket": (socket.getdefaulttimeout(), socket.socket, socket.getaddrinfo),
                "signals": [signal.getsignal(each) for each in signal.valid_signals()],
                "path": list(sys.path),
                "files": (os.getcwd(), umask),
                "hooks": (sys.excepthook, sys.stdout, sys.stderr, warnings.showwarning),
                "http": (requests.Session.send, requests.Session.request, httpx.Client.send, httpx.AsyncClient.send),
            }

        before = settings()
        import fi
        count = 0
        for module in pkgutil.walk_packages(fi.__path__, "fi."):
            if not module.name.endswith("__main__"):
                try:
                    importlib.import_module(module.name)
                    count += 1
                except ImportError:
                    pass  # needs an optional package
        after = settings()
        assert count > 100, count
        print([name for name in before if before[name] != after[name]])
    """
    done = subprocess.run([sys.executable, "-c", textwrap.dedent(program)], capture_output=True, text=True, timeout=120)
    assert (done.stdout.strip(), done.returncode) == ("[]", 0), done.stderr[-2000:]
