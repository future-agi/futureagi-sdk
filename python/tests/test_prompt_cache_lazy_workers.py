"""PromptCache starts background refresh workers lazily on first refresh."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

from fi.prompt.cache import PromptCache
from fi.prompt.types import MessageBase, PromptTemplate

PYTHON_SRC = Path(__file__).resolve().parents[1]


def _worker_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("PromptCacheWorker-") and t.is_alive()]


def test_importing_prompt_cache_spawns_zero_worker_threads() -> None:
    code = (
        "import threading; "
        "import fi.prompt.cache; "
        "workers = [t.name for t in threading.enumerate() if t.name.startswith('PromptCacheWorker-')]; "
        "assert workers == [], workers"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(PYTHON_SRC),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_prompt_cache_construction_and_shutdown_spawn_zero_workers() -> None:
    before = {t.ident for t in _worker_threads()}
    cache = PromptCache(ttl_sec=60, max_workers=2)
    try:
        assert cache._tm._workers == []
        after_init = {t.ident for t in _worker_threads()}
        assert after_init == before
    finally:
        cache._tm._shutdown()
    assert cache._tm._workers == []
    assert {t.ident for t in _worker_threads()} == before


def test_max_workers_zero_never_spawns_and_returns_false() -> None:
    cache = PromptCache(ttl_sec=60, max_workers=0)
    called = False

    def fetch() -> PromptTemplate:
        nonlocal called
        called = True
        return PromptTemplate(name="t", messages=[MessageBase(role="user", content="hi")])

    try:
        assert cache.refresh_async("t", fetch) is False
        assert cache._tm._workers == []
        assert called is False
    finally:
        cache._tm._shutdown()


def test_refresh_async_starts_workers_lazily_and_stops_accepting_after_shutdown() -> None:
    cache = PromptCache(ttl_sec=60, max_workers=1)
    done = threading.Event()
    tpl = PromptTemplate(name="lazy-tpl", messages=[MessageBase(role="user", content="v2")])

    def fetch() -> PromptTemplate:
        done.set()
        return tpl

    try:
        assert cache._tm._workers == []
        assert cache.refresh_async("lazy-tpl", fetch) is True
        assert done.wait(timeout=5.0)
        assert len(cache._tm._workers) == 1
        assert cache._tm._workers[0].is_alive()
    finally:
        cache._tm._shutdown()

    assert not any(w.is_alive() for w in cache._tm._workers)
    assert cache.refresh_async("lazy-tpl-after-shutdown", fetch) is False


def test_lazy_workers_preserve_scoped_invalidation() -> None:
    cache = PromptCache(ttl_sec=60, max_workers=1)
    tpl_a = PromptTemplate(name="shared", messages=[MessageBase(role="user", content="a")])
    tpl_b = PromptTemplate(name="shared", messages=[MessageBase(role="user", content="b")])
    key_a = json.dumps(["prompt-template", "shared", "label:production", "scopeA"])
    key_b = json.dumps(["prompt-template", "shared", "label:production", "scopeB"])
    cache.set(key_a, tpl_a)
    cache.set(key_b, tpl_b)
    cache.invalidate_scoped_template("shared", scope=["scopeA"])
    assert cache.get(key_a) is None
    assert cache.get(key_b) is not None
    assert cache._tm._workers == []


def test_shutdown_wakes_idle_workers_promptly_without_waiting_for_queue_timeout() -> None:
    cache = PromptCache(ttl_sec=60, max_workers=2)
    done = threading.Event()
    tpl = PromptTemplate(name="wake-tpl", messages=[MessageBase(role="user", content="ok")])

    def fetch() -> PromptTemplate:
        done.set()
        return tpl

    assert cache.refresh_async("wake-tpl", fetch) is True
    assert done.wait(timeout=5.0)
    assert len(cache._tm._workers) == 2

    start = time.monotonic()
    cache._tm._shutdown()
    elapsed = time.monotonic() - start

    assert not any(w.is_alive() for w in cache._tm._workers)
    assert elapsed < 0.5, f"shutdown waited too long ({elapsed:.3f}s)"
