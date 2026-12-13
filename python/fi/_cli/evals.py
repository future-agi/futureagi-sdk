"""`futureagi evals run` CLI command: execute eval templates over a dataset and report scores + summary."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable, Dict, Optional

from fi.platform import APIError, Client, EvalRunError, ScoreTracesError


def _build_client(args: argparse.Namespace) -> Client:
    factory = getattr(args, "_platform_client_factory", None)
    if callable(factory):
        return factory()
    return Client()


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

    client = _build_client(args)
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
        sys.stderr.write(f"error: {exc}\n")
        return 1
    finally:
        if not callable(getattr(args, "_platform_client_factory", None)):
            client.close()

    if args.json:
        sys.stdout.write(json.dumps(result.to_dict(), indent=2, sort_keys=True) + "\n")
    else:
        s = result.summary
        sys.stdout.write(
            f"Dataset: {result.dataset_name or result.dataset_id} ({result.dataset_id})\n"
            f"Status:  {result.status}\n"
            f"Summary: {s.passed}/{s.total_rows} passed, {s.failed} failed, {s.pending} pending "
            f"(pass_rate={s.pass_rate:.1%})\n"
        )
        for name, stats in s.per_eval.items():
            avg = stats["average_score"]
            avg_s = f"{avg:.3f}" if avg is not None else "-"
            sys.stdout.write(
                f"  - {name}: passed={stats['passed']} failed={stats['failed']} "
                f"pending={stats['pending']} avg_score={avg_s}\n"
            )
        for row in result.rows:
            cols = ", ".join(
                f"{name}={row.scores[name] if row.scores[name] is not None else row.results[name]}"
                f"({'PASS' if row.passed[name] is True else ('FAIL' if row.passed[name] is False else 'PENDING')})"
                for name in result.eval_names
            )
            sys.stdout.write(f"  row[{row.row_index}] ({row.row_id}): {cols}\n")

    if not args.no_wait and result.status != "completed":
        return 1
    if args.fail_under is not None:
        if result.summary.pass_rate < args.fail_under:
            return 1
        return 0
    if result.summary.failed > 0:
        return 1
    return 0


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
    p.add_argument("--config", default=None, help="optional JSON object for eval template config")
    p.add_argument("--timeout", type=float, default=120.0, help="polling timeout in seconds (default: 120)")
    p.add_argument("--poll-interval", type=float, default=2.0, help="poll interval in seconds (default: 2)")
    p.add_argument("--pass-threshold", type=float, default=None, help="numeric score threshold for pass/fail")
    p.add_argument("--fail-under", type=float, default=None, help="exit 1 if pass_rate is below this value (0..1)")
    p.add_argument("--no-wait", action="store_true", help="start evals without polling for completion")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(handler=_cmd_run)
