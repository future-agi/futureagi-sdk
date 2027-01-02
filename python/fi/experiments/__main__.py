"""CLI runner for `python -m fi.experiments run TARGET ...` compatible with `fagi eval run`."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import importlib
import importlib.util
import inspect
import json
import math
import os
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urlparse
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from fi.experiments._verdict import exception_text, read_score, read_verdict, returned_status
from fi.utils._json_values import to_json_value, to_single
from fi.utils.constants import get_base_url

# Keys of a row entry that hold what the target did with the row. A dataset column
# of the same name is an input: copied in, it would be uploaded as the row's result.
_RESULT_KEYS = frozenset(
    {
        "output",
        "error",
        "status",
        "score",
        "score_error",
        "passed",
        "latency_ms",
        "trace_id",
        "root_span_id",
        "token_usage",
        "cost",
        "score_refs",
        "receipt_key",
    }
)

# The platform accepts only scores of its own evaluators, so an upload leaves these out.
_LOCAL_SCORES_NOTE = (
    "Note: local scores (score/passed) are evaluated locally only and are not uploaded to FutureAGI; "
    "attach platform evaluators to score runs on the platform."
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fi.experiments",
        description="Future AGI code-first experiments runner.",
    )
    sub = parser.add_subparsers(dest="subcommand")
    run_p = sub.add_parser(
        "run",
        help="Run Python code-first evaluation targets (file.py, dir, file.py:attr, or module:attr)",
        description=(
            "Run Python evaluation targets such as run.py, a directory of *_eval.py / eval_*.py files, "
            "file.py:attribute, or package.module:attribute."
        ),
    )
    run_p.add_argument(
        "target",
        metavar="TARGET",
        help="Target path or callable spec (file.py, dir, file.py:attr, or package.module:attr)",
    )
    run_p.add_argument("--dataset", default=None, help="Path to JSON, JSONL, or CSV dataset rows")
    run_p.add_argument(
        "--dataset-name",
        default=None,
        help="Platform dataset name or ID label associated with the run",
    )
    run_p.add_argument(
        "--dataset-id",
        default=None,
        help="Platform dataset ID to fetch automatically when --dataset is omitted",
    )
    run_p.add_argument(
        "--experiment-id",
        default=None,
        help="Existing platform experiment ID to attach uploaded results to",
    )
    run_p.add_argument(
        "--run-id",
        default=None,
        metavar="RUN_ID",
        help="Existing platform run ID to attach uploaded results to (no new run is created)",
    )
    run_p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of dataset rows to run (all rows by default)",
    )
    wait_group = run_p.add_mutually_exclusive_group()
    wait_group.add_argument(
        "--wait",
        action="store_true",
        dest="wait",
        help="Wait for an uploaded platform run to finish",
    )
    wait_group.add_argument(
        "--no-wait",
        action="store_false",
        dest="wait",
        help="Return after uploading without waiting for completion",
    )
    run_p.set_defaults(wait=None)
    run_p.add_argument(
        "--name",
        default=None,
        help="Name used for an uploaded platform run (defaults to target label)",
    )
    run_p.add_argument(
        "--fail-under",
        type=float,
        default=None,
        help="Minimum mean score required to pass; every row needs a score, except as many as --max-error-rate allows",
    )
    run_p.add_argument(
        "--max-error-rate",
        type=float,
        default=None,
        help=(
            "Maximum fraction of rows (0.0 to 1.0) that may fail (the target raised or returned an error) or give "
            '"score" or "passed" without a result, such as None; with --fail-under also of rows without a score'
        ),
    )
    run_p.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON report")
    run_p.add_argument("--no-env-file", action="store_true", help="Do not load .env files automatically")
    run_p.add_argument("--env-file", default=None, help="Optional .env file path")
    run_p.add_argument("--no-upload", action="store_true", help="Run locally without uploading results")
    run_p.add_argument(
        "--upload",
        action="store_true",
        help=(
            "Upload results to the Future AGI platform when credentials and a dataset ID are provided; "
            "rows of a local --dataset need their platform row UUID in row_id"
        ),
    )
    run_p.add_argument("--no-trace", action="store_true", help="Disable tracing during local run")
    run_p.add_argument("--resume", default=None, metavar="RUN_ID", help="Resume an interrupted run by ID")
    run_p.add_argument("--filter", default=None, metavar="LABEL", help="Filter runs by label")
    run_p.add_argument("--help-all", action="store_true", help="Show full option reference")
    return parser


def _load_env_file(env_path: Optional[str], *, no_env_file: bool) -> None:
    if no_env_file:
        return
    if env_path:
        p = Path(env_path)
        if not p.is_file():
            raise FileNotFoundError(f"env file not found: {env_path}")
        paths = [p]
    else:
        default_p = Path(".env")
        paths = [default_p] if default_p.is_file() else []
    for candidate in paths:
        for raw_line in candidate.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].lstrip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            if key:
                os.environ.setdefault(key, val)


def _load_dataset(path_str: Optional[str]) -> List[Dict[str, Any]]:
    if not path_str:
        return [{}]
    p = Path(path_str)
    if not p.is_file():
        raise FileNotFoundError(f"dataset file not found: {path_str}")
    suffix = p.suffix.lower()
    if suffix == ".jsonl":
        rows: List[Dict[str, Any]] = []
        # Iterating the file ends a line only at a newline. str.splitlines() also breaks at
        # characters such as U+2028, which JSON allows inside a string.
        with p.open("r", encoding="utf-8-sig") as fh:
            for line in fh:
                stripped = line.strip()
                if stripped:
                    obj = json.loads(stripped)
                    rows.append(obj if isinstance(obj, dict) else {"input": obj})
        return rows
    if suffix == ".json":
        parsed = json.loads(p.read_text(encoding="utf-8-sig"))
        if isinstance(parsed, list):
            return [r if isinstance(r, dict) else {"input": r} for r in parsed]
        if isinstance(parsed, dict):
            return [parsed]
        return [{"input": parsed}]
    if suffix == ".csv":
        with p.open("r", encoding="utf-8-sig", newline="") as fh:
            return [dict(row) for row in csv.DictReader(fh)]
    raise ValueError(f"unsupported dataset format: {p.suffix}")


def _load_platform_dataset(
    client: Any,
    dataset_id: str,
    *,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Fetch dataset examples and expose column values as runner rows.

    ``client.datasets.get_examples`` already handles the platform's table-page
    pagination (up to 200 rows per call).  We continue with offset pagination
    when the caller requested all rows, while retaining each backend row ID for
    result upload and trace correlation.
    """
    if limit is not None and (isinstance(limit, bool) or limit < 1):
        raise ValueError("--limit must be a positive integer")

    page_size = min(200, limit) if limit is not None else 200
    offset = 0
    rows: List[Dict[str, Any]] = []
    while True:
        page = client.datasets.get_examples(dataset_id, limit=page_size, offset=offset)
        if not isinstance(page, dict):
            raise ValueError("dataset examples response must be an object")
        examples = page.get("examples") or []
        if not isinstance(examples, list):
            raise ValueError("dataset examples response has invalid examples")
        remaining = None if limit is None else max(0, limit - len(rows))
        for example in examples:
            if not isinstance(example, dict):
                continue
            row_id = example.get("row_id") or example.get("example_id") or example.get("id")
            values = example.get("values")
            row: Dict[str, Any] = dict(values) if isinstance(values, dict) else dict(example)
            if isinstance(values, dict):
                # Keep the canonical SDK shape available to callers while also
                # exposing columns at the top level for existing runner tasks.
                row["values"] = dict(values)
            if row_id is not None:
                row["row_id"] = str(row_id)
                if example.get("example_id") is not None:
                    row["example_id"] = str(example["example_id"])
                else:
                    # Not setdefault: a dataset column named example_id is not the
                    # row's identity (it stays readable in row["values"]).
                    row["example_id"] = str(row_id)
            rows.append(row)
            if remaining is not None and len(rows) >= limit:
                return rows[:limit]

        if not examples or not bool(page.get("has_more")):
            return rows
        offset += len(examples)


