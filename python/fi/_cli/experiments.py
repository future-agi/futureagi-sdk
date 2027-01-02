"""`futureagi-py experiments gate` CLI command: fail CI on newly failing or unmatched cases."""

from __future__ import annotations

import argparse
import json
import math
import sys
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

if TYPE_CHECKING:
    from fi.platform import Client


def _build_client(args: argparse.Namespace) -> Client:
    factory = getattr(args, "_platform_client_factory", None)
    if callable(factory):
        return factory()
    from fi.platform import Client

    return Client()


def _parse_critical_cases(raw_cases: Optional[List[str]]) -> List[Dict[str, Any]]:
    cases: List[Dict[str, Any]] = []
    seen: set[Tuple[str, int]] = set()
    for raw in raw_cases or []:
        text = str(raw).strip()
        if ":" not in text:
            raise ValueError(
                f"invalid --critical-case {raw!r}: expected '<example_id>:<trial_number>'"
            )
        example_id, trial_str = text.rsplit(":", 1)
        example_id = example_id.strip()
        if not example_id:
            raise ValueError(
                f"invalid --critical-case {raw!r}: example_id must not be empty"
            )
        try:
            trial_number = int(trial_str.strip())
        except ValueError as exc:
            raise ValueError(
                f"invalid --critical-case {raw!r}: trial_number must be a positive integer"
            ) from exc
        if trial_number < 1:
            raise ValueError(
                f"invalid --critical-case {raw!r}: trial_number must be >= 1"
            )
        key = (example_id, trial_number)
        if key in seen:
            raise ValueError(f"duplicate --critical-case {raw!r}")
        seen.add(key)
        cases.append({"example_id": example_id, "trial_number": trial_number})
    return cases


def _extract_result(response: Any) -> Dict[str, Any]:
    if isinstance(response, dict):
        result = response.get("result")
        if isinstance(result, dict):
            return result
        return response
    return {}


def _cmd_gate(args: argparse.Namespace) -> int:
    if args.max_regressions < 0:
        sys.stderr.write("error: --max-regressions must be >= 0\n")
        return 2

    if args.passing_score is not None and not math.isfinite(args.passing_score):
        sys.stderr.write("error: --passing-score must be a finite number\n")
        return 2

    try:
        critical_cases = _parse_critical_cases(args.critical_case)
    except ValueError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    metadata_equals: Optional[Dict[str, Any]] = None
    if args.metadata_equals:
        try:
            parsed = json.loads(args.metadata_equals)
            if not isinstance(parsed, dict):
                raise ValueError("--metadata-equals must be a JSON object")
            metadata_equals = parsed
        except ValueError as exc:
            sys.stderr.write(f"error: invalid --metadata-equals JSON: {exc}\n")
            return 2

    payload: Dict[str, Any] = {
        "baseline_run_id": args.baseline_run_id,
        "candidate_run_id": args.candidate_run_id,
        "metric_id": args.metric_id,
        "higher_is_better": not args.lower_is_better,
        "release_gate": {
            "max_regressions": args.max_regressions,
            "critical_cases": critical_cases,
        },
    }
    if args.passing_score is not None:
        payload["passing_score"] = args.passing_score
    if args.split_name:
        payload["split_name"] = args.split_name
    if metadata_equals is not None:
        payload["metadata_equals"] = metadata_equals

    from fi.platform import APIError

    client = _build_client(args)
    try:
        raw_response = client._transport.raw(
            "POST",
            "/model-hub/experiment-runs/compare/",
            body=payload,
        )
    except (APIError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1
    finally:
        if not callable(getattr(args, "_platform_client_factory", None)):
            client.close()

    result = _extract_result(raw_response)
    gate = result.get("release_gate")
    if not isinstance(gate, dict):
        sys.stderr.write("error: response missing release_gate verdict\n")
        return 1

    verdict = gate.get("verdict")
    blockers = gate.get("blockers") or []
    passed = verdict == "pass"

    if args.json:
        sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(
            f"Verdict:     {str(verdict or 'unknown').upper()}\n"
            f"Baseline:    {args.baseline_run_id}\n"
            f"Candidate:   {args.candidate_run_id}\n"
            f"Metric:      {args.metric_id}\n"
            f"Comparable:  {gate.get('comparable_count', 0)}/{gate.get('expected_count', 0)}\n"
            f"Regressions: {gate.get('regression_count', 0)} (max {args.max_regressions})\n"
        )
        for blocker in blockers:
            if isinstance(blocker, dict):
                code = blocker.get("code", "blocker")
                example_id = blocker.get("example_id")
                trial = blocker.get("trial_number")
                detail = blocker.get("message") or blocker.get("reason") or ""
                loc = f" [{example_id}:{trial}]" if example_id else ""
                suffix = f": {detail}" if detail else ""
                sys.stdout.write(f"  - {code}{loc}{suffix}\n")
            else:
                sys.stdout.write(f"  - {blocker}\n")

    return 0 if passed else 1


def register(subparsers: argparse._SubParsersAction) -> None:
    exp_parser = subparsers.add_parser(
        "experiments",
        help="Compare persisted experiment runs and enforce CI release gates",
    )
    exp_sub = exp_parser.add_subparsers(dest="experiments_command", metavar="SUBCOMMAND")

    gate_parser = exp_sub.add_parser(
        "gate",
        help="Evaluate a release gate comparing a candidate run against a baseline run",
    )
    gate_parser.add_argument(
        "--baseline-run-id",
        required=True,
        help="Baseline persisted experiment run UUID",
    )
    gate_parser.add_argument(
        "--candidate-run-id",
        required=True,
        help="Candidate persisted experiment run UUID",
    )
    gate_parser.add_argument(
        "--metric-id",
        required=True,
        help="Evaluator metric UUID to gate on",
    )
    gate_parser.add_argument(
        "--passing-score",
        type=float,
        default=None,
        help="Optional score threshold required for pass classification",
    )
    gate_parser.add_argument(
        "--lower-is-better",
        action="store_true",
        default=False,
        help="Treat lower metric scores as better (default: higher is better)",
    )
    gate_parser.add_argument(
        "--max-regressions",
        type=int,
        default=0,
        help="Maximum allowed regressions before failing the gate (default: 0)",
    )
    gate_parser.add_argument(
        "--critical-case",
        action="append",
        default=None,
        help="Repeatable '<example_id>:<trial_number>' case that must not regress",
    )
    gate_parser.add_argument(
        "--split-name",
        default=None,
        help="Optional dataset split name selector",
    )
    gate_parser.add_argument(
        "--metadata-equals",
        default=None,
        help="Optional JSON object matching case metadata key/value pairs",
    )
    gate_parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit the comparison and release-gate report as JSON",
    )
    gate_parser.set_defaults(handler=_cmd_gate)
