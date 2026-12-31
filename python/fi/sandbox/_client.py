"""Sync and async Sandbox clients built on the shared `fi.platform` transport.

Target service & credentials:
    Targets the Future AGI platform (`FI_BASE_URL`) using workspace credentials
    (`FI_API_KEY` and `FI_SECRET_KEY`). Distinct from Omega local or server
    runtime workflows. Without `client=`, the address and the credentials are those
    of `FutureAGIClient()`.
"""

from __future__ import annotations

import inspect
import warnings
from contextlib import contextmanager
from typing import (
    Any,
    Awaitable,
    Callable,
    ContextManager,
    Dict,
    Generator,
    Generic,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    TypeVar,
    Union,
)
from urllib.parse import quote

from fi.platform import APIConnectionError, APIError, AsyncClient, Client, NotFoundError, RequestOptions

from ._exec import ExecResult, exec_options, read_exec_answer


def _build_create_payload(
    *,
    template: Optional[str] = None,
    image: Optional[str] = None,
    size: Optional[str] = None,
    cpu: Optional[int] = None,
    memory_mb: Optional[int] = None,
    memory_gb: Optional[float] = None,
    name: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    metadata: Optional[Mapping[str, Any]] = None,
    raw_body: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    body: Dict[str, Any] = dict(raw_body) if raw_body is not None else {}
    if template is not None:
        body["template"] = template
    if image is not None:
        body["image"] = image
    if size is not None:
        body["size"] = size
    if name is not None:
        body["name"] = name
    if env is not None:
        body["envs"] = dict(env)
    if metadata is not None:
        body["metadata"] = dict(metadata)
    limits: Dict[str, Any] = {}
    if cpu is not None:
        limits["cpus"] = cpu
    if memory_mb is not None:
        limits["memoryMb"] = int(memory_mb)
    elif memory_gb is not None:
        limits["memoryMb"] = int(round(float(memory_gb) * 1024))
    if limits:
        body["limits"] = limits
    return body


def _unwrap_sandbox_record(payload: Any, fallback_id: str = "") -> Dict[str, Any]:
    if isinstance(payload, Mapping) and isinstance(payload.get("sandbox"), Mapping):
        return dict(payload["sandbox"])
    if isinstance(payload, Mapping):
        return dict(payload)
    return {"id": fallback_id} if fallback_id else {}


class SandboxError(RuntimeError):
    """Base error raised by Sandbox client operations. When `fork` fails after it made some copies, `copies` holds
    them: they keep running. A pickled error has no `copies`; its text names them."""

    copies: Sequence[Any] = ()

    def __reduce__(self) -> tuple:
        # A copy holds its client with open connections, which cannot be pickled.
        return type(self), self.args, {**self.__dict__, "copies": ()}


class SandboxNotFoundError(SandboxError):
    """The addressed sandbox or snapshot was not found."""


class SandboxHibernatedError(SandboxError):
    """The sandbox is hibernated and must be resumed first."""


class SandboxConnectionError(SandboxError):
    """Transport or network failure communicating with the sandbox API."""


class _CommandError(SandboxError):
    """A command whose end is not known. It holds what arrived before: ``exec_id``, ``stdout`` and ``stderr``."""

    def __init__(self, message: str, result: ExecResult = ExecResult()) -> None:
        super().__init__(message)
        self.exec_id = result.exec_id
        self.stdout = result.stdout
        self.stderr = result.stderr


class CommandIncompleteError(_CommandError):
    """The answer ended without the command's exit status: it may or may not have run to its end."""


class CommandFailedError(_CommandError):
    """The service failed after the command started. A command that ends with a non-zero exit code does not raise."""


CommandResult = ExecResult


def _command_result(payload: Any, sandbox_id: str, secrets: Sequence[str]) -> ExecResult:
    answer = read_exec_answer(payload)
    if answer.ended:
        return answer.result
    target = _scrub_secret_text(f"sandbox {sandbox_id}", secrets)
    if answer.failure is not None:
        reason = _scrub_secret_text(answer.failure, secrets)
        raise CommandFailedError(f"{target}: the service failed while the command ran: {reason}", answer.result)
    if not answer.started:
        raise SandboxError(f"{target}: the server did not answer with the output of a command. Check the base URL.")
    raise CommandIncompleteError(
        f"{target}: the answer ended before the exit status, so the command may not have run to its end", answer.result
    )


class _SandboxCommands:
    """Command execution helper attached to `Sandbox.commands`."""

    def __init__(self, sandbox: "Sandbox") -> None:
        self._sandbox = sandbox

    def run(
        self,
        command: str,
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout_seconds: Optional[float] = None,
        options: Optional[RequestOptions] = None,
    ) -> ExecResult:
        return self._sandbox.exec(
            command,
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
            options=options,
        )


class _AsyncSandboxCommands:
    """Async command execution helper attached to `AsyncSandbox.commands`."""

    def __init__(self, sandbox: "AsyncSandbox") -> None:
        self._sandbox = sandbox

    async def run(
        self,
        command: str,
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout_seconds: Optional[float] = None,
        options: Optional[RequestOptions] = None,
    ) -> ExecResult:
        return await self._sandbox.exec(
            command,
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
            options=options,
        )


def _scrub_secret_text(text: str, secrets: Sequence[str]) -> str:
    out = text
    for secret in secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[REDACTED]")
    return out


def _client_secrets(client: Any) -> List[str]:
    cfg = getattr(getattr(client, "_transport", None), "config", None)
    vals: List[str] = []
    if cfg is not None:
        for attr in ("api_key", "secret_key"):
            v = getattr(cfg, attr, None)
            if isinstance(v, str) and v:
                vals.append(v)
    return vals


def _extract_templates(settings_payload: Mapping[str, Any]) -> Dict[str, List[Any]]:
    caps = settings_payload.get("caps")
    source = caps if isinstance(caps, Mapping) else settings_payload
    return {
        "templates": list(source.get("templates") or []),
        "sizes": list(source.get("sizes") or []),
    }


def _normalize_activity_page(payload: Any, limit: Optional[int] = None) -> Dict[str, Any]:
    if not isinstance(payload, Mapping):
        return {"activity": [], "cursor": None}
    raw_entries = payload.get("activity")
    if raw_entries is None:
        raw_entries = payload.get("items") or payload.get("entries") or []
    entries = [dict(e) if isinstance(e, Mapping) else {"message": str(e)} for e in raw_entries]

    # Sort chronologically when timestamps exist while preserving relative order for ties.
    def _sort_key(item: tuple[int, Dict[str, Any]]) -> tuple[int, str, int]:
        idx, entry = item
        ts = entry.get("timestamp") or entry.get("at") or entry.get("created_at")
        if isinstance(ts, str) and ts:
            return (0, ts, idx)
        return (1, "", idx)

    if any(isinstance(e.get("timestamp") or e.get("at") or e.get("created_at"), str) for e in entries):
        entries = [e for _, e in sorted(enumerate(entries), key=_sort_key)]
    if limit:
        entries = entries[-limit:]  # the newest: a server may send more than it was asked for

    cursor = payload.get("cursor")
    if cursor is None:
        cursor = payload.get("next_cursor")
    return {"activity": entries, "cursor": cursor}


def _validate_count(count: int) -> int:
    if isinstance(count, bool) or not isinstance(count, int) or count < 1 or count > 10:
        raise ValueError("count must be an integer between 1 and 10")
    return count


def _is_hibernated(exc: APIError) -> bool:
    """Whether a refusal is about a hibernated sandbox. The text of others, such as a full workspace, can name
    hibernation too, so the state in the answer decides when there is one."""
    if exc.status_code != 409:
        return False
    body = exc.body if isinstance(exc.body, Mapping) else {}
    refusal = body["error"] if isinstance(body.get("error"), Mapping) else body
    detail = refusal.get("detail")
    if isinstance(detail, Mapping) and detail.get("state"):
        return detail["state"] == "hibernated"
    return "is hibernated" in str(exc).lower()


def _map_api_error(exc: Union[APIError, APIConnectionError], target: str, secrets: Sequence[str]) -> SandboxError:
    reason = str(exc)
    if isinstance(exc, APIConnectionError) and not exc.custom_message:
        # httpx raises the time limits of its async client without a text; the name tells, such as ReadTimeout.
        reason = type(exc.__cause__ or exc).__name__
    text = f"{_scrub_secret_text(target, secrets)}: {_scrub_secret_text(reason, secrets)}"
    if isinstance(exc, APIConnectionError):
        return SandboxConnectionError(text)
    if isinstance(exc, NotFoundError) or exc.status_code == 404:
        return SandboxNotFoundError(text)
    return SandboxHibernatedError(text) if _is_hibernated(exc) else SandboxError(text)


@contextmanager
def _sandbox_errors(target: str, client: Any) -> Iterator[None]:
    """Raise an error of the platform client as a `SandboxError` that names `target`."""
    try:
        yield
    except (APIError, APIConnectionError) as exc:
        raise _map_api_error(exc, target, _client_secrets(client)) from exc


@contextmanager
def _delete_after(error: Optional[BaseException], sandbox_id: str) -> Iterator[None]:
    """For the delete at the end of a `with` block: when it fails, the block's own `error` stays the one raised."""
    try:
        yield
    except SandboxError as failed:
        if error is None:
            raise
        warnings.warn(f"sandbox {sandbox_id} may still be running, its delete failed: {failed}", RuntimeWarning, stacklevel=4)


def _with_copies(error: SandboxError, copies: Sequence[Any], count: int) -> SandboxError:
    ids = ", ".join(copy.id for copy in copies)
    named = type(error)(f"{error} (made before: {len(copies)} of {count} copies, still running: {ids})")
    named.copies = tuple(copies)
    return named


def _default_client() -> Any:
    from fi.futureagi_client import FutureAGIClient

    return FutureAGIClient().sandboxes._api._client


def _default_async_client() -> Any:
    from fi.futureagi_async_client import AsyncFutureAGIClient

    return AsyncFutureAGIClient().sandboxes._api._client


class Sandboxes:
    """Low-level sync resource client for `/workspace/sandboxes` endpoints."""

    def __init__(self, client: Optional[Client] = None) -> None:
        self._owns_client = client is None
        self._client = client or _default_client()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _raw(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Any:
        return self._client._transport.raw(
            method, path, query=query, body=body, unwrap=None, options=options
        )

    def list(
        self,
        *,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        query: Dict[str, Any] = {}
        if limit is not None:
            query["limit"] = limit
        if cursor is not None:
            query["cursor"] = cursor
        res = self._raw("GET", "/workspace/sandboxes", query=query or None, options=options)
        return dict(res) if isinstance(res, Mapping) else {"sandboxes": []}

    def get(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = self._raw("GET", f"/workspace/sandboxes/{quote(sandbox_id, safe='')}", options=options)
        return _unwrap_sandbox_record(res, fallback_id=sandbox_id)

    def create(
        self,
        *,
        template: Optional[str] = None,
        image: Optional[str] = None,
        size: Optional[str] = None,
        cpu: Optional[int] = None,
        memory_mb: Optional[int] = None,
        memory_gb: Optional[float] = None,
        name: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        body: Optional[Mapping[str, Any]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Create a sandbox. Without a template or an image it gets the server's default template: `templates()` lists
        what the server has. `cpu` with `memory_mb` or `memory_gb` is an alternative to `size`, and `env` holds
        variables that every command gets."""
        payload = _build_create_payload(
            template=template,
            image=image,
            size=size,
            cpu=cpu,
            memory_mb=memory_mb,
            memory_gb=memory_gb,
            name=name,
            env=env,
            metadata=metadata,
            raw_body=body,
        )
        res = self._raw("POST", "/workspace/sandboxes", body=payload, options=options)
        return _unwrap_sandbox_record(res)

    def exec(
        self,
        sandbox_id: str,
        command: str,
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout_seconds: Optional[float] = None,
        options: Optional[RequestOptions] = None,
    ) -> ExecResult:
        body: Dict[str, Any] = {"command": command}
        if cwd is not None:
            body["cwd"] = cwd
        if env is not None:
            body["env"] = dict(env)
        if timeout_seconds is not None:
            body["timeoutSeconds"] = timeout_seconds
        res = self._client._transport.raw(
            "POST",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/exec",
            body=body,
            unwrap=None,
            decode="auto",
            options=exec_options(self._client, options, timeout_seconds),
        )
        return _command_result(res, sandbox_id, _client_secrets(self._client))

    def delete(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = self._raw("DELETE", f"/workspace/sandboxes/{quote(sandbox_id, safe='')}", options=options)
        return _unwrap_sandbox_record(res) or {"id": sandbox_id, "deleted": True}

    def activity(
        self,
        sandbox_id: str,
        *,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        query: Dict[str, Any] = {}
        if cursor is not None:
            query["cursor"] = cursor
        if limit is not None:
            query["limit"] = limit
        res = self._raw(
            "GET",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/activity",
            query=query or None,
            options=options,
        )
        return _normalize_activity_page(res, limit)

    def snapshots_create(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = self._raw(
            "POST",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/snapshots",
            body={},
            options=options,
        )
        if isinstance(res, Mapping) and isinstance(res.get("snapshot"), Mapping):
            return dict(res["snapshot"])
        return dict(res) if isinstance(res, Mapping) else {}

    def snapshots_list(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> List[Dict[str, Any]]:
        res = self._raw("GET", f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/snapshots", options=options)
        if isinstance(res, Mapping) and isinstance(res.get("snapshots"), list):
            return [dict(s) for s in res["snapshots"] if isinstance(s, Mapping)]
        return []

    def snapshots_restore(
        self,
        sandbox_id: str,
        snapshot_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = self._raw(
            "POST",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/snapshots/{quote(snapshot_id, safe='')}/restore",
            body={},
            options=options,
        )
        if isinstance(res, Mapping) and isinstance(res.get("sandbox"), Mapping):
            return dict(res["sandbox"])
        return dict(res) if isinstance(res, Mapping) else {}

    def hibernate(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = self._raw(
            "POST",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/hibernate",
            body={},
            options=options,
        )
        return _unwrap_sandbox_record(res) or {"id": sandbox_id, "state": "hibernated"}

    def pause(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        """Alias for `hibernate`: stop a sandbox and keep its files."""
        return self.hibernate(sandbox_id, options=options)

    def resume(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = self._raw(
            "POST",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/resume",
            body={},
            options=options,
        )
        return _unwrap_sandbox_record(res) or {"id": sandbox_id, "state": "active"}

    def network_policy_get(
        self, sandbox_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        res = self._raw(
            "GET",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/network-policy",
            options=options,
        )
        return dict(res) if isinstance(res, Mapping) else {"result": res}

    def network_policy_set(
        self,
        sandbox_id: str,
        *,
        mode: Optional[str] = None,
        allow_domains: Optional[Sequence[str]] = None,
        deny_domains: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = dict(extra)
        if mode is not None:
            body["mode"] = mode
        if allow_domains is not None:
            body["allow_domains"] = [allow_domains] if isinstance(allow_domains, str) else list(allow_domains)
        if deny_domains is not None:
            body["deny_domains"] = [deny_domains] if isinstance(deny_domains, str) else list(deny_domains)
        res = self._raw(
            "PUT",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/network-policy",
            body=body,
            options=options,
        )
        return dict(res) if isinstance(res, Mapping) else {"result": res}

    def settings(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = self._raw("GET", "/workspace/sandboxes/settings", options=options)
        return dict(res) if isinstance(res, Mapping) else {}

    def templates(self, *, options: Optional[RequestOptions] = None) -> Dict[str, List[Any]]:
        """List the workspace's templates and sizes."""
        return _extract_templates(self.settings(options=options))


class Sandbox:
    """High-level sync handle for a single sandbox."""

    def __init__(
        self,
        sandbox_id: str,
        sandboxes: Sandboxes,
        info: Optional[Dict[str, Any]] = None,
        *,
        _owns_sandboxes: bool = False,
        _delete_on_exit: bool = False,
    ) -> None:
        self.id = sandbox_id
        self._sandboxes = sandboxes
        self.info: Dict[str, Any] = dict(info) if info else {"id": sandbox_id}
        self._owns_sandboxes = _owns_sandboxes
        self._delete_on_exit = _delete_on_exit

    @classmethod
    def create(
        cls,
        *,
        template: Optional[str] = None,
        image: Optional[str] = None,
        size: Optional[str] = None,
        cpu: Optional[int] = None,
        memory_mb: Optional[int] = None,
        memory_gb: Optional[float] = None,
        name: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        client: Optional[Client] = None,
        auto_delete: bool = True,
        options: Optional[RequestOptions] = None,
    ) -> "Sandbox":
        api = Sandboxes(client)
        try:
            with _sandbox_errors("sandbox create", api._client):
                record = api.create(
                    template=template,
                    image=image,
                    size=size,
                    cpu=cpu,
                    memory_mb=memory_mb,
                    memory_gb=memory_gb,
                    name=name,
                    env=env,
                    metadata=metadata,
                    options=options,
                )
        except SandboxError:
            api.close()
            raise
        sb_id = str(record.get("id") or record.get("sandbox_id") or "")
        if not sb_id:
            api.close()
            raise SandboxError("sandbox create returned no id")
        return cls(sb_id, api, info=record, _owns_sandboxes=True, _delete_on_exit=auto_delete)

    @classmethod
    def connect(
        cls,
        sandbox_id: str,
        *,
        client: Optional[Client] = None,
        options: Optional[RequestOptions] = None,
    ) -> "Sandbox":
        api = Sandboxes(client)
        try:
            with _sandbox_errors(f"sandbox {sandbox_id}", api._client):
                record = api.get(sandbox_id, options=options)
        except SandboxError:
            api.close()
            raise
        return cls(sandbox_id, api, info=record, _owns_sandboxes=True, _delete_on_exit=False)

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            if self._delete_on_exit:
                with _delete_after(exc, self.id):
                    self.delete()
        finally:
            if self._owns_sandboxes:
                self._sandboxes.close()

    @property
    def commands(self) -> _SandboxCommands:
        return _SandboxCommands(self)

    def exec(
        self,
        command: str,
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout_seconds: Optional[float] = None,
        options: Optional[RequestOptions] = None,
    ) -> ExecResult:
        """Run a shell command and wait until it ends.

        A command that fails returns normally: read ``exit_code`` and ``stderr`` of the result. ``cwd`` is a folder
        under ``/workspace``, written relative to it. ``timeout_seconds`` is a whole number of seconds after which the
        service stops the command (its default is 60); the request waits at least that long, unless ``options`` has a
        ``timeout``. Raises ``CommandIncompleteError`` when the answer ends before the command's exit status and
        ``CommandFailedError`` when the service fails while the command runs. When the connection is lost, the output
        so far is lost too, and the service stops the command.
        """
        with self._target():
            return self._sandboxes.exec(
                self.id,
                command,
                cwd=cwd,
                env=env,
                timeout_seconds=timeout_seconds,
                options=options,
            )

    def delete(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        with self._target():
            return self._sandboxes.delete(self.id, options=options)

    def terminate(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        """Alias for `delete()`."""
        return self.delete(options=options)

    @classmethod
    def templates(cls, *, client: Optional[Client] = None) -> Dict[str, List[Any]]:
        api = Sandboxes(client)
        try:
            with _sandbox_errors("sandbox templates", api._client):
                return api.templates()
        finally:
            api.close()

    def _target(self, snapshot_id: Optional[str] = None) -> ContextManager[None]:
        target = f"sandbox {self.id}"
        if snapshot_id is not None:
            target += f", snapshot {snapshot_id}"
        return _sandbox_errors(target, self._sandboxes._client)

    def logs(
        self,
        *,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Read chronological activity entries for this sandbox."""
        with self._target():
            return self._sandboxes.activity(self.id, cursor=cursor, limit=limit, options=options)

    def fork(
        self,
        snapshot_id: Optional[str] = None,
        *,
        count: int = 1,
        options: Optional[RequestOptions] = None,
    ) -> List["Sandbox"]:
        """Create `count` (1..10) new sandboxes from `snapshot_id`, or take a fresh snapshot first. When one of them
        fails, the error's `copies` holds those that were made: use or delete them."""
        n = _validate_count(count)
        snap_id = snapshot_id
        if snap_id is None:
            with self._target():
                snap = self._sandboxes.snapshots_create(self.id, options=options)
            snap_id = str(snap.get("id") or snap.get("snapshot_id") or "")
            if not snap_id:
                raise SandboxError(f"sandbox {self.id}: snapshot creation returned no id")
        copies: List[Sandbox] = []
        try:
            for _ in range(n):
                with self._target(snap_id):
                    restored = self._sandboxes.snapshots_restore(self.id, snap_id, options=options)
                new_id = str(restored.get("id") or restored.get("sandbox_id") or "")
                if not new_id:
                    raise SandboxError(f"sandbox {self.id}, snapshot {snap_id}: the restore returned no id")
                copies.append(Sandbox(new_id, self._sandboxes, info=restored))
        except SandboxError as exc:
            if not copies:
                raise
            raise _with_copies(exc, copies, n) from exc
        return copies

    def hibernate(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        with self._target():
            return self._sandboxes.hibernate(self.id, options=options)

    def pause(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        """Alias for `hibernate`: stop a sandbox and keep its files."""
        return self.hibernate(options=options)

    def resume(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        with self._target():
            return self._sandboxes.resume(self.id, options=options)


async def _aclose_client(client: Any) -> None:
    """Close an async client: `fi.platform.AsyncClient` exposes `aclose()`; lighter transports expose `close()`."""
    closer = getattr(client, "aclose", None) or getattr(client, "close", None)
    if closer is None:
        return
    result = closer()
    if inspect.isawaitable(result):
        await result


class AsyncSandboxes:
    """Low-level async resource client for `/workspace/sandboxes` endpoints."""

    def __init__(self, client: Optional[AsyncClient] = None) -> None:
        self._owns_client = client is None
        self._client = client or _default_async_client()

    async def close(self) -> None:
        if self._owns_client:
            await _aclose_client(self._client)

    async def _raw(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Any:
        return await self._client._transport.raw(
            method, path, query=query, body=body, unwrap=None, options=options
        )

    async def list(
        self,
        *,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        query: Dict[str, Any] = {}
        if limit is not None:
            query["limit"] = limit
        if cursor is not None:
            query["cursor"] = cursor
        res = await self._raw("GET", "/workspace/sandboxes", query=query or None, options=options)
        return dict(res) if isinstance(res, Mapping) else {"sandboxes": []}

    async def get(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = await self._raw("GET", f"/workspace/sandboxes/{quote(sandbox_id, safe='')}", options=options)
        return _unwrap_sandbox_record(res, fallback_id=sandbox_id)

    async def create(
        self,
        *,
        template: Optional[str] = None,
        image: Optional[str] = None,
        size: Optional[str] = None,
        cpu: Optional[int] = None,
        memory_mb: Optional[int] = None,
        memory_gb: Optional[float] = None,
        name: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        body: Optional[Mapping[str, Any]] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Create a sandbox, as `Sandboxes.create` does."""
        payload = _build_create_payload(
            template=template,
            image=image,
            size=size,
            cpu=cpu,
            memory_mb=memory_mb,
            memory_gb=memory_gb,
            name=name,
            env=env,
            metadata=metadata,
            raw_body=body,
        )
        res = await self._raw("POST", "/workspace/sandboxes", body=payload, options=options)
        return _unwrap_sandbox_record(res)

    async def exec(
        self,
        sandbox_id: str,
        command: str,
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout_seconds: Optional[float] = None,
        options: Optional[RequestOptions] = None,
    ) -> ExecResult:
        body: Dict[str, Any] = {"command": command}
        if cwd is not None:
            body["cwd"] = cwd
        if env is not None:
            body["env"] = dict(env)
        if timeout_seconds is not None:
            body["timeoutSeconds"] = timeout_seconds
        res = await self._client._transport.raw(
            "POST",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/exec",
            body=body,
            unwrap=None,
            decode="auto",
            options=exec_options(self._client, options, timeout_seconds),
        )
        return _command_result(res, sandbox_id, _client_secrets(self._client))

    async def delete(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = await self._raw("DELETE", f"/workspace/sandboxes/{quote(sandbox_id, safe='')}", options=options)
        return _unwrap_sandbox_record(res) or {"id": sandbox_id, "deleted": True}

    async def activity(
        self,
        sandbox_id: str,
        *,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        query: Dict[str, Any] = {}
        if cursor is not None:
            query["cursor"] = cursor
        if limit is not None:
            query["limit"] = limit
        res = await self._raw(
            "GET",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/activity",
            query=query or None,
            options=options,
        )
        return _normalize_activity_page(res, limit)

    async def snapshots_create(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = await self._raw(
            "POST",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/snapshots",
            body={},
            options=options,
        )
        if isinstance(res, Mapping) and isinstance(res.get("snapshot"), Mapping):
            return dict(res["snapshot"])
        return dict(res) if isinstance(res, Mapping) else {}

    async def snapshots_list(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> List[Dict[str, Any]]:
        res = await self._raw("GET", f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/snapshots", options=options)
        if isinstance(res, Mapping) and isinstance(res.get("snapshots"), list):
            return [dict(s) for s in res["snapshots"] if isinstance(s, Mapping)]
        return []

    async def snapshots_restore(
        self,
        sandbox_id: str,
        snapshot_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        res = await self._raw(
            "POST",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/snapshots/{quote(snapshot_id, safe='')}/restore",
            body={},
            options=options,
        )
        if isinstance(res, Mapping) and isinstance(res.get("sandbox"), Mapping):
            return dict(res["sandbox"])
        return dict(res) if isinstance(res, Mapping) else {}

    async def hibernate(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = await self._raw(
            "POST",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/hibernate",
            body={},
            options=options,
        )
        return _unwrap_sandbox_record(res) or {"id": sandbox_id, "state": "hibernated"}

    async def pause(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        """Alias for `hibernate`: stop a sandbox and keep its files."""
        return await self.hibernate(sandbox_id, options=options)

    async def resume(self, sandbox_id: str, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = await self._raw(
            "POST",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/resume",
            body={},
            options=options,
        )
        return _unwrap_sandbox_record(res) or {"id": sandbox_id, "state": "active"}

    async def network_policy_get(
        self, sandbox_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        res = await self._raw(
            "GET",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/network-policy",
            options=options,
        )
        return dict(res) if isinstance(res, Mapping) else {"result": res}

    async def network_policy_set(
        self,
        sandbox_id: str,
        *,
        mode: Optional[str] = None,
        allow_domains: Optional[Sequence[str]] = None,
        deny_domains: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = dict(extra)
        if mode is not None:
            body["mode"] = mode
        if allow_domains is not None:
            body["allow_domains"] = [allow_domains] if isinstance(allow_domains, str) else list(allow_domains)
        if deny_domains is not None:
            body["deny_domains"] = [deny_domains] if isinstance(deny_domains, str) else list(deny_domains)
        res = await self._raw(
            "PUT",
            f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/network-policy",
            body=body,
            options=options,
        )
        return dict(res) if isinstance(res, Mapping) else {"result": res}

    async def settings(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        res = await self._raw("GET", "/workspace/sandboxes/settings", options=options)
        return dict(res) if isinstance(res, Mapping) else {}

    async def templates(self, *, options: Optional[RequestOptions] = None) -> Dict[str, List[Any]]:
        """List the workspace's templates and sizes."""
        return _extract_templates(await self.settings(options=options))


_SandboxT = TypeVar("_SandboxT", bound="AsyncSandbox")


class _AsyncSandboxCreation(Awaitable[_SandboxT], Generic[_SandboxT]):
    """Result of `AsyncSandbox.create(...)` / `AsyncSandbox.connect(...)`.

    Supports both documented forms::

        sbx = await AsyncSandbox.create(...)
        async with AsyncSandbox.create(...) as sbx:
            ...

    The underlying request runs only when the object is first awaited or entered, so building one without
    using it does not leave a never-awaited coroutine behind. Awaiting it yields the `AsyncSandbox`; entering
    it yields the same sandbox and exiting delegates to `AsyncSandbox.__aexit__` (deletes when `auto_delete`
    is set, then closes the client the sandbox owns).

    It is an awaitable, not a coroutine: APIs that demand a coroutine object (`asyncio.create_task`,
    `asyncio.run`) need it wrapped, e.g. `asyncio.create_task(_await(AsyncSandbox.create()))` with
    `async def _await(x): return await x`. `await`, `asyncio.gather` and `asyncio.ensure_future` take it directly.
    """

    __slots__ = ("_factory", "_started", "_sandbox")

    def __init__(self, factory: Callable[[], Awaitable[_SandboxT]]) -> None:
        self._factory = factory
        self._started = False
        self._sandbox: Optional[_SandboxT] = None

    def _start(self) -> Awaitable[_SandboxT]:
        if self._started:
            raise RuntimeError("AsyncSandbox.create()/connect() result can only be awaited or entered once")
        self._started = True
        return self._factory()

    def __await__(self) -> Generator[Any, None, _SandboxT]:
        return self._start().__await__()

    async def __aenter__(self) -> _SandboxT:
        sandbox = await self._start()
        self._sandbox = sandbox
        return await sandbox.__aenter__()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Optional[bool]:
        sandbox, self._sandbox = self._sandbox, None
        if sandbox is None:
            return None
        return await sandbox.__aexit__(exc_type, exc, tb)


class AsyncSandbox:
    """High-level async handle for a single sandbox."""

    def __init__(
        self,
        sandbox_id: str,
        sandboxes: AsyncSandboxes,
        info: Optional[Dict[str, Any]] = None,
        *,
        _owns_sandboxes: bool = False,
        _delete_on_exit: bool = False,
    ) -> None:
        self.id = sandbox_id
        self._sandboxes = sandboxes
        self.info: Dict[str, Any] = dict(info) if info else {"id": sandbox_id}
        self._owns_sandboxes = _owns_sandboxes
        self._delete_on_exit = _delete_on_exit

    @classmethod
    def create(
        cls,
        *,
        template: Optional[str] = None,
        image: Optional[str] = None,
        size: Optional[str] = None,
        cpu: Optional[int] = None,
        memory_mb: Optional[int] = None,
        memory_gb: Optional[float] = None,
        name: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        client: Optional[AsyncClient] = None,
        auto_delete: bool = True,
        options: Optional[RequestOptions] = None,
    ) -> "_AsyncSandboxCreation[AsyncSandbox]":
        """Create a sandbox. Use as `sbx = await AsyncSandbox.create(...)` or
        `async with AsyncSandbox.create(...) as sbx:` (deletes on exit when `auto_delete` is true)."""
        return _AsyncSandboxCreation(
            lambda: cls._create(
                template=template,
                image=image,
                size=size,
                cpu=cpu,
                memory_mb=memory_mb,
                memory_gb=memory_gb,
                name=name,
                env=env,
                metadata=metadata,
                client=client,
                auto_delete=auto_delete,
                options=options,
            )
        )

    @classmethod
    async def _create(
        cls,
        *,
        template: Optional[str],
        image: Optional[str],
        size: Optional[str],
        cpu: Optional[int],
        memory_mb: Optional[int],
        memory_gb: Optional[float],
        name: Optional[str],
        env: Optional[Mapping[str, str]],
        metadata: Optional[Mapping[str, Any]],
        client: Optional[AsyncClient],
        auto_delete: bool,
        options: Optional[RequestOptions],
    ) -> "AsyncSandbox":
        api = AsyncSandboxes(client)
        try:
            with _sandbox_errors("sandbox create", api._client):
                record = await api.create(
                    template=template,
                    image=image,
                    size=size,
                    cpu=cpu,
                    memory_mb=memory_mb,
                    memory_gb=memory_gb,
                    name=name,
                    env=env,
                    metadata=metadata,
                    options=options,
                )
        except SandboxError:
            await api.close()
            raise
        sb_id = str(record.get("id") or record.get("sandbox_id") or "")
        if not sb_id:
            await api.close()
            raise SandboxError("sandbox create returned no id")
        return cls(sb_id, api, info=record, _owns_sandboxes=True, _delete_on_exit=auto_delete)

    @classmethod
    def connect(
        cls,
        sandbox_id: str,
        *,
        client: Optional[AsyncClient] = None,
        options: Optional[RequestOptions] = None,
    ) -> "_AsyncSandboxCreation[AsyncSandbox]":
        """Attach to an existing sandbox. Use as `sbx = await AsyncSandbox.connect(id)` or
        `async with AsyncSandbox.connect(id) as sbx:` (never deletes on exit; closes the owned client)."""
        return _AsyncSandboxCreation(lambda: cls._connect(sandbox_id, client=client, options=options))

    @classmethod
    async def _connect(
        cls,
        sandbox_id: str,
        *,
        client: Optional[AsyncClient],
        options: Optional[RequestOptions],
    ) -> "AsyncSandbox":
        api = AsyncSandboxes(client)
        try:
            with _sandbox_errors(f"sandbox {sandbox_id}", api._client):
                record = await api.get(sandbox_id, options=options)
        except SandboxError:
            await api.close()
            raise
        return cls(sandbox_id, api, info=record, _owns_sandboxes=True, _delete_on_exit=False)

    async def __aenter__(self) -> "AsyncSandbox":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            if self._delete_on_exit:
                with _delete_after(exc, self.id):
                    await self.delete()
        finally:
            if self._owns_sandboxes:
                await self._sandboxes.close()

    @property
    def commands(self) -> _AsyncSandboxCommands:
        return _AsyncSandboxCommands(self)

    async def exec(
        self,
        command: str,
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout_seconds: Optional[float] = None,
        options: Optional[RequestOptions] = None,
    ) -> ExecResult:
        """Run a shell command and wait until it ends, as ``Sandbox.exec`` does."""
        with self._target():
            return await self._sandboxes.exec(
                self.id,
                command,
                cwd=cwd,
                env=env,
                timeout_seconds=timeout_seconds,
                options=options,
            )

    async def delete(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        with self._target():
            return await self._sandboxes.delete(self.id, options=options)

    async def terminate(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        """Alias for `delete()`."""
        return await self.delete(options=options)

    @classmethod
    async def templates(cls, *, client: Optional[AsyncClient] = None) -> Dict[str, List[Any]]:
        api = AsyncSandboxes(client)
        try:
            with _sandbox_errors("sandbox templates", api._client):
                return await api.templates()
        finally:
            await api.close()

    def _target(self, snapshot_id: Optional[str] = None) -> ContextManager[None]:
        target = f"sandbox {self.id}"
        if snapshot_id is not None:
            target += f", snapshot {snapshot_id}"
        return _sandbox_errors(target, self._sandboxes._client)

    async def logs(
        self,
        *,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Read chronological activity entries for this sandbox."""
        with self._target():
            return await self._sandboxes.activity(self.id, cursor=cursor, limit=limit, options=options)

    async def fork(
        self,
        snapshot_id: Optional[str] = None,
        *,
        count: int = 1,
        options: Optional[RequestOptions] = None,
    ) -> List["AsyncSandbox"]:
        """Create `count` (1..10) new sandboxes from `snapshot_id`, as `Sandbox.fork` does."""
        n = _validate_count(count)
        snap_id = snapshot_id
        if snap_id is None:
            with self._target():
                snap = await self._sandboxes.snapshots_create(self.id, options=options)
            snap_id = str(snap.get("id") or snap.get("snapshot_id") or "")
            if not snap_id:
                raise SandboxError(f"sandbox {self.id}: snapshot creation returned no id")
        copies: List[AsyncSandbox] = []
        try:
            for _ in range(n):
                with self._target(snap_id):
                    restored = await self._sandboxes.snapshots_restore(self.id, snap_id, options=options)
                new_id = str(restored.get("id") or restored.get("sandbox_id") or "")
                if not new_id:
                    raise SandboxError(f"sandbox {self.id}, snapshot {snap_id}: the restore returned no id")
                copies.append(AsyncSandbox(new_id, self._sandboxes, info=restored))
        except SandboxError as exc:
            if not copies:
                raise
            raise _with_copies(exc, copies, n) from exc
        return copies

    async def hibernate(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        with self._target():
            return await self._sandboxes.hibernate(self.id, options=options)

    async def pause(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        """Alias for `hibernate`: stop a sandbox and keep its files."""
        return await self.hibernate(options=options)

    async def resume(self, *, options: Optional[RequestOptions] = None) -> Dict[str, Any]:
        with self._target():
            return await self._sandboxes.resume(self.id, options=options)