def _resolve_dataset_name_for_upload(client: Any, dataset_name: str) -> str:
    """Resolve an exact platform dataset name to its ID before uploading.

    ``--dataset-name`` is a user-facing name, while the upload endpoint needs a
    dataset ID.  Keep compatibility with very small test doubles that expose
    only ``experiments`` by treating the value as an ID when no datasets
    resource exists; the real SDK client always exposes ``datasets.list`` and
    therefore fails clearly for an unknown name.
    """
    datasets = getattr(client, "datasets", None)
    list_fn = getattr(datasets, "list", None)
    if not callable(list_fn):
        return dataset_name
    try:
        candidates = list_fn(search_text=dataset_name, page_size=100)
    except TypeError:
        candidates = list_fn(search_text=dataset_name)
    matches: list[tuple[str, str]] = []
    for item in candidates:
        if isinstance(item, Mapping):
            item_id = item.get("id") or item.get("dataset_id")
            item_name = item.get("name") or item.get("dataset_name")
        else:
            item_id = getattr(item, "id", None) or getattr(item, "dataset_id", None)
            item_name = getattr(item, "name", None) or getattr(item, "dataset_name", None)
        if item_id and str(item_name or "") == dataset_name:
            matches.append((str(item_id), str(item_name)))
    if not matches:
        raise ValueError(
            f'dataset "{dataset_name}" not found; pass --dataset-id or an exact platform dataset name'
        )
    if len(matches) > 1:
        raise ValueError(
            f'{len(matches)} datasets are named "{dataset_name}"; pass --dataset-id'
        )
    return matches[0][0]


