from __future__ import annotations

import atexit
import json
import logging
import threading
import time
from queue import Empty, Queue
from typing import Callable, Dict, Optional, Tuple

# We deliberately import via string to avoid circular import at runtime
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from fi.prompt.types import PromptTemplate


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DEFAULT_TTL_SEC = 60 * 5  # 5 minutes
MAX_TTL_SEC = 60 * 60 * 24  # one day: the largest ttl_sec Prompt.get_template_by_name accepts
DEFAULT_REFRESH_WORKERS = 2

logger = logging.getLogger("fi.prompt.cache")


# ---------------------------------------------------------------------------
# Internal data structures
# ---------------------------------------------------------------------------


class _CacheItem:
    """A wrapper around the cached PromptTemplate with expiry metadata.

    ``generation`` orders the stores of one cache: an item stored later has a larger one."""

    __slots__ = ("value", "expiry", "ttl_sec", "generation")

    def __init__(self, value: "PromptTemplate", ttl_sec: int, generation: int = 0):
        self.value: "PromptTemplate" = value
        self.expiry: float = time.time() + ttl_sec
        self.ttl_sec: float = max(ttl_sec, 0)
        self.generation: int = generation

    def is_stale(self) -> bool:
        return time.time() >= self.expiry

    def within_stale_window(self) -> bool:
        """Whether the value has been expired for less than its own TTL (or has not expired)."""
        return time.time() < self.expiry + self.ttl_sec


# ---------------------------------------------------------------------------
# Background refresh infra (Queue + workers)
# ---------------------------------------------------------------------------


_STOP_SENTINEL: object = object()


class _RefreshWorker(threading.Thread):
    """Continuously processes refresh callables from the shared queue."""

    def __init__(self, q: "Queue[object]", identifier: int):
        super().__init__(daemon=True, name=f"PromptCacheWorker-{identifier}")
        self._queue = q
        self._running = True

    def run(self) -> None:  # noqa: D401 – imperative mood fine
        while self._running:
            try:
                task = self._queue.get(timeout=1)
            except Empty:
                continue  # check _running flag again

            if task is _STOP_SENTINEL:
                self._queue.task_done()
                break

            try:
                if callable(task):
                    task()
            except Exception as exc:  # pragma: no cover – log + continue
                logger.warning("Prompt cache refresh task failed: %s", exc, exc_info=True)
            finally:
                self._queue.task_done()

    def stop(self) -> None:
        self._running = False


class _TaskManager:
    """Manages background refresh workers and graceful shutdown."""

    def __init__(self, num_workers: int):
        self._num_workers = max(int(num_workers), 0)
        self._queue: "Queue[object]" = Queue()
        self._workers: list[_RefreshWorker] = []
        self._start_lock = threading.Lock()
        self._started = False
        self._stopped = False

    # Public API -----------------------------------------------------------

    def ensure_started(self) -> bool:
        if self._num_workers <= 0 or self._stopped:
            return False
        if not self._started:
            with self._start_lock:
                if self._stopped:
                    return False
                if not self._started:
                    for i in range(self._num_workers):
                        worker = _RefreshWorker(self._queue, i)
                        worker.start()
                        self._workers.append(worker)
                    atexit.register(self._shutdown)
                    self._started = True
        return any(worker.is_alive() for worker in self._workers)

    def submit(self, task: Callable[[], None]):
        if self.ensure_started():
            self._queue.put(task)

    # Private --------------------------------------------------------------

    def _shutdown(self):
        with self._start_lock:
            self._stopped = True
            workers = list(self._workers)
        if not workers:
            return
        logger.debug("Shutting down PromptCache workers …")
        for w in workers:
            w.stop()
        # Drain pending work before waking idle workers so they exit immediately
        # rather than waiting for Queue.get(timeout=1) to expire.
        while True:
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except Empty:
                break
        for _ in workers:
            self._queue.put(_STOP_SENTINEL)
        for w in workers:
            w.join(timeout=2.0)
        logger.debug("PromptCache workers shut down.")


# ---------------------------------------------------------------------------
# Public cache API
# ---------------------------------------------------------------------------


