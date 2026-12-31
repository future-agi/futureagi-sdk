"""`futureagi-py sandbox` CLI commands: logs (--follow), fork, templates, pause/hibernate, resume, list."""

from __future__ import annotations

import argparse
import base64
import json
import posixpath
import shlex
import sys
import time
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Optional, TextIO
from urllib.parse import quote

if TYPE_CHECKING:
    from fi.sandbox import ExecResult, Sandboxes


class _Output:
    def __init__(self, *, as_json: bool = False, stream: Optional[TextIO] = None) -> None:
        self.json = as_json
        self.stream = stream or sys.stdout

    def line(self, text: str) -> None:
        self.stream.write(text + "\n")
        self.stream.flush()

    def json_line(self, value: Any) -> None:
        self.line(json.dumps(value, sort_keys=True))

    def record(self, value: Any) -> None:
        self.line(json.dumps(value, indent=2, sort_keys=True))

    def table(self, rows: Iterable[tuple[str, str]]) -> None:
        materialized = list(rows)
        if not materialized:
            return
        width = max(len(k) for k, _ in materialized)
        for key, val in materialized:
            self.line(f"{key.ljust(width)}  {val}")


def _ids(items: Any) -> str:
    if not isinstance(items, list) or not items:
        return "(none)"
    parts: List[str] = []
    for item in items:
        if isinstance(item, dict):
            parts.append(str(item.get("id") or item.get("name") or item))
        else:
            parts.append(str(item))
    return ", ".join(parts)


def _format_activity_line(entry: Dict[str, Any]) -> str:
    ts = entry.get("timestamp") or entry.get("at") or entry.get("created_at") or ""
    event = entry.get("verb") or entry.get("event") or entry.get("type") or entry.get("action") or "activity"
    detail = entry.get("message") or entry.get("detail") or entry.get("command") or ""
    if isinstance(detail, dict):
        detail = json.dumps(detail, ensure_ascii=False)
    parts = [p for p in (str(ts), str(event), str(entry.get("outcome") or ""), str(detail)) if p]
    return "  ".join(parts) if parts else json.dumps(entry, sort_keys=True)


def _state(record: Dict[str, Any], default: str = "") -> str:
    return str(record.get("state") or record.get("status") or default)


def _next_step(error: BaseException, args: argparse.Namespace) -> str:
    from fi.sandbox import SandboxHibernatedError, SandboxNotFoundError

    cmd = getattr(args, "sandbox_command", None)
    if cmd in ("fork", "logs", "pause"):
        if isinstance(error, SandboxNotFoundError):
            if getattr(args, "snapshot_id", None):
                return ". Check the snapshot id with: futureagi-py sandbox snapshot list SANDBOX_ID"
            return ". Check the sandbox id with: futureagi-py sandbox list"
        if isinstance(error, SandboxHibernatedError):
            return ". Resume the sandbox first"
    if isinstance(error, SandboxHibernatedError) and getattr(args, "id", None):
        return f". It is hibernated; start it first with: futureagi-py sandbox resume {args.id}"
    return ""


def _build_api(args: argparse.Namespace) -> Sandboxes:
    factory = getattr(args, "_sandbox_api_factory", None)
    if callable(factory):
        return factory()
    from fi.sandbox import Sandboxes

    return Sandboxes()


