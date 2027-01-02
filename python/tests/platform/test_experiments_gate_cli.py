"""Tests for `futureagi-py experiments gate` CLI subcommand."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from typing import Any, Dict, List, Tuple

from fi._cli.main import build_parser


class _FakeTransport:
    def __init__(self, response: Any) -> None:
        self.calls: List[Tuple[str, str, Any]] = []
        self._response = response

    def raw(self, method: str, path: str, *, query=None, body=None, unwrap=None, options=None):
        self.calls.append((method, path, body))
        if callable(self._response):
            return self._response(method, path, body)
        return self._response


class _FakeClient:
    def __init__(self, response: Any) -> None:
        self._transport = _FakeTransport(response)
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _run_cli(argv: List[str], response: Any) -> Tuple[int, str, str, _FakeClient]:
    parser = build_parser()
    args = parser.parse_args(argv)
    client = _FakeClient(response)
    args._platform_client_factory = lambda: client
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = int(args.handler(args))
    return code, out.getvalue(), err.getvalue(), client


def test_experiments_gate_passes_and_sends_policy_payload():
    response = {
        "status": True,
        "result": {
            "baseline_run_id": "11111111-1111-1111-1111-111111111111",
            "candidate_run_id": "22222222-2222-2222-2222-222222222222",
            "metric_id": "33333333-3333-3333-3333-333333333333",
            "release_gate": {
                "verdict": "pass",
                "expected_count": 5,
                "comparable_count": 5,
                "regression_count": 0,
                "blockers": [],
            },
        },
    }
    code, out, err, client = _run_cli(
        [
            "experiments",
            "gate",
            "--baseline-run-id",
            "11111111-1111-1111-1111-111111111111",
            "--candidate-run-id",
            "22222222-2222-2222-2222-222222222222",
            "--metric-id",
            "33333333-3333-3333-3333-333333333333",
            "--passing-score",
            "0.8",
            "--max-regressions",
            "1",
            "--critical-case",
            "44444444-4444-4444-4444-444444444444:2",
            "--split-name",
            "held_out",
            "--metadata-equals",
            '{"env":"prod"}',
        ],
        response,
    )

    assert code == 0
    assert err == ""
    assert "Verdict:     PASS" in out
    assert "Comparable:  5/5" in out
    assert len(client._transport.calls) == 1
    method, path, body = client._transport.calls[0]
    assert method == "POST"
    assert path == "/model-hub/experiment-runs/compare/"
    assert body == {
        "baseline_run_id": "11111111-1111-1111-1111-111111111111",
        "candidate_run_id": "22222222-2222-2222-2222-222222222222",
        "metric_id": "33333333-3333-3333-3333-333333333333",
        "higher_is_better": True,
        "passing_score": 0.8,
        "split_name": "held_out",
        "metadata_equals": {"env": "prod"},
        "release_gate": {
            "max_regressions": 1,
            "critical_cases": [
                {
                    "example_id": "44444444-4444-4444-4444-444444444444",
                    "trial_number": 2,
                }
            ],
        },
    }


def test_experiments_gate_fails_on_newly_failing_and_unmatched_cases():
    response = {
        "status": True,
        "result": {
            "release_gate": {
                "verdict": "fail",
                "expected_count": 4,
                "comparable_count": 3,
                "regression_count": 1,
                "blockers": [
                    {
                        "code": "regression_limit_exceeded",
                        "example_id": "55555555-5555-5555-5555-555555555555",
                        "trial_number": 1,
                    },
                    {
                        "code": "missing",
                        "example_id": "66666666-6666-6666-6666-666666666666",
                        "trial_number": 1,
                    },
                ],
            }
        },
    }
    code, out, err, _client = _run_cli(
        [
            "experiments",
            "gate",
            "--baseline-run-id",
            "11111111-1111-1111-1111-111111111111",
            "--candidate-run-id",
            "22222222-2222-2222-2222-222222222222",
            "--metric-id",
            "33333333-3333-3333-3333-333333333333",
        ],
        response,
    )

    assert code == 1
    assert err == ""
    assert "Verdict:     FAIL" in out
    assert "regression_limit_exceeded [55555555-5555-5555-5555-555555555555:1]" in out
    assert "missing [66666666-6666-6666-6666-666666666666:1]" in out


def test_experiments_gate_json_output_preserves_fail_exit_code():
    response = {
        "status": True,
        "result": {
            "release_gate": {
                "verdict": "fail",
                "expected_count": 2,
                "comparable_count": 1,
                "regression_count": 0,
                "blockers": [{"code": "missing"}],
            }
        },
    }
    code, out, err, _client = _run_cli(
        [
            "experiments",
            "gate",
            "--baseline-run-id",
            "11111111-1111-1111-1111-111111111111",
            "--candidate-run-id",
            "22222222-2222-2222-2222-222222222222",
            "--metric-id",
            "33333333-3333-3333-3333-333333333333",
            "--json",
        ],
        response,
    )

    assert code == 1
    assert err == ""
    parsed: Dict[str, Any] = json.loads(out)
    assert parsed["release_gate"]["verdict"] == "fail"


def test_experiments_gate_fails_closed_when_release_gate_missing():
    code, _out, err, _client = _run_cli(
        [
            "experiments",
            "gate",
            "--baseline-run-id",
            "11111111-1111-1111-1111-111111111111",
            "--candidate-run-id",
            "22222222-2222-2222-2222-222222222222",
            "--metric-id",
            "33333333-3333-3333-3333-333333333333",
        ],
        {"status": True, "result": {}},
    )

    assert code == 1
    assert "missing release_gate verdict" in err


def test_experiments_gate_rejects_invalid_cli_args_without_api_call():
    for extra in (
        ["--max-regressions", "-1"],
        ["--critical-case", "missing-trial"],
        ["--metadata-equals", "not-json"],
    ):
        code, _out, err, client = _run_cli(
            [
                "experiments",
                "gate",
                "--baseline-run-id",
                "11111111-1111-1111-1111-111111111111",
                "--candidate-run-id",
                "22222222-2222-2222-2222-222222222222",
                "--metric-id",
                "33333333-3333-3333-3333-333333333333",
                *extra,
            ],
            {},
        )
        assert code == 2
        assert err.startswith("error:")
        assert client._transport.calls == []