def _load_module_from_file(file_path: Path) -> Any:
    mod_name = f"_fi_exp_target_{uuid.uuid4().hex[:10]}"
    spec = importlib.util.spec_from_file_location(mod_name, str(file_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load module from {file_path}")
    module = importlib.util.module_from_spec(spec)
    # @dataclass resolves postponed annotations through sys.modules[cls.__module__].
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    return module


def _discover_targets(target_spec: str) -> List[Tuple[str, Callable[..., Any]]]:
    if ":" in target_spec:
        mod_or_path, attr = target_spec.rsplit(":", 1)
        p = Path(mod_or_path)
        if p.is_file() or mod_or_path.endswith(".py"):
            if not p.is_file():
                raise FileNotFoundError(f"target file not found: {mod_or_path}")
            module = _load_module_from_file(p)
        else:
            module = importlib.import_module(mod_or_path)
        fn = getattr(module, attr)
        if not callable(fn):
            raise TypeError(f"target {target_spec} is not callable")
        return [(f"{p.name if p.is_file() else mod_or_path}:{attr}", fn)]

    p = Path(target_spec)
    files: List[Path] = []
    if p.is_dir():
        files = sorted(
            [
                f
                for f in p.iterdir()
                if f.is_file()
                and f.suffix == ".py"
                and (f.name.startswith("eval_") or f.name.endswith("_eval.py"))
            ]
        )
    elif p.is_file():
        files = [p]
    else:
        raise FileNotFoundError(f"target not found: {target_spec}")

    found: List[Tuple[str, Callable[..., Any]]] = []
    for f in files:
        module = _load_module_from_file(f)
        for preferred in ("evaluate", "run", "main", "task"):
            fn = getattr(module, preferred, None)
            if callable(fn):
                found.append((f"{f.name}:{preferred}", fn))
                break
        else:
            for attr_name in sorted(dir(module)):
                if attr_name.startswith("eval_"):
                    fn = getattr(module, attr_name)
                    if callable(fn):
                        found.append((f"{f.name}:{attr_name}", fn))
    return found


def _coerce_score(value: Any) -> Optional[float]:
    """The score in what a target returned. A text is the answer of the target, also "Passed", and no score."""
    return None if isinstance(to_single(value), str) else read_score(value)


def _invoke_target(fn: Callable[..., Any], row: Dict[str, Any]) -> Any:
    accepts_arg = True
    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        if not params:
            accepts_arg = False
    except (TypeError, ValueError):
        accepts_arg = True

    result = fn(row if row else {}) if accepts_arg else fn()
    if inspect.isawaitable(result):
        return asyncio.run(result)
    return result



def _new_row_entry(row: Mapping[str, Any], idx: int, *, from_platform: bool) -> Dict[str, Any]:
    """The report and upload entry of one row before its target runs: inputs and identity only."""
    entry: Dict[str, Any] = {
        str(k): to_json_value(v)
        for k, v in (row or {}).items()
        if str(k) not in _RESULT_KEYS and not (from_platform and str(k) == "trial_number")
    }
    if "row_index" not in entry:
        entry["row_index"] = idx
    if "row_id" not in entry and "example_id" not in entry:
        entry["row_id"] = str(entry.get("id") or f"row-{idx}")
    return entry


def _is_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value).strip())
    except ValueError:
        return False
    return True