def _cmd_list(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    data = api.list(limit=args.limit)
    if out.json:
        out.record(data)
    else:
        for sb in data.get("sandboxes") or []:
            if isinstance(sb, dict):
                out.line(f"{sb.get('id', '')}\t{_state(sb)}")
            else:
                out.line(str(sb))
    return 0


def _cmd_create(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    record = api.create(
        template=args.template,
        image=args.image,
        size=args.size,
        cpu=args.cpu,
        memory_mb=args.memory_mb,
        name=args.name,
    )
    sb_id = str(record.get("id") or record.get("sandbox_id") or "")
    if out.json:
        out.record(record)
    elif getattr(args, "format", None) == "id":
        out.line(sb_id)
    else:
        out.line(f"{sb_id}\t{_state(record, 'active')}")
    return 0


def _cmd_exec(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    cmd_parts = list(args.command or [])
    # argparse takes everything after the id as the command, also `--timeout 5` in `exec ID --timeout 5 -- ls`.
    if cmd_parts and cmd_parts[0].startswith("--") and cmd_parts[0] != "--":
        options = argparse.ArgumentParser(prog="futureagi-py sandbox exec SANDBOX_ID")
        options.add_argument("--json", action="store_true", help="output JSON")
        _add_exec_arguments(options)
        args = options.parse_args(cmd_parts, args)
        cmd_parts, out.json = list(args.command), args.json
    if cmd_parts and cmd_parts[0] == "--":
        cmd_parts = cmd_parts[1:]
    # The words form a shell line, so `ls '|' wc -l` is a pipeline. One of several that holds a space stays one word.
    if len(cmd_parts) > 1:
        cmd_parts = [shlex.quote(part) if any(char.isspace() for char in part) else part for part in cmd_parts]
    command_str = " ".join(cmd_parts).strip()
    if not command_str:
        raise ValueError("command is required")
    from fi.sandbox import Sandbox

    res = Sandbox(args.id, api).exec(
        command_str,
        cwd=args.cwd,
        timeout_seconds=args.timeout,
    )
    if out.json:
        out.record(
            {
                "stdout": res.stdout,
                "stderr": res.stderr,
                "exit_code": res.exit_code,
            }
        )
    else:
        if res.stdout:
            out.stream.write(res.stdout)
            if not res.stdout.endswith("\n"):
                out.stream.write("\n")
            out.stream.flush()
        if res.stderr:
            sys.stderr.write(res.stderr)
            if not res.stderr.endswith("\n"):
                sys.stderr.write("\n")
            sys.stderr.flush()
    return _exit_code(res)


def _exit_code(res: ExecResult) -> int:
    """The exit code of the command, 124 at its time limit (as `timeout` has it) and 1 when it has none. Says on stderr
    what the output cannot show."""
    if res.timed_out:
        sys.stderr.write("error: the command reached its time limit and was stopped\n")
        return 124
    if res.exit_code is None:
        sys.stderr.write(f"error: the command has no exit code: {res.error or res.signal or 'no reason given'}\n")
    if res.truncated:
        sys.stderr.write("warning: the output is cut: it was longer than the service returns\n")
    return 1 if res.exit_code is None else res.exit_code


def _cmd_delete(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    from fi.sandbox import Sandbox

    res = Sandbox(args.id, api).delete()
    if out.json:
        out.record(res)
    else:
        out.line(f"{args.id}: deleted")
    return 0


def _cmd_templates(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    catalog = api.templates()
    if out.json:
        out.record(catalog)
    else:
        out.table([(name.title(), _ids(items)) for name, items in catalog.items()])
    return 0


def _cmd_fork(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    from fi.sandbox import Sandbox

    copies = Sandbox(args.id, api).fork(args.snapshot_id, count=args.count)
    if out.json:
        out.record([copy.info for copy in copies])
    else:
        for copy in copies:
            out.line(copy.id)
    return 0


def _cmd_logs(
    args: argparse.Namespace,
    api: Sandboxes,
    out: _Output,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    from fi.sandbox import Sandbox

    sandbox = Sandbox(args.id, api)
    seen: Counter = Counter()
    cursor: Optional[str] = None
    poll_s = getattr(args, "poll_interval", 1.0)
    try:
        while True:
            page = sandbox.logs(cursor=cursor, limit=getattr(args, "limit", None))
            entries = page.get("activity", [])
            if out.json and not args.follow:
                out.record(page)
                return 0
            current: Counter = Counter()
            for entry in entries:
                if args.follow:
                    # Entries without IDs can share a timestamp, even in the same page.
                    identity = (
                        ("id", entry["id"])
                        if entry.get("id") is not None
                        else ("entry", json.dumps(entry, sort_keys=True))
                    )
                    current[identity] += 1
                    if current[identity] <= seen[identity] or (identity[0] == "id" and current[identity] > 1):
                        continue
                if out.json or args.follow:
                    out.json_line(entry)
                else:
                    out.line(_format_activity_line(entry))
            if not args.follow:
                return 0
            if current:
                seen = current
            if page.get("cursor") is not None:
                cursor = page["cursor"]
            sleep_fn(poll_s)
    except KeyboardInterrupt:
        return 130


def _cmd_state_change(action: str) -> Callable[[argparse.Namespace, Sandboxes, _Output], int]:
    def _run(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
        from fi.sandbox import Sandbox

        sb = Sandbox(args.id, api)
        res = getattr(sb, action)()
        if out.json:
            out.record(res)
        else:
            out.line(f"{args.id}: {_state(res, action)}")
        return 0

    return _run


def _exec_file_op(api: Sandboxes, sandbox_id: str, command: str, out: _Output) -> int:
    from fi.sandbox import Sandbox

    res = Sandbox(sandbox_id, api).exec(command)
    if out.json:
        out.record({"stdout": res.stdout, "stderr": res.stderr, "exit_code": res.exit_code})
    else:
        if res.stdout:
            out.stream.write(res.stdout)
            if not res.stdout.endswith("\n"):
                out.stream.write("\n")
            out.stream.flush()
        if res.stderr:
            sys.stderr.write(res.stderr)
            if not res.stderr.endswith("\n"):
                sys.stderr.write("\n")
            sys.stderr.flush()
    return _exit_code(res)


def _cmd_get(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    record = api.get(args.id)
    if out.json:
        out.record(record)
    else:
        out.table([(k, str(v)) for k, v in sorted(record.items())])
    return 0


def _cmd_settings(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    data = api.settings()
    if out.json:
        out.record(data)
    else:
        out.table([(k, json.dumps(v) if isinstance(v, (dict, list)) else str(v)) for k, v in sorted(data.items())])
    return 0


def _cmd_ls(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    target = args.path or "."
    flags = "-la" if getattr(args, "all", True) else "-l"
    return _exec_file_op(api, args.id, f"ls {flags} -- {shlex.quote(target)}", out)


def _cmd_cat(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    return _exec_file_op(api, args.id, f"cat -- {shlex.quote(args.path)}", out)


def _cmd_mkdir(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    flag = "-p " if getattr(args, "parents", False) else ""
    return _exec_file_op(api, args.id, f"mkdir {flag}-- {shlex.quote(args.path)}", out)


def _cmd_mv(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    return _exec_file_op(api, args.id, f"mv -- {shlex.quote(args.src)} {shlex.quote(args.dst)}", out)


def _cmd_rm(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    flags = ""
    if getattr(args, "recursive", False):
        flags += "r"
    if getattr(args, "force", False):
        flags += "f"
    flag_str = f"-{flags} " if flags else ""
    return _exec_file_op(api, args.id, f"rm {flag_str}-- {shlex.quote(args.path)}", out)


_MAX_COMMAND_BYTES = 16 * 1024  # what the service takes as one command


def _file_route(action: str, sandbox_id: str, path: str) -> str:
    """The route for a file that does not fit in a command or its output. It serves the files under /workspace, where
    commands start."""
    relative = posixpath.relpath(posixpath.join("/workspace", path), "/workspace")
    if relative.split("/")[0] in ("..", "."):
        raise ValueError(f"{path} is too large to copy from or to a place outside /workspace; copy it under /workspace")
    return f"/workspace/sandboxes/{quote(sandbox_id, safe='')}/{action}/{quote(relative)}"


def _cmd_cp(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    src = args.src
    dst = args.dst
    from fi.sandbox import ExecResult, Sandbox

    sb = Sandbox(args.id, api)
    if src.startswith("local:"):
        local_path = Path(src[len("local:"):])
        encoded = base64.b64encode(local_path.read_bytes()).decode("ascii")
        cmd = (
            "python3 -c "
            + shlex.quote(
                f"import base64, pathlib; p=pathlib.Path({dst!r}); p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(base64.b64decode({encoded!r}))"
            )
        )
        if len(cmd.encode()) > _MAX_COMMAND_BYTES:
            with sb._target():
                api._raw("PUT", _file_route("files", args.id, dst), body={"content": encoded, "encoding": "base64"})
            res = ExecResult()
        else:
            res = sb.exec(cmd)
        exit_code = _exit_code(res)
        if out.json:
            out.record({"copied": "local_to_sandbox", "src": str(local_path), "dst": dst, "exit_code": exit_code})
        elif exit_code == 0:
            out.line(f"copied {local_path} -> {args.id}:{dst}")
        if exit_code != 0:
            sys.stderr.write(f"error: could not write {dst} in {args.id}\n{res.stderr}".rstrip("\n") + "\n")
        return exit_code
    if dst.startswith("local:"):
        local_path = Path(dst[len("local:"):])
        cmd = "python3 -c " + shlex.quote(
            f"import base64, pathlib, sys; sys.stdout.write(base64.b64encode(pathlib.Path({src!r}).read_bytes()).decode('ascii'))"
        )
        res = sb.exec(cmd)
        if res.truncated:
            with sb._target():
                content = api._client._transport.raw("GET", _file_route("download", args.id, src), decode="bytes") or b""
        else:
            exit_code = _exit_code(res)
            if exit_code != 0:
                if res.stderr:
                    sys.stderr.write(res.stderr + ("\n" if not res.stderr.endswith("\n") else ""))
                return exit_code
            content = base64.b64decode(res.stdout.strip().encode("ascii"))
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(content)
        if out.json:
            out.record({"copied": "sandbox_to_local", "src": src, "dst": str(local_path), "exit_code": 0})
        else:
            out.line(f"copied {args.id}:{src} -> {local_path}")
        return 0
    return _exec_file_op(api, args.id, f"cp -r -- {shlex.quote(src)} {shlex.quote(dst)}", out)


def _cmd_snapshot_create(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    res = api.snapshots_create(args.id)
    if out.json:
        out.record(res)
    else:
        snap_id = res.get("id") or res.get("snapshot_id") or ""
        out.line(f"{args.id}: snapshot {snap_id}")
    return 0


def _cmd_snapshot_list(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    snaps = api.snapshots_list(args.id)
    if out.json:
        out.record({"snapshots": snaps})
    else:
        for snap in snaps:
            if isinstance(snap, dict):
                out.line(f"{snap.get('id', '')}\t{snap.get('createdAt') or _state(snap)}")
            else:
                out.line(str(snap))
    return 0


def _cmd_snapshot_restore(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    res = api.snapshots_restore(args.id, args.snapshot_id)
    if out.json:
        out.record(res)
    else:
        out.line(f"{args.id}: restored {args.snapshot_id} as {res.get('id', '')}")
    return 0


def _cmd_network_policy_get(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    res = api.network_policy_get(args.id)
    if out.json:
        out.record(res)
    else:
        out.table([(k, json.dumps(v) if isinstance(v, (dict, list)) else str(v)) for k, v in sorted(res.items())])
    return 0


def _cmd_network_policy_set(args: argparse.Namespace, api: Sandboxes, out: _Output) -> int:
    res = api.network_policy_set(
        args.id,
        mode=args.mode,
        allow_domains=args.allow_domain,
        deny_domains=args.deny_domain,
    )
    if out.json:
        out.record(res)
    else:
        out.line(f"{args.id}: network policy updated")
    return 0


def _dispatch(fn: Callable[[argparse.Namespace, Sandboxes, _Output], int]) -> Callable[[argparse.Namespace], int]:
    def _handler(args: argparse.Namespace) -> int:
        from fi.sandbox import SandboxError

        api = _build_api(args)
        out = _Output(as_json=bool(getattr(args, "json", False)))
        try:
            return fn(args, api, out)
        except (SandboxError, ValueError, OSError) as exc:
            hint = _next_step(exc, args)
            sys.stderr.write(f"error: {exc}{hint}\n")
            return 1
        finally:
            api.close()

    return _handler


def _add_exec_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--cwd", default=None, help="working directory inside the sandbox")
    p.add_argument("--timeout", type=int, default=None, help="command timeout in whole seconds")
    p.add_argument("command", nargs=argparse.REMAINDER, help="command and its arguments, or one quoted shell line")


def register(subparsers: argparse._SubParsersAction) -> None:
    sb_parser = subparsers.add_parser(
        "sandbox",
        help="manage Future AGI platform sandboxes (requires FI_API_KEY and FI_SECRET_KEY)",
        description=(
            "Manage Future AGI platform sandboxes. Targets the Future AGI platform "
            "(FI_BASE_URL) using a personal API key (FI_API_KEY and FI_SECRET_KEY); "
            "distinct from Omega local or server runtime workflows."
        ),
    )
    commands = sb_parser.add_subparsers(dest="sandbox_command", metavar="ACTION")

    def add(name: str, help_text: str, fn: Callable[[argparse.Namespace, Sandboxes, _Output], int]) -> argparse.ArgumentParser:
        p = commands.add_parser(name, help=help_text)
        p.add_argument("--json", action="store_true", help="output JSON")
        p.set_defaults(handler=_dispatch(fn))
        return p

    p = add("list", "list sandboxes in the workspace", _cmd_list)
    p.add_argument("--limit", type=int, default=None, help="maximum sandboxes to return")

    p = add("create", "create a new sandbox", _cmd_create)
    p.add_argument("--template", default=None, help="sandbox template (default: the server's; see `sandbox templates`)")
    p.add_argument("--image", default=None, help="container image, instead of a template")
    p.add_argument("--size", default=None, help="sandbox size preset")
    p.add_argument("--cpu", type=int, default=None, help="vCPU count")
    p.add_argument("--memory-mb", type=int, default=None, dest="memory_mb", help="memory limit in MiB")
    p.add_argument("--name", default=None, help="optional sandbox name")
    p.add_argument("--format", choices=("table", "id"), default="table", help="text output format")

    p = add("exec", "run a command inside a sandbox", _cmd_exec)
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    _add_exec_arguments(p)

    p = add("delete", "delete a sandbox", _cmd_delete)
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")

    p = add("logs", "show activity for a sandbox", _cmd_logs)
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("--follow", action="store_true", help="poll for new activity (Ctrl+C to stop)")
    p.add_argument("--limit", type=int, default=None, help="maximum entries per page")

    p = add("fork", "create sandboxes from a snapshot", _cmd_fork)
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("--snapshot", dest="snapshot_id", metavar="ID", help="use this snapshot instead of taking one")
    p.add_argument(
        "--count",
        type=int,
        choices=range(1, 11),
        default=1,
        metavar="N",
        help="number of sandboxes, from 1 to 10 (default: 1)",
    )

    add("templates", "list the workspace's templates and sizes", _cmd_templates)

    p = add("pause", "alias for hibernate: stop a sandbox and keep its files", _cmd_state_change("pause"))
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")

    p = add("hibernate", "stop a sandbox's computer but keep its files", _cmd_state_change("hibernate"))
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")

    p = add("resume", "start a hibernated sandbox again", _cmd_state_change("resume"))
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")

    p = add("get", "show details for a sandbox", _cmd_get)
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")

    add("settings", "show workspace sandbox settings", _cmd_settings)

    p = add("ls", "list files inside a sandbox", _cmd_ls)
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("path", nargs="?", default=".", help="directory path inside the sandbox")

    p = add("cat", "print a file from inside a sandbox", _cmd_cat)
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("path", help="file path inside the sandbox")

    p = add("cp", "copy files inside a sandbox or between local:<path> and the sandbox", _cmd_cp)
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("src", help="source path (prefix local: for host file)")
    p.add_argument("dst", help="destination path (prefix local: for host file)")

    p = add("mkdir", "create a directory inside a sandbox", _cmd_mkdir)
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("path", help="directory path inside the sandbox")
    p.add_argument("-p", "--parents", action="store_true", help="create parent directories as needed")

    p = add("mv", "move or rename a file inside a sandbox", _cmd_mv)
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("src", help="source path")
    p.add_argument("dst", help="destination path")

    p = add("rm", "remove a file or directory inside a sandbox", _cmd_rm)
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("path", help="path to remove")
    p.add_argument("-r", "--recursive", action="store_true", help="remove directories recursively")
    p.add_argument("-f", "--force", action="store_true", help="ignore missing files")

    snap_parser = commands.add_parser("snapshot", help="manage sandbox snapshots")
    snap_cmds = snap_parser.add_subparsers(dest="snapshot_command", metavar="SNAPSHOT_ACTION")

    p = snap_cmds.add_parser("create", help="create a snapshot of a sandbox")
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(handler=_dispatch(_cmd_snapshot_create))

    p = snap_cmds.add_parser("list", help="list snapshots for a sandbox")
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(handler=_dispatch(_cmd_snapshot_list))

    p = snap_cmds.add_parser("restore", help="restore a sandbox from a snapshot")
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("snapshot_id", metavar="SNAPSHOT_ID", help="snapshot id")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(handler=_dispatch(_cmd_snapshot_restore))

    np_parser = commands.add_parser("network-policy", help="read or update sandbox network egress policy")
    np_cmds = np_parser.add_subparsers(dest="network_policy_command", metavar="POLICY_ACTION")

    p = np_cmds.add_parser("get", help="show current network egress policy for a sandbox")
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(handler=_dispatch(_cmd_network_policy_get))

    p = np_cmds.add_parser("set", help="update network egress policy for a sandbox")
    p.add_argument("id", metavar="SANDBOX_ID", help="sandbox id")
    p.add_argument("--mode", choices=("allow_all", "allowlist", "deny_all"), default=None, help="egress policy mode")
    p.add_argument("--allow-domain", action="append", default=None, help="allowed egress domain (repeatable)")
    p.add_argument("--deny-domain", action="append", default=None, help="denied egress domain (repeatable)")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(handler=_dispatch(_cmd_network_policy_set))