class PromptCache:
    """Thread-safe, stale-while-revalidate cache for `PromptTemplate` objects.

    The cache stores the objects it is given and returns those same objects; it makes no copies. A caller that
    hands a cached template out, or stores one it also hands out, copies it first (``Prompt.get_template_by_name``
    returns deep copies of cached templates and stores a deep copy of each template it fetches), so that a change
    to a template one caller holds does not reach the cache or another caller."""

    def __init__(self, ttl_sec: int = DEFAULT_TTL_SEC, max_workers: int = DEFAULT_REFRESH_WORKERS):
        self._ttl_sec = ttl_sec
        self._store: Dict[str, _CacheItem] = {}
        self._lock = threading.Lock()  # protects _store mutations
        self._refreshing_keys: set[str] = set()
        # For each key with a refresh in flight, how many times it was discarded or invalidated since that refresh
        # started; the refresh stores its result only when there were none. Entries are dropped when it ends.
        self._discards: Dict[str, int] = {}
        # The generation of the latest store; each store, by a caller or a refresh, takes the next one.
        self._generation = 0
        self._tm = _TaskManager(max_workers)

    # ------------------------------- helpers ----------------------------

    @staticmethod
    def make_key(name: str, *, version: Optional[str] = None, label: Optional[str] = None) -> str:
        """Create deterministic cache key."""
        parts = [name]
        if version is not None:
            parts.append(f"v:{version}")
        elif label is not None:
            parts.append(f"label:{label}")
        return "|".join(parts)

    # ------------------------------- CRUD ------------------------------

    def get(self, key: str) -> Optional["PromptTemplate"]:
        with self._lock:
            item = self._store.get(key)
            if item is None or item.is_stale():
                return None
        return item.value.model_copy(deep=True)

    def get_stale(self, key: str) -> Optional["PromptTemplate"]:
        """Return an editable copy even if stale (used for fallback)."""
        with self._lock:
            item = self._store.get(key)
        return item.value.model_copy(deep=True) if item else None

    def set(self, key: str, template: "PromptTemplate", ttl_sec: Optional[int] = None):
        if ttl_sec is None:
            ttl_sec = self._ttl_sec
        snapshot = template.model_copy(deep=True)
        with self._lock:
            self._put(key, snapshot, ttl_sec)

    def _put(self, key: str, template: "PromptTemplate", ttl_sec: int) -> None:
        # Called with self._lock held.
        self._generation += 1
        self._store[key] = _CacheItem(template.model_copy(deep=True), ttl_sec, self._generation)

    def discard(self, key: str) -> None:
        """Remove exactly ``key``, if cached. A refresh of ``key`` already in flight then stores nothing."""
        with self._lock:
            self._store.pop(key, None)
            self._count_discard(key)

    def invalidate(self, key_prefix: str):
        with self._lock:
            to_delete = [k for k in self._store if k.startswith(key_prefix)]
            for k in to_delete:
                del self._store[k]
            for k in self._refreshing_keys:
                if k.startswith(key_prefix):
                    self._count_discard(k)

    @staticmethod
    def _matches_scoped_key(key: str, name: str, scope: list[str]) -> bool:
        try:
            parsed = json.loads(key)
        except (TypeError, ValueError):
            return False
        return (
            isinstance(parsed, list)
            and len(parsed) >= len(scope) + 2
            and parsed[0] == "prompt-template"
            and parsed[1] == name
            and parsed[-len(scope):] == scope
        )

    def invalidate_template(self, name: str):
        """Remove one template's exact key and version/label selector keys."""
        selector_prefixes = (f"{name}|v:", f"{name}|label:")
        with self._lock:
            # Valid template names can contain selector syntax, so keys alone
            # cannot distinguish a selector from a different template's name.
            to_delete = [
                key for key, item in self._store.items()
                if item.value.name == name
                and (key == name or key.startswith(selector_prefixes))
            ]
            for key in to_delete:
                del self._store[key]
            for key in self._refreshing_keys:
                if key == name or key.startswith(selector_prefixes):
                    self._count_discard(key)

    def invalidate_scoped_template(self, name: str, *, scope: list[str]):
        """Evict this identity's selectors, leaving other authenticated scopes intact."""
        with self._lock:
            to_delete = [
                key for key in self._store
                if self._matches_scoped_key(key, name, scope)
            ]
            for key in to_delete:
                del self._store[key]
            for key in self._refreshing_keys:
                if self._matches_scoped_key(key, name, scope):
                    self._count_discard(key)
        # Retain cleanup for direct legacy cache users. Public fetches never
        # consume these identity-free entries, and this cannot match scoped keys.
        self.invalidate_template(name)

    def _count_discard(self, key: str) -> None:
        # Called with self._lock held.
        if key in self._refreshing_keys:
            self._discards[key] = self._discards.get(key, 0) + 1

    # -------------------------- refresh management ---------------------

    def get_stale_in_window(self, key: str) -> Tuple[Optional["PromptTemplate"], bool]:
        """Return the cached value even if stale (``None`` when ``key`` is not cached), and whether it has been
        expired for less than its own TTL, so that it may still be served while it is fetched again."""
        with self._lock:
            item = self._store.get(key)
            if item is None:
                return None, False
            return item.value, item.within_stale_window()

    def refresh_async(
        self,
        key: str,
        fetch_fn: Callable[[], Optional["PromptTemplate"]],
        *,
        ttl_sec: Optional[int] = None,
    ) -> bool:
        """Schedule a refresh if one is not already in-flight.

        A worker calls ``fetch_fn`` and stores what it returns under ``key`` for ``ttl_sec`` seconds (the cache's
        TTL when ``None``). When ``fetch_fn`` returns ``None`` nothing is stored; when it raises, the worker logs
        the error and the cache keeps whatever ``fetch_fn`` left under ``key``. When ``key`` is discarded or
        invalidated after the refresh was scheduled (for example because another call learnt that the template is
        gone), what ``fetch_fn`` returns is not stored either. Nor is it when another value was stored under ``key``
        after the refresh was scheduled: the refresh then leaves that value in place.

        Returns ``False``, scheduling nothing, when no worker thread of this cache is running (it was built with
        no workers, or this process was forked from the one that started them); else ``True``.
        """
        if not self._tm.ensure_started():
            return False
        with self._lock:
            if key in self._refreshing_keys:
                return True
            self._refreshing_keys.add(key)
            self._discards.pop(key, None)
            # Taken with the key marked as refreshing, so any store after this point has a larger generation.
            started = self._generation

        def _task():
            try:
                tpl = fetch_fn()
                item_ttl = self._ttl_sec if ttl_sec is None else ttl_sec
                # Checked and stored under one lock, so a discard or a store cannot land between the two.
                with self._lock:
                    current = self._store.get(key)
                    stored_since = current is not None and current.generation > started
                    if tpl is not None and not self._discards.get(key) and not stored_since:
                        self._put(key, tpl, item_ttl)
            finally:
                with self._lock:
                    self._refreshing_keys.discard(key)
                    self._discards.pop(key, None)

        self._tm.submit(_task)
        return True


# Global singleton --------------------------------------------------------

prompt_cache = PromptCache() 