def _upload_identity_error(entries: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """Why these rows cannot be uploaded, or None when each names its platform row.

    The server accepts only UUIDs. Checked before anything is sent, because an upload
    refused half-way leaves an unused dataset version behind.
    """
    bad: List[str] = []
    for idx, entry in enumerate(entries):
        ids = [entry[key] for key in ("row_id", "example_id") if entry.get(key)]
        invalid = [value for value in ids if not _is_uuid(value)]
        if invalid or not ids:
            bad.append(f"row {idx + 1}: {str(invalid[0])!r}" if invalid else f"row {idx + 1}: no row_id")
    if not bad:
        return None
    shown = ", ".join(bad[:3]) + (", ..." if len(bad) > 3 else "")
    return (
        f"{len(bad)} of {len(entries)} rows have no platform row UUID ({shown}). Uploaded results are "
        "attached to platform dataset rows: set each row's row_id to its row UUID in the dataset, or omit "
        "--dataset to run the rows of --dataset-id/--dataset-name, or run without --upload."
    )


def _platform_error_code(exc: BaseException, default: str) -> str:
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return "AUTH_FAILED"
    if status == 404:
        return "DATASET_NOT_FOUND"
    return default


def _upload_missing_results(
    client: Any, rows: Sequence[Mapping[str, Any]], upload_kwargs: Mapping[str, Any]
) -> Tuple[Dict[str, Any], int]:
    """Upload the rows a run has no result for yet. Return the upload and the number of rows left as they were.

    The server refuses a whole batch when one of its rows already has a result, and its
    run header does not name those rows, so the rows of a refused batch are sent one by one.
    """
    upload_rows = [
        {
            key: value
            for key, value in row.items()
            if key not in {"score", "scores", "passed"}
        }
        for row in rows
    ]
    uploaded: Dict[str, Any] = {}
    kept = 0
    batches = [upload_rows[start : start + 100] for start in range(0, len(upload_rows), 100)]
    while batches:
        batch = batches.pop(0)
        try:
            uploaded = dict(client.experiments.upload_results(batch, **upload_kwargs))
        except Exception as exc:  # noqa: BLE001 - every other error is raised
            if getattr(exc, "status_code", None) != 409 or "terminal run item" not in str(exc):
                raise
            if len(batch) == 1:
                kept += 1
            else:
                batches = [[row] for row in batch] + batches
    return uploaded, kept


def _read_run_header(client: Any, run_id: str) -> Mapping[str, Any]:
    """The platform's record of a run, or {} when it cannot be read. Used for links only."""
    read = getattr(client.experiments, "get_external_run", None)
    if not callable(read):
        return {}
    try:
        header = read(run_id)
    except Exception:  # noqa: BLE001 - the results are uploaded; only a link is missing
        return {}
    return header if isinstance(header, Mapping) else {}


def _normalize_trace_field(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _app_origin(app_url: str | None) -> str | None:
    """The web app's base URL, from a link into it such as the server's ``app_url``.

    Everything before ``/dashboard`` is kept, so an app served under a path works.
    """
    parsed = urlparse(app_url or "")
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    prefix, dashboard, _ = parsed.path.partition("/dashboard/")
    return f"{parsed.scheme}://{parsed.netloc}{prefix if dashboard else ''}".rstrip("/")


def _build_runner_trace_url(
    base_ui: str,
    *,
    trace_id: str | None = None,
    dataset_id: str | None = None,
    experiment_id: str | None = None,
    run_id: str | None = None,
    project_id: str | None = None,
) -> str | None:
    origin = (base_ui or "").strip().rstrip("/")
    if not origin:
        return None
    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    if trace_id:
        if project_id:
            return (
                f"{origin}/dashboard/observe/{quote(project_id, safe='')}"
                f"/trace/{quote(trace_id, safe='')}"
            )
        return f"{origin}/dashboard/observe/traces/{quote(trace_id, safe='')}"
    if experiment_id and dataset_id:
        url = (
            f"{origin}/dashboard/develop/experiment/{quote(experiment_id, safe='')}/traces"
            f"?datasetId={quote(dataset_id, safe='')}"
        )
        if run_id:
            url += f"&run={quote(run_id, safe='')}"
        return url
    if dataset_id and run_id:
        return (
            f"{origin}/dashboard/develop/{quote(dataset_id, safe='')}"
            f"?tab=experiments&run={quote(run_id, safe='')}"
        )
    if experiment_id:
        return f"{origin}/dashboard/develop/experiment/{quote(experiment_id, safe='')}/traces"
    if run_id:
        return f"{origin}/dashboard/develop/experiment/{quote(run_id, safe='')}/traces"
    return None


def _invoke_with_trace(
    fn: Callable[..., Any],
    row: dict[str, Any],
    *,
    run_id: str,
    row_id: str,
    label: str,
    enable_trace: bool,
) -> tuple[Any, str | None, str | None, Exception | None]:
    """Run one target row and return its output, trace_id, root_span_id and exception.

    The ids are those of a recorded trace, from OpenTelemetry or from the target.
    Without either there is no trace, so none are reported.
    """
    if not enable_trace:
        try:
            return _invoke_target(fn, row), None, None, None
        except Exception as err:  # noqa: BLE001
            return None, None, None, err

    trace_id: str | None = None
    root_span_id: str | None = None
    out: Any = None
    caught: Exception | None = None

    otel_trace: Any = None
    try:
        otel_trace = importlib.import_module("opentelemetry.trace")
    except ImportError:
        otel_trace = None

    if otel_trace is not None:
        tracer = otel_trace.get_tracer("fi.experiments.runner")
        with tracer.start_as_current_span("fi.experiment.trial") as span:
            if hasattr(span, "set_attribute"):
                span.set_attribute("fi.experiment.run_id", run_id)
                span.set_attribute("fi.experiment.row_id", row_id)
                span.set_attribute("fi.experiment.label", label)
            ctx = span.get_span_context() if hasattr(span, "get_span_context") else None
            if ctx is not None and getattr(ctx, "is_valid", False) and getattr(ctx, "trace_id", 0):
                trace_id = f"{int(ctx.trace_id):032x}"
                if getattr(ctx, "span_id", 0):
                    root_span_id = f"{int(ctx.span_id):016x}"
            try:
                out = _invoke_target(fn, row)
            except Exception as err:  # noqa: BLE001
                caught = err
                if hasattr(span, "record_exception"):
                    span.record_exception(err)
    else:
        try:
            out = _invoke_target(fn, row)
        except Exception as err:  # noqa: BLE001
            caught = err

    if isinstance(out, dict):
        explicit_tid = _normalize_trace_field(out.get("trace_id"))
        explicit_sid = _normalize_trace_field(out.get("root_span_id") or out.get("span_id"))
        if explicit_tid and explicit_tid.replace("-", "").lower() != trace_id:
            # The target's own trace: the runner's span is not in it.
            trace_id = explicit_tid
            root_span_id = explicit_sid
    return out, trace_id, root_span_id, caught


def _emit_error(code: str, message: str, exit_code: int) -> int:
    payload = {"error": {"code": code, "message": message, "exit_code": exit_code}}
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()
    return exit_code


def _run_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.help_all:
        parser.parse_args(["run", "--help"])
        return 0
    try:
        _load_env_file(args.env_file, no_env_file=bool(args.no_env_file))
    except FileNotFoundError as exc:
        return _emit_error("INVALID_ENV_FILE", str(exc), 2)
    except Exception as exc:
        return _emit_error("INVALID_ENV_FILE", str(exc), 2)

    if args.limit is not None and args.limit < 1:
        return _emit_error("INVALID_LIMIT", "--limit must be a positive integer", 2)
    if args.fail_under is not None and not math.isfinite(args.fail_under):
        return _emit_error("INVALID_FAIL_UNDER", "--fail-under must be a finite number", 2)
    # A rate above 1.0 never fails the run, and callers use that to accept any number of errors.
    if args.max_error_rate is not None and not args.max_error_rate >= 0.0:
        return _emit_error("INVALID_MAX_ERROR_RATE", "--max-error-rate must be a number from 0.0 to 1.0", 2)

    platform_client: Any = None
    from_platform = not args.dataset and bool(args.dataset_id or args.dataset_name)
    resolved_dataset_id: Optional[str] = args.dataset_id
    try:
        if args.dataset:
            rows = _load_dataset(args.dataset)[: args.limit]
        elif args.dataset_id:
            from fi.platform import Client

            platform_client = Client()
            rows = _load_platform_dataset(platform_client, args.dataset_id, limit=args.limit)
        elif args.dataset_name:
            from fi.platform import Client

            platform_client = Client()
            resolved_dataset_id = _resolve_dataset_name_for_upload(
                platform_client, args.dataset_name
            )
            rows = _load_platform_dataset(platform_client, resolved_dataset_id, limit=args.limit)
        else:
            rows = _load_dataset(None)
    except FileNotFoundError as exc:
        return _emit_error("DATASET_NOT_FOUND", str(exc), 2)
    except ValueError as exc:
        if args.dataset_name and not args.dataset and not args.dataset_id:
            code = "DATASET_NOT_FOUND" if "not found" in str(exc).lower() else "INVALID_DATASET"
            return _emit_error(code, str(exc), 2)
        code = "DATASET_FETCH_FAILED" if args.dataset_id and not args.dataset else "INVALID_DATASET"
        return _emit_error(code, str(exc), 2)
    except Exception as exc:
        code = _platform_error_code(exc, "DATASET_FETCH_FAILED") if from_platform else "INVALID_DATASET"
        return _emit_error(code, str(exc), 2)
    if not rows:
        source = args.dataset or args.dataset_id or args.dataset_name
        return _emit_error("EMPTY_DATASET", f"dataset has no rows: {source}", 2)

    try:
        with contextlib.redirect_stdout(sys.stderr):
            targets = _discover_targets(args.target)
    except FileNotFoundError as exc:
        return _emit_error("NOT_FOUND", str(exc), 2)
    except Exception as exc:
        return _emit_error("IMPORT_FAILED", str(exc), 3)

    if args.filter:
        targets = [(lbl, fn) for lbl, fn in targets if args.filter in lbl]
    if not targets:
        return _emit_error("NOT_FOUND", f"no evaluation targets discovered for {args.target}", 2)

    uploading = bool(args.upload and not args.no_upload)
    attach_run_id: Optional[str] = args.run_id or args.resume
    if uploading and (attach_run_id or args.dataset_id or args.dataset_name):
        identity_error = _upload_identity_error(
            [_new_row_entry(row, idx, from_platform=from_platform) for idx, row in enumerate(rows)]
        )
        if identity_error:
            return _emit_error("INVALID_ROW_IDS", identity_error, 2)

    runs_out: List[Dict[str, Any]] = []
    worst = 0

    for label, fn in targets:
        # An upload creates the run under this id, and the spans below carry it: the
        # platform lists a trace under a run only when its root span names that run.
        run_id = attach_run_id or (
            str(uuid.uuid4()) if uploading else f"local-{uuid.uuid4().hex[:12]}"
        )
        completed = 0
        failed = 0
        skipped = 0
        unscored = 0  # completed rows with a score that is not finite
        no_verdict = 0  # completed rows with a "score" or "passed" that says nothing, such as None
        scores: List[float] = []
        row_results: List[Dict[str, Any]] = []
        enable_trace = not bool(args.no_trace)
        for idx, row in enumerate(rows):
            started = time.perf_counter()
            row_entry = _new_row_entry(row, idx, from_platform=from_platform)
            row_id_str = str(row_entry.get("row_id") or row_entry.get("example_id") or f"row-{idx}")
            # stdout holds only the JSON report, so what a target prints goes to stderr.
            with contextlib.redirect_stdout(sys.stderr):
                out, row_trace_id, row_span_id, row_exc = _invoke_with_trace(
                    fn,
                    row,
                    run_id=run_id,
                    row_id=row_id_str,
                    label=label,
                    enable_trace=enable_trace,
                )
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            if row_trace_id:
                row_entry["trace_id"] = row_trace_id
            if row_span_id:
                row_entry["root_span_id"] = row_span_id
            if isinstance(out, BaseException):
                # asyncio.gather(..., return_exceptions=True) gives an exception as a value.
                row_exc = out
            if row_exc is None:
                status, error, _ = returned_status(out)
                has_answer = status == "completed"
                score = _coerce_score(out) if has_answer else None
                if score is not None and not math.isfinite(score):
                    # A NaN mean is never below --fail-under, so such a score fails the gate by itself.
                    # The target did its work: the row keeps its output, also in an upload.
                    row_entry["score_error"] = f"score is not a finite number: {score}"
                    unscored += 1
                    score = None
                elif has_answer and score is None and isinstance(out, dict) and not out.keys().isdisjoint(("score", "passed")):
                    no_verdict += 1
                if score is not None:
                    scores.append(score)
                completed += has_answer
                skipped += status == "skipped"
                failed += status == "failed"
                row_entry["status"] = status
                if error is not None:
                    row_entry["error"] = error
                row_entry["latency_ms"] = latency_ms
                if isinstance(out, dict):
                    if "output" in out:
                        row_entry["output"] = to_json_value(out["output"])
                    elif "response" in out:
                        row_entry["output"] = to_json_value(out["response"])
                    elif "result" in out:
                        row_entry["output"] = to_json_value(out["result"])
                    else:
                        row_entry["output"] = to_json_value(out)
                    passed = read_verdict(out.get("passed"))
                    if passed is not None and has_answer and "score_error" not in row_entry:
                        row_entry["passed"] = passed
                else:
                    row_entry["output"] = to_json_value(out)
                if score is not None:
                    row_entry["score"] = score
                # A target that gives "passed" without a verdict, such as None or "N/A", did not say that the row passed.
                if "passed" not in row_entry and score is not None and not (isinstance(out, dict) and "passed" in out):
                    threshold = args.fail_under if args.fail_under is not None else 0.5
                    row_entry["passed"] = score >= threshold
            else:
                failed += 1
                row_entry["status"] = "failed"
                row_entry["error"] = exception_text(row_exc)
                row_entry["latency_ms"] = latency_ms
            row_results.append(row_entry)

        trials = len(rows)
        # Without a score there is no mean, and --fail-under cannot pass (see "missing" below).
        mean_score = (sum(scores) / len(scores)) if scores else None
        error_rate = ((failed + unscored + no_verdict) / trials) if trials > 0 else 0.0

        gate_code = 0
        gate_text: Dict[str, Any] = {}
        missing = trials - len(scores) if args.fail_under is not None else 0
        if missing:
            # The mean cannot show these rows, whether the target crashed, an evaluator failed or no score was given.
            text = f"{missing} of {trials} rows {'has' if missing == 1 else 'have'} no score"
            allowed = "" if args.max_error_rate is None else f"--max-error-rate {args.max_error_rate:g} allows"
            if missing / trials > (args.max_error_rate or 0.0):
                gate_text["reasons"] = [f"{text}, {f'more than {allowed}, ' if allowed else ''}so --fail-under cannot pass"]
            elif not scores:
                gate_text["reasons"] = [f"{text}, so --fail-under has nothing to judge"]
            else:
                left_out = "was" if missing == 1 else "were"
                gate_text["note"] = f"{text} and {left_out} left out of the mean that --fail-under judged, as {allowed}"
            if not args.as_json:  # a program that asks for JSON finds the text in the report
                print(f"{label}: {gate_text.get('note') or gate_text['reasons'][0]}", file=sys.stderr, flush=True)
        if "reasons" in gate_text:
            gate_code = 5
        elif args.fail_under is not None and mean_score is not None and mean_score < args.fail_under:
            gate_code = 1
        elif args.max_error_rate is not None and error_rate > args.max_error_rate:
            gate_code = 5
        elif failed + unscored > 0 and args.max_error_rate is None:
            gate_code = 5
        has_gate = args.fail_under is not None or args.max_error_rate is not None
        if args.fail_under is None and not args.as_json:
            verdicts = [entry.get("passed") for entry in row_results]
            print(
                f"{label}: {'' if has_gate else 'no gate was set. '}{verdicts.count(True)} of {trials} rows passed, "
                f"{verdicts.count(False)} failed, {verdicts.count(None)} without a result",
                file=sys.stderr, flush=True,
            )

        if gate_code == 1 or (gate_code == 5 and worst == 0):
            worst = gate_code

        url: Optional[str] = None
        trace_url: str | None = None
        uploaded_experiment_id: str | None = None
        uploaded_project_id: str | None = os.environ.get("FI_PROJECT_ID") or None
        ui_origin_for_traces: str | None = None
        run_app_url: str | None = None
        url_note: Optional[str] = "local run" if args.no_upload else None
        upload_failed = False
        wait_failed = False
        if uploading:
            upload_dataset_id = resolved_dataset_id or args.dataset_id or args.dataset_name
            if not upload_dataset_id and not attach_run_id:
                upload_failed = True
                url_note = "upload failed: --dataset-id or --dataset-name is required"
            elif not (os.environ.get("FI_API_KEY") and os.environ.get("FI_SECRET_KEY")):
                upload_failed = True
                url_note = "upload failed: FI_API_KEY and FI_SECRET_KEY required"
            else:
                try:
                    if platform_client is None:
                        from fi.platform import Client

                        platform_client = Client()
                    if args.dataset_name and not resolved_dataset_id and not attach_run_id:
                        upload_dataset_id = _resolve_dataset_name_for_upload(
                            platform_client, args.dataset_name
                        )
                    upload_kwargs: Dict[str, Any] = {"run_id": run_id}
                    if attach_run_id:
                        # Creating a run under an id that exists is a 409.
                        upload_kwargs["create"] = False
                    else:
                        upload_kwargs["dataset_id"] = upload_dataset_id
                        upload_kwargs["name"] = args.name or label
                    if args.experiment_id:
                        upload_kwargs["experiment_id"] = args.experiment_id
                    kept_rows = 0
                    if args.resume and not args.run_id:
                        uploaded, kept_rows = _upload_missing_results(
                            platform_client, row_results, upload_kwargs
                        )
                    else:
                        uploaded = dict(
                            platform_client.experiments.upload_results(
                                [
                                    {
                                        key: value
                                        for key, value in row.items()
                                        if key not in {"score", "scores", "passed"}
                                    }
                                    for row in row_results
                                ],
                                **upload_kwargs,
                            )
                        )
                    if attach_run_id and not uploaded.get("app_url"):
                        header = _read_run_header(platform_client, run_id)
                        for key in ("app_url", "dataset_id", "experiment_id"):
                            if header.get(key) and not uploaded.get(key):
                                uploaded[key] = header[key]
                        upload_dataset_id = uploaded.get("dataset_id") or upload_dataset_id
                    if uploaded.get("run_id"):
                        run_id = str(uploaded["run_id"])
                    if uploaded.get("experiment_id"):
                        uploaded_experiment_id = str(uploaded["experiment_id"]).strip() or None
                    if uploaded.get("project_id"):
                        uploaded_project_id = (
                            str(uploaded["project_id"]).strip() or uploaded_project_id
                        )
                    base_ui = get_base_url().rstrip("/")
                    run_app_url = _normalize_trace_field(uploaded.get("app_url"))
                    # FI_BASE_URL is the API, which serves no dashboard pages on a
                    # self-hosted stack: it is only the last resort for a link.
                    ui_origin_for_traces = (
                        os.environ.get("FI_APP_URL") or _app_origin(run_app_url) or base_ui
                    ).rstrip("/")
                    # The API returns the canonical app URL.  It may point at a
                    # different UI origin/path than FI_BASE_URL, so preserve it
                    # verbatim instead of constructing an API-host dashboard URL.
                    url = run_app_url
                    if not url and upload_dataset_id:
                        url = f"{base_ui}/dashboard/datasets/{upload_dataset_id}/experiments/{run_id}"
                    explicit_trace_url = _normalize_trace_field(
                        uploaded.get("trace_url") or run_app_url
                    )
                    trace_url = explicit_trace_url or _build_runner_trace_url(
                        ui_origin_for_traces,
                        dataset_id=upload_dataset_id,
                        experiment_id=uploaded_experiment_id,
                        run_id=run_id,
                    )
                    url_note = (
                        f"{kept_rows} of {len(row_results)} rows already had a result in run {run_id} and keep it"
                        if kept_rows
                        else None
                    )
                except Exception as exc:
                    upload_failed = True
                    url_note = f"upload failed: {type(exc).__name__}: {exc}"

            if args.wait and not upload_failed:
                # Separate from the upload: the results are stored whatever happens here.
                try:
                    platform_client.experiments.upload_results(
                        [], run_id=run_id, create=False, wait=True
                    )
                except Exception as exc:
                    wait_failed = True
                    url_note = (
                        f"results uploaded to run {run_id}, but waiting for it failed: "
                        f"{type(exc).__name__}: {exc}"
                    )

        if upload_failed or (wait_failed and gate_code == 0):
            gate_code = 5
            if worst == 0:
                worst = gate_code

        if ui_origin_for_traces is None and os.environ.get("FI_APP_URL"):
            ui_origin_for_traces = os.environ["FI_APP_URL"].rstrip("/")

        trace_ids: list[str] = []
        seen_trace_ids: set[str] = set()
        traces_out: list[dict[str, Any]] = []
        for entry in row_results:
            tid = _normalize_trace_field(entry.get("trace_id"))
            if not tid:
                continue
            row_project_id = (
                _normalize_trace_field(entry.get("project_id")) or uploaded_project_id
            )
            row_trace_url: str | None = None
            if not row_project_id and _app_origin(run_app_url):
                # The app's page for one trace needs the trace's project. Without
                # it, link to the run, whose panel lists the run's traces.
                row_trace_url = run_app_url
            elif ui_origin_for_traces:
                row_trace_url = _build_runner_trace_url(
                    ui_origin_for_traces,
                    trace_id=tid,
                    project_id=row_project_id,
                )
            if row_trace_url:
                entry["trace_url"] = row_trace_url
            if tid not in seen_trace_ids:
                seen_trace_ids.add(tid)
                trace_ids.append(tid)
            traces_out.append(
                {
                    "row_id": str(entry.get("row_id") or entry.get("example_id") or ""),
                    "trace_id": tid,
                    "root_span_id": entry.get("root_span_id"),
                    "trace_url": row_trace_url,
                }
            )

        run_record: Dict[str, Any] = {
            "label": label,
            "run_id": run_id,
            "name": args.name or label,
            "status": "completed" if failed + unscored == 0 and not upload_failed else "failed",
            "url": url,
            "trace_url": trace_url,
            "trace_ids": trace_ids,
            "traces": traces_out,
            "url_note": url_note,
            "journal_dir": None,
            "rows": row_results,
            "summary": {
                "trials": trials,
                "completed": completed,
                "failed": failed,
                "skipped": skipped,
                "mean_score": None if mean_score is None else round(mean_score, 6),
            },
            "gate": {
                "exit_code": gate_code,
                # Without a gate, True says only that the exit code is 0.
                "passed": gate_code == 0,
                "configured": has_gate,
                **gate_text,
            },
        }
        if args.dataset_name:
            run_record["dataset_name"] = args.dataset_name
        if args.dataset_id:
            run_record["dataset_id"] = args.dataset_id
        if args.experiment_id:
            run_record["experiment_id"] = args.experiment_id
        runs_out.append(run_record)

    if uploading and any(
        "score" in entry or "passed" in entry for run in runs_out for entry in run["rows"]
    ):
        # stderr: stdout holds only the JSON report.
        print(_LOCAL_SCORES_NOTE, file=sys.stderr, flush=True)

    report = {"exit_code": worst, "runs": runs_out}
    sys.stdout.write(json.dumps(report) + "\n")
    sys.stdout.flush()
    return worst


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = _build_parser()
    if "--help-all" in raw:
        # Handle `python -m fi.experiments run --help-all` directly without requiring TARGET.
        if raw and raw[0] == "run":
            parser.parse_args(["run", "--help"])
            return 0
        parser.parse_args(["--help"])
        return 0
    args = parser.parse_args(raw)
    if args.subcommand == "run":
        return _run_command(args, parser)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
