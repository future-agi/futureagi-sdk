"""`futureagi-py evals run` CLI command: execute eval templates over a dataset and report scores + summary."""

from __future__ import annotations

import argparse
import json
import sys
import warnings
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:
    from fi.platform import Client


def _build_client(args: argparse.Namespace) -> Client:
    factory = getattr(args, "_platform_client_factory", None)
    if callable(factory):
        return factory()
    from fi.platform import Client

    return Client()


def _say(kind: str, text: str) -> None:
    """Write a message of the Python client to stderr, with the options of this command."""
    text = text.replace("timeout_s", "--timeout")
    if any(word in text for word in ("mapping", "params", "config=")):
        text += (' In this command they stand in --config, as JSON: --config \'{"mapping": {"<input>": "<column>"}, '
                 '"params": {"<setting>": "<value>"}}\'.')
    sys.stderr.write(f"{kind}: {text}\n")


def _verdict(row: Any, name: str) -> str:
    if row.passed[name] is not None:
        return "PASS" if row.passed[name] else "FAIL"
    return "NO RESULT" if row.errors[name] else "SKIPPED"


def _cmd_run(args: argparse.Namespace) -> int:
    config: Optional[Dict[str, Any]] = None
    if args.config:
        try:
            parsed = json.loads(args.config)
            if not isinstance(parsed, dict):
                raise ValueError("--config must be a JSON object")
            config = parsed
        except ValueError as exc:
            sys.stderr.write(f"error: invalid --config JSON: {exc}\n")
            return 2

    if args.fail_under is not None and (not 0 <= args.fail_under <= 1 or args.no_wait):
        sys.stderr.write("error: --fail-under requires a value in [0, 1] and a completed run\n")
        return 2
    from fi.platform import APIError, EvalRunError, ScoreTracesError

    client = _build_client(args)
    failure = None
    try:
        # Without this they come with the path and the line of this file.
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", UserWarning)
            try:
                result = client.evals.run(
                    dataset=args.dataset,
                    eval_templates=args.eval,
                    config=config,
                    model=args.model,
                    wait=not args.no_wait,
                    timeout_s=args.timeout,
                    poll_interval_s=args.poll_interval,
                    pass_threshold=args.pass_threshold,
                )
            except (EvalRunError, ScoreTracesError, APIError, ValueError) as exc:
                failure = exc
    finally:
        if not callable(getattr(args, "_platform_client_factory", None)):
            client.close()
    for warning in caught:
        if issubclass(warning.category, UserWarning):
            _say("warning", str(warning.message))
        else:
            warnings.warn_explicit(warning.message, warning.category, warning.filename, warning.lineno)
    if failure is not None:
        _say("error", str(failure))
        return 1

    if args.json:
        sys.stdout.write(json.dumps(result.to_dict(), indent=2, sort_keys=True) + "\n")
    else:
        s = result.summary
        sys.stdout.write(
            f"Dataset: {result.dataset_name or result.dataset_id} ({result.dataset_id})\n"
            f"Status:  {result.status}\n"
            f"Summary: {s.passed}/{s.total_rows} passed, {s.failed} failed, {s.pending} pending"
            f"{f', {s.no_result} without a result' if s.no_result else ''}{f', {s.skipped} skipped' if s.skipped else ''} "
            f"(pass_rate={'-' if s.pass_rate is None else f'{s.pass_rate:.1%}'})\n"
        )
        for name, stats in s.per_eval.items():
            avg = stats["average_score"]
            avg_s = f"{avg:.3f}" if avg is not None else "-"
            others = "".join(f" {key}={stats[key]}" for key in ("no_result", "skipped") if stats[key])
            sys.stdout.write(
                f"  - {name}: passed={stats['passed']} failed={stats['failed']} "
                f"pending={stats['pending']}{others} avg_score={avg_s}\n"
            )
        for row in result.rows:
            cols = ", ".join(
                f"{name}={row.scores[name] if row.scores[name] is not None else row.results[name]}({_verdict(row, name)})"
                for name in result.eval_names
            )
            sys.stdout.write(f"  row[{row.row_index}] ({row.row_id}): {cols}\n")
    if result.error:
        _say("error", result.error)

    if args.no_wait:
        return 0
    # A row without a result counts against the gate. A row that every evaluator skipped does not.
    counted = result.summary.total_rows - result.summary.skipped
    if result.status not in ("completed", "partial") or not counted or result.summary.pending:
        return 1
    minimum = args.fail_under if args.fail_under is not None else 1.0
    if result.summary.no_result:
        share = f"{result.summary.passed} of {counted} rows passed ({result.summary.passed / counted:.1%})"
        _say("gate", f"rows without a result count as not passed: {share}, and {minimum:.1%} are needed")
    return int(result.summary.passed / counted < minimum)


def register(subparsers: argparse._SubParsersAction) -> None:
    evals_parser = subparsers.add_parser("evals", help="run evaluations on datasets and traces")
    commands = evals_parser.add_subparsers(dest="evals_command", metavar="ACTION")

    p = commands.add_parser("run", help="run eval templates over a dataset and print per-row scores and summary")
    p.add_argument("--dataset", required=True, help="dataset id (UUID) or exact dataset name")
    p.add_argument(
        "--eval",
        action="append",
        required=True,
        metavar="TEMPLATE",
        help="eval template name (repeat --eval for multiple templates)",
    )
    p.add_argument("--model", default=None, help="optional judge model name")
    p.add_argument(
        "--config",
        default=None,
        help='optional JSON object with settings of the evaluation; "mapping" gives the inputs their columns and "params" '
        'their values, for example {"mapping": {"output": "answer"}, "params": {"strict": true}}',
    )
    p.add_argument("--timeout", type=float, default=120.0, help="polling timeout in seconds (default: 120)")
    p.add_argument("--poll-interval", type=float, default=2.0, help="poll interval in seconds (default: 2)")
    p.add_argument("--pass-threshold", type=float, default=None, help="numeric score threshold for pass/fail")
    p.add_argument(
        "--fail-under",
        type=float,
        default=None,
        help="exit 1 if a smaller share of the rows passed (0..1, default: 1); rows without a result count as not passed, "
        "skipped rows are left out",
    )
    p.add_argument("--no-wait", action="store_true", help="start evals without polling for completion")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(handler=_cmd_run)
