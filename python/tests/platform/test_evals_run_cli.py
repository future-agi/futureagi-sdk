"""Unit tests for Python client.evals.run (sync & async) and CLI `futureagi evals run`."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List

import httpx
import pytest
from fi._cli import build_parser
from fi.platform import AsyncClient, Client, EvalRunError, EvalRunResult

DATASET_ID = "11111111-1111-1111-1111-111111111111"
TEMPLATE_JSON_ID = "22222222-2222-2222-2222-222222222222"
TEMPLATE_REL_ID = "33333333-3333-3333-3333-333333333333"
USER_EVAL_1 = "ue-1"
USER_EVAL_2 = "ue-2"


def _mock_dataset_eval_api(
    *,
    existing_evals: List[Dict[str, Any]] | None = None,
    stats_sequence: List[Dict[str, Any]] | None = None,
    rows: List[Dict[str, Any]] | None = None,
) -> tuple[Callable[[httpx.Request], httpx.Response], List[tuple[str, str]]]:
    calls: List[tuple[str, str]] = []
    existing = list(existing_evals or [])
    stats_seq = list(
        stats_sequence
        or [
            {"status": "running", "pending": 2},
            {"status": "completed", "pending": 0},
        ]
    )
    stats_idx = 0
    table_rows = rows if rows is not None else [
        {
            "id": "row-1",
            "cells": [
                {"column_id": "col-json", "value": {"status": "completed", "result": "Passed", "score": 1.0}},
                {"column_id": "col-rel", "value": {"status": "completed", "result": "Passed", "score": 0.9}},
            ],
        },
        {
            "id": "row-2",
            "cells": [
                {"column_id": "col-json", "value": {"status": "completed", "result": "Failed", "score": 0.0}},
                {"column_id": "col-rel", "value": {"status": "completed", "result": "Passed", "score": 0.85}},
            ],
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal stats_idx
        path = request.url.path
        calls.append((request.method, path))
        if request.method == "GET" and path == "/model-hub/develops/get-datasets/":
            return httpx.Response(
                200,
                json={"result": {"datasets": [{"id": DATASET_ID, "name": "qa-eval-set"}], "total_pages": 1}},
            )
        if request.method == "GET" and path == f"/model-hub/develops/{DATASET_ID}/get_evals_list/":
            return httpx.Response(200, json={"result": {"evals": existing}})
        if request.method == "POST" and path == "/model-hub/eval-templates/list/":
            body = json.loads(request.content.decode())
            search = body.get("search")
            items = [
                {"id": TEMPLATE_JSON_ID, "name": "is_json", "owner": "system"},
                {"id": TEMPLATE_REL_ID, "name": "relevance", "owner": "system"},
            ]
            return httpx.Response(200, json={"result": {"items": [i for i in items if i["name"] == search]}})
        if request.method == "POST" and path == f"/model-hub/develops/{DATASET_ID}/add_user_eval/":
            body = json.loads(request.content.decode())
            eid = USER_EVAL_1 if body["name"] == "is_json" else USER_EVAL_2
            return httpx.Response(200, json={"result": {"id": eid, "name": body["name"]}})
        if request.method == "POST" and path == f"/model-hub/develops/{DATASET_ID}/start_evals_process/":
            return httpx.Response(200, json={"result": {"status": "started"}})
        if request.method == "GET" and path == f"/model-hub/dataset/{DATASET_ID}/eval-stats/":
            payload = stats_seq[min(stats_idx, len(stats_seq) - 1)]
            stats_idx += 1
            return httpx.Response(200, json={"result": payload})
        if request.method == "GET" and path == f"/model-hub/develops/{DATASET_ID}/get-dataset-table/":
            return httpx.Response(
                200,
                json={
                    "result": {
                        "column_config": [
                            {"id": "col-json", "name": "is_json"},
                            {"id": "col-rel", "name": "relevance"},
                        ],
                        "rows": table_rows,
                    }
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    return handler, calls


def test_evals_run_sync_polls_and_summarizes_per_row_scores() -> None:
    handler, calls = _mock_dataset_eval_api()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        res = client.evals.run(
            dataset="qa-eval-set",
            eval_templates=["is_json", "relevance"],
            poll_interval_s=0.001,
            timeout_s=2.0,
        )

    assert isinstance(res, EvalRunResult)
    assert res.dataset_id == DATASET_ID
    assert res.dataset_name == "qa-eval-set"
    assert res.status == "completed"
    assert res.user_eval_ids == [USER_EVAL_1, USER_EVAL_2]
    assert len(res.rows) == 2
    assert res.rows[0].scores == {"is_json": 1.0, "relevance": 0.9}
    assert res.rows[0].passed == {"is_json": True, "relevance": True}
    assert res.rows[1].passed == {"is_json": False, "relevance": True}
    assert res.summary.total_rows == 2
    assert res.summary.passed == 1
    assert res.summary.failed == 1
    assert res.summary.pending == 0
    assert res.summary.pass_rate == 0.5
    assert res.summary.per_eval["is_json"]["average_score"] == 0.5
    assert res.summary.per_eval["relevance"]["pass_rate"] == 1.0
    assert calls.count(("GET", f"/model-hub/dataset/{DATASET_ID}/eval-stats/")) == 2


def test_evals_run_async_reuses_existing_eval() -> None:
    handler, calls = _mock_dataset_eval_api(
        existing_evals=[{"id": USER_EVAL_1, "name": "is_json"}],
        stats_sequence=[{"status": "completed", "pending": 0}],
    )

    async def _run() -> EvalRunResult:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = AsyncClient(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
            return await client.evals.run(
                dataset=DATASET_ID,
                eval_templates="is_json",
                poll_interval_s=0.001,
            )

    res = asyncio.run(_run())

    assert res.status == "completed"
    assert res.user_eval_ids == [USER_EVAL_1]
    assert ("POST", f"/model-hub/develops/{DATASET_ID}/add_user_eval/") not in calls
    assert res.summary.total_rows == 2
    assert res.summary.passed == 1
    assert res.summary.failed == 1


def test_evals_run_validation_before_request() -> None:
    calls: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        with pytest.raises(EvalRunError, match="dataset"):
            client.evals.run(dataset="", eval_templates=["is_json"])
        with pytest.raises(EvalRunError, match="at least one"):
            client.evals.run(dataset=DATASET_ID, eval_templates=[])
    assert calls == []


def test_cli_futureagi_evals_run_table_json_and_fail_under(capsys: pytest.CaptureFixture[str]) -> None:
    handler, _ = _mock_dataset_eval_api(stats_sequence=[{"status": "completed", "pending": 0}])
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        parser = build_parser()

        # Human-readable summary + per-row output; failed rows without --fail-under exit 1
        args = parser.parse_args(["evals", "run", "--dataset", "qa-eval-set", "--eval", "is_json", "--poll-interval", "0.001"])
        args._platform_client_factory = lambda: client
        assert args.handler(args) == 1
        out = capsys.readouterr().out
        assert "1/2 passed" in out
        assert "row[0] (row-1)" in out

        # JSON output + --fail-under 0.8 returns exit code 1 (pass_rate is 0.5)
        args2 = parser.parse_args(
            ["evals", "run", "--dataset", DATASET_ID, "--eval", "is_json", "--json", "--fail-under", "0.8", "--poll-interval", "0.001"]
        )
        args2._platform_client_factory = lambda: client
        assert args2.handler(args2) == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["summary"]["pass_rate"] == 0.5
        assert len(payload["rows"]) == 2


def test_evals_run_queries_user_evals_handles_success_add_and_paginates_table(
    capsys: pytest.CaptureFixture[str],
) -> None:
    list_queries: List[str] = []
    attached: List[Dict[str, Any]] = []
    table_pages_seen: List[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == f"/model-hub/develops/{DATASET_ID}/get_evals_list/":
            list_queries.append(str(request.url.query))
            assert request.url.params.get("eval_type") == "user"
            return httpx.Response(200, json={"result": {"evals": list(attached)}})
        if request.method == "POST" and path == "/model-hub/eval-templates/list/":
            return httpx.Response(200, json={"result": {"items": [{"id": TEMPLATE_JSON_ID, "name": "is_json"}]}})
        if request.method == "POST" and path == f"/model-hub/develops/{DATASET_ID}/add_user_eval/":
            attached.append({"id": USER_EVAL_1, "name": "is_json"})
            return httpx.Response(200, json={"status": True, "result": "success"})
        if request.method == "POST" and path == f"/model-hub/develops/{DATASET_ID}/start_evals_process/":
            body = json.loads(request.content.decode())
            assert body["user_eval_ids"] == [USER_EVAL_1]
            return httpx.Response(200, json={"result": {"status": "started"}})
        if request.method == "GET" and path == f"/model-hub/dataset/{DATASET_ID}/eval-stats/":
            return httpx.Response(200, json={"result": {"status": "completed", "pending": 0}})
        if request.method == "GET" and path == f"/model-hub/develops/{DATASET_ID}/get-dataset-table/":
            page_idx = int(request.url.params.get("current_page_index", "0"))
            table_pages_seen.append(page_idx)
            if page_idx == 0:
                return httpx.Response(
                    200,
                    json={
                        "result": {
                            "column_config": [{"id": "col-json", "name": "is_json"}],
                            "table": [
                                {"id": "row-1", "cells": [{"column_id": "col-json", "value": {"status": "completed", "result": "Passed", "score": 1.0}}]}
                            ],
                            "metadata": {"total_pages": 2, "has_more": True, "next_page_index": 1},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "result": {
                        "column_config": [{"id": "col-json", "name": "is_json"}],
                        "table": [
                            {"id": "row-2", "cells": [{"column_id": "col-json", "value": {"status": "completed", "result": "Passed", "score": 1.0}}]}
                        ],
                        "metadata": {"total_pages": 2, "has_more": False, "next_page_index": None},
                    }
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        res = client.evals.run(dataset=DATASET_ID, eval_templates=["is_json"], poll_interval_s=0.001)
        assert res.status == "completed"
        assert res.user_eval_ids == [USER_EVAL_1]
        assert len(res.rows) == 2
        assert res.summary.passed == 2
        assert res.summary.failed == 0
        assert table_pages_seen == [0, 1]
        assert len(list_queries) >= 2

        parser = build_parser()
        args = parser.parse_args(["evals", "run", "--dataset", DATASET_ID, "--eval", "is_json", "--poll-interval", "0.001"])
        args._platform_client_factory = lambda: client
        assert args.handler(args) == 0
        capsys.readouterr()
