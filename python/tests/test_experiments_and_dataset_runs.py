"""Deterministic unit tests for dataset experiment runs, dataset run options, and sandbox client/CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import fi
import pytest
from fi._cli.main import main as cli_main
from fi.experiments import (
    AgentSource,
    ApiSource,
    ClassifySource,
    CodeSource,
    ConditionalSource,
    EvalMetric,
    ExperimentRun,
    ExtractEntitiesSource,
    ExtractJsonSource,
    InlineMessagesSource,
    PromptSource,
    VectorDBSource,
)
from fi.platform.resources.datasets import Datasets
from fi.platform.resources.experiments import AsyncExperiments, Experiments
from fi.sandbox import AsyncSandbox, ExecResult, Sandbox, Sandboxes


class _FakeSyncTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls: List[Tuple[str, str, Optional[Dict[str, Any]], Any]] = []
        self.config = None

    def raw(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        body: Any = None,
        unwrap: Any = "result",
        decode: str = "json",
        options: Any = None,
    ) -> Any:
        self.calls.append((method, path, query, body))
        return self.handler(method, path, query, body, decode)


class _FakeAsyncTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls: List[Tuple[str, str, Optional[Dict[str, Any]], Any]] = []
        self.config = None

    async def raw(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        body: Any = None,
        unwrap: Any = "result",
        decode: str = "json",
        options: Any = None,
    ) -> Any:
        self.calls.append((method, path, query, body))
        return self.handler(method, path, query, body, decode)


class _FakeClient:
    def __init__(self, transport):
        self._transport = transport
        self.closed = False

    def close(self):
        self.closed = True


class _FakeAsyncClient:
    def __init__(self, transport):
        self._transport = transport
        self.closed = False

    async def close(self):
        self.closed = True


def test_typed_sources_and_eval_metric_serialization():
    prompt_src = PromptSource(
        prompt_id="p-1",
        prompt_version="pv-1",
        model="gpt-4o-mini",
        name="baseline",
        model_params={"temperature": 0.2},
    ).to_payload()
    assert prompt_src["prompt_id"] == "p-1"
    assert prompt_src["prompt_version"] == "pv-1"
    assert prompt_src["model"] == "gpt-4o-mini"
    assert prompt_src["model_params"] == {"temperature": 0.2}

    agent_src = AgentSource(agent_id="ag-1", agent_version="agv-1", name="agent-a").to_payload()
    assert agent_src == {"agent_id": "ag-1", "agent_version": "agv-1", "name": "agent-a"}

    inline_src = InlineMessagesSource(
        messages=[{"role": "user", "content": "{{input}}"}],
        model="tts-1",
        voice_input_column_id="col-audio",
    ).to_payload()
    assert inline_src["messages"] == [{"role": "user", "content": "{{input}}"}]
    assert inline_src["voice_input_column_id"] == "col-audio"

    metric = EvalMetric(
        template_id="tpl-1",
        name="accuracy",
        config={"mapping": {"output": "response"}},
        model="gpt-4o-mini",
    ).to_payload()
    assert metric["template_id"] == "tpl-1"
    assert metric["name"] == "accuracy"
    assert metric["config"] == {"mapping": {"output": "response"}}


def test_experiment_run_structured_create_wait_rows_stats_download_cancel(tmp_path: Path):
    poll_states = iter(["running", "completed"])

    def handler(method, path, query, body, decode):
        if method == "POST" and path == "/model-hub/experiments/v2/":
            return {
                "status": True,
                "result": {
                    "id": "exp-101",
                    "experiment_id": "exp-101",
                    "run_id": "run-101",
                    "name": "nightly-eval",
                    "status": "running",
                    "dataset_id": "ds-1",
                    "snapshot_dataset_id": "snap-1",
                    "experiment_type": "llm",
                    "workflow_id": "wf-101",
                    "message": "Experiment created successfully",
                },
            }
        if method == "GET" and path == "/model-hub/experiments/v2/exp-101/":
            return {"status": True, "result": {"id": "exp-101", "status": next(poll_states)}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-101/rows/":
            return {"status": True, "result": {"table": [{"row_id": "r-1"}], "column_config": []}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-101/stats/":
            return {"status": True, "result": {"table_data": [{"score": 0.92}]}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-101/evaluations/ev-1/stats/":
            return {"status": True, "result": {"evaluation_id": "ev-1", "success_rate": 0.95}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-101/download/":
            return b"row_id,score\nr-1,0.92\n"
        if method == "POST" and path == "/model-hub/experiments/v2/exp-101/stop/":
            return {"status": True, "result": {"stopped": True}}
        if method == "POST" and path == "/model-hub/experiments/v2/exp-101/rerun-cells/":
            return {"status": True, "result": {"rerun": True}}
        if method == "POST" and path == "/model-hub/experiments/v2/re-run/":
            return {"status": True, "result": {"experiment_id": "exp-102"}}
        if method == "POST" and path == "/model-hub/experiments/v2/exp-101/compare-experiments/":
            return {"status": True, "result": {"compared": ["exp-101", "exp-102"]}}
        raise AssertionError(f"Unexpected call: {method} {path}")

    transport = _FakeSyncTransport(handler)
    experiments = Experiments(transport)

    seen_statuses: List[str] = []
    run = experiments.run(
        name="nightly-eval",
        dataset_id="ds-1",
        sources=[AgentSource(agent_id="ag-1", agent_version="agv-1")],
        evaluations=[EvalMetric(template_id="tpl-1", name="accuracy")],
    )
    assert isinstance(run, ExperimentRun)
    assert run.experiment_id == "exp-101"
    assert run.run_id == "run-101"
    assert run.snapshot_dataset_id == "snap-1"
    assert run.workflow_id == "wf-101"

    run.wait(timeout=5.0, poll_interval=0.01, on_poll=lambda r: seen_statuses.append(r.status), sleep_fn=lambda _: None)
    assert seen_statuses == ["running", "completed"]
    assert run.is_terminal

    assert run.rows(page=1, page_size=25)["table"] == [{"row_id": "r-1"}]
    assert run.stats()["table_data"] == [{"score": 0.92}]
    assert run.eval_stats("ev-1")["success_rate"] == 0.95

    out_file = tmp_path / "exports" / "exp.csv"
    saved = run.download(file_path=out_file)
    assert saved == out_file
    assert out_file.read_text(encoding="utf-8") == "row_id,score\nr-1,0.92\n"

    assert run.rerun_cells(source_ids=["src-1"], cells={"src-1": ["r-1"]})["rerun"] is True
    assert run.rerun(name="nightly-eval-v2")["experiment_id"] == "exp-102"
    assert run.compare(compare_experiment_ids=["exp-102"], eval_template_ids=["tpl-1"])["compared"] == ["exp-101", "exp-102"]
    rerun_cells_call = next(c for c in transport.calls if c[1].endswith("/rerun-cells/"))
    assert rerun_cells_call[3]["cells"] == [{"column_id": "src-1", "row_id": "r-1"}]
    rerun_call = next(c for c in transport.calls if c[1] == "/model-hub/experiments/v2/re-run/")
    assert rerun_call[3] == {"experiment_ids": ["exp-101"]}
    compare_call = next(c for c in transport.calls if c[1].endswith("/compare-experiments/"))
    assert compare_call[3] == {"eval_template_ids": ["tpl-1"]}
    assert run.cancel()["stopped"] is True
    assert run.status == "stopped"


def test_experiment_run_legacy_string_create_fallback():
    def handler(method, path, query, body, decode):
        if method == "POST" and path == "/model-hub/experiments/v2/":
            return {"status": True, "result": "Experiment started successfully"}
        if method == "GET" and path == "/model-hub/experiments/v2/list/":
            assert query == {"dataset_id": "ds-1", "search": "legacy-run"}
            return {"status": True, "result": {"results": [{"id": "exp-legacy", "name": "legacy-run", "status": "completed"}]}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-legacy/":
            return {"status": True, "result": {"id": "exp-legacy", "status": "completed"}}
        raise AssertionError(f"Unexpected call: {method} {path}")

    experiments = Experiments(_FakeSyncTransport(handler))
    run = experiments.run(
        name="legacy-run",
        dataset_id="ds-1",
        sources=[PromptSource(prompt_id="p-1", prompt_version="pv-1", model="gpt-4o-mini")],
        evaluations=[EvalMetric(template_id="tpl-1", name="accuracy")],
        wait=True,
        timeout=5.0,
        poll_interval=0.01,
    )
    assert run.experiment_id == "exp-legacy"
    assert run.status == "completed"


@pytest.mark.asyncio
async def test_async_experiment_run_wait_and_fetch():
    states = iter(["running", "completed"])

    def handler(method, path, query, body, decode):
        if method == "POST" and path == "/model-hub/experiments/v2/":
            return {"status": True, "result": {"experiment_id": "exp-async", "status": "running"}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-async/":
            return {"status": True, "result": {"experiment_id": "exp-async", "status": next(states)}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-async/stats/":
            return {"status": True, "result": {"avg_score": 0.88}}
        raise AssertionError(f"Unexpected call: {method} {path}")

    async def _noop_sleep(_: float) -> None:
        return None

    exps = AsyncExperiments(_FakeAsyncTransport(handler))
    run = await exps.run(
        name="async-exp",
        dataset_id="ds-1",
        sources=[AgentSource(agent_id="ag-1", agent_version="agv-1")],
        evaluations=[EvalMetric(template_id="tpl-1", name="helpfulness")],
    )
    await run.wait(timeout=5.0, poll_interval=0.01, sleep_fn=_noop_sleep)
    assert run.status == "completed"
    assert (await run.stats())["avg_score"] == 0.88


def test_dataset_all_native_run_options():
    table_statuses = iter(["running", "completed"])
    q_uuid = "11111111-1111-1111-1111-111111111111"
    resp_uuid = "22222222-2222-2222-2222-222222222222"

    def handler(method, path, query, body, decode):
        if path.endswith("/get-dataset-table/"):
            if (query or {}).get("column_config_only") == "true":
                status = next(table_statuses, "completed")
                return {
                    "status": True,
                    "result": {
                        "column_config": [
                            {"id": q_uuid, "name": "q", "status": "completed"},
                            {"id": resp_uuid, "name": "resp", "status": "completed"},
                            {"id": "col-9", "name": "api_out", "status": status, "source": "api_call"},
                        ]
                    },
                }
        return {"status": True, "result": {"method": method, "path": path, "body": body}}

    transport = _FakeSyncTransport(handler)
    ds = Datasets(transport)

    assert ds.run_prompt("ds-1", name="gen", model="gpt-4o-mini", messages=[{"role": "user", "content": "{{q}}"}])["path"] == "/model-hub/develops/add_run_prompt_column/"
    assert ds.run_prompt_for_rows("ds-1", column_id="col-1", row_ids=["r-1", "r-2"])["path"] == "/model-hub/run-prompt-for-rows/"
    assert ds.run_evaluation("ds-1", name="ev", eval_template_id="tpl-1")["path"] == "/model-hub/develops/ds-1/add_user_eval/"

    eval_rows_res = ds.evaluate_rows("ds-1", eval_id="ev-1", row_ids=["r-1"])
    assert eval_rows_res["path"] == "/model-hub/evaluate-rows/"
    assert eval_rows_res["body"] == {"user_eval_metric_ids": ["ev-1"], "row_ids": ["r-1"], "selected_all_rows": False}

    assert ds.start_evals("ds-1", eval_ids=["ev-1"])["path"] == "/model-hub/develops/ds-1/start_evals_process/"
    assert ds.stop_eval("ds-1", "ev-1")["path"] == "/model-hub/develops/ds-1/stop_user_eval/ev-1/"
    assert ds.eval_stats("ds-1")["path"] == "/model-hub/dataset/ds-1/eval-stats/"

    api_res = ds.run_api_column("ds-1", ApiSource(column_name="api_out", url="https://example.invalid/hook", headers={"X-Test": "1"}))
    assert api_res["path"] == "/model-hub/datasets/ds-1/add-api-column/"
    assert api_res["body"]["column_name"] == "api_out"
    assert api_res["body"]["config"]["headers"] == {"X-Test": {"type": "PlainText", "value": "1"}}

    vdb_res = ds.run_vector_db_column("ds-1", VectorDBSource(column_name="ctx", vector_db_id="vdb-1", query_column="q"))
    assert vdb_res["path"] == "/model-hub/datasets/ds-1/add_vector_db_column/"
    assert vdb_res["body"]["column_id"] == q_uuid
    assert vdb_res["body"]["sub_type"] == "vdb-1"

    cls_res = ds.run_classify_column("ds-1", ClassifySource(column_name="cls", input_column="q", labels=["a", "b"], model="gpt-4o-mini"))
    assert cls_res["path"] == "/model-hub/datasets/ds-1/classify-column/"
    assert cls_res["body"] == {"column_id": q_uuid, "labels": ["a", "b"], "language_model_id": "gpt-4o-mini", "concurrency": 5, "new_column_name": "cls"}

    cond_res = ds.run_conditional_column("ds-1", ConditionalSource(column_name="cond", conditions=[{"if": "x>0", "then": "pos"}]))
    assert cond_res["path"] == "/model-hub/datasets/ds-1/conditional-column/"
    assert cond_res["body"] == {"new_column_name": "cond", "config": [{"if": "x>0", "then": "pos"}], "concurrency": 5}

    json_res = ds.run_extract_json_column("ds-1", ExtractJsonSource(column_name="field", input_column="resp", json_path="$.answer"))
    assert json_res["path"] == "/model-hub/develops/ds-1/extract-json-column/"
    assert json_res["body"] == {"column_id": resp_uuid, "json_key": "$.answer", "concurrency": 5, "new_column_name": "field"}

    ent_res = ds.run_extract_entities("ds-1", ExtractEntitiesSource(column_name="ents", input_column="resp", entities=["ORG"]))
    assert ent_res["path"] == "/model-hub/datasets/ds-1/extract-entities/"
    assert ent_res["body"] == {"column_id": resp_uuid, "instruction": "Extract entities: ORG", "language_model_id": "gpt-4o", "concurrency": 5, "new_column_name": "ents"}

    code_res = ds.run_code_column("ds-1", CodeSource(code="return len(row['resp'])", new_column_name="py_len", concurrency=3, timeout_s=15))
    assert code_res["path"] == "/model-hub/datasets/ds-1/execute-code/"
    assert code_res["body"] == {"code": "return len(row['resp'])", "concurrency": 3, "new_column_name": "py_len", "timeout_s": 15}

    with pytest.raises(ValueError, match="row_ids"):
        ds.rerun_column("col-9", dataset_id="ds-1", row_ids=["r-1"])
    rerun_res = ds.rerun_column("col-9", dataset_id="ds-1")
    assert rerun_res["path"] == "/model-hub/columns/col-9/rerun-operation/"
    assert rerun_res["body"] == {"operation_type": "api_call"}
    failed_res = ds.rerun_column("col-9", operation_type="api_call", scope="failed")
    assert failed_res["body"] == {"operation_type": "api_call", "scope": "failed"}

    opt_res = ds.run_optimization("ds-1", prompt_template_id="pt-1", eval_ids=["ev-1"])
    assert opt_res["path"] == "/model-hub/optimisation/create/"
    assert opt_res["body"]["dataset_id"] == "ds-1"
    assert opt_res["body"]["user_eval_template_ids"] == ["ev-1"]

    dopt_res = ds.run_optimization("ds-1", column_id=resp_uuid, optimizer_algorithm="gepa", eval_ids=["ev-1"], name="ds-opt")
    assert dopt_res["path"] == "/model-hub/dataset-optimization/"
    assert dopt_res["body"]["optimizer_algorithm"] == "gepa"

    # Reset iterator explicitly so wait_for_column observes running -> completed transition.
    table_statuses = iter(["running", "completed"])
    col = ds.wait_for_column("ds-1", "api_out", timeout=5.0, poll_interval=0.01, sleep_fn=lambda _: None)
    assert col["id"] == "col-9"
    assert col["status"] == "completed"


def test_sandbox_create_exec_connect_delete_and_cli(monkeypatch, capsys):
    def handler(method, path, query, body, decode):
        if method == "POST" and path == "/workspace/sandboxes":
            assert body["limits"] == {"cpus": 2, "memoryMb": 4096}
            return {"sandbox": {"id": "sbx-42", "status": "running"}}
        if method == "GET" and path == "/workspace/sandboxes/sbx-42":
            return {"sandbox": {"id": "sbx-42", "status": "running"}}
        if method == "POST" and path == "/workspace/sandboxes/sbx-42/exec":
            return {"stdout": "42\n", "stderr": "", "exit_code": 0}
        if method == "DELETE" and path == "/workspace/sandboxes/sbx-42":
            return {"id": "sbx-42", "deleted": True}
        raise AssertionError(f"Unexpected sandbox call: {method} {path}")

    transport = _FakeSyncTransport(handler)
    client = _FakeClient(transport)

    # Lazy top-level exports work
    assert fi.sandbox.Sandbox is Sandbox
    assert fi.Sandbox is Sandbox

    with Sandbox.create(template="python", cpu=2, memory_gb=4, client=client) as sb:
        assert sb.id == "sbx-42"
        res = sb.exec("python3 -c 'print(6 * 7)'")
        assert isinstance(res, ExecResult)
        assert res.stdout == "42\n"
        assert res.exit_code == 0

    # Context exit deleted the created sandbox
    assert ("DELETE", "/workspace/sandboxes/sbx-42", None, None) in transport.calls

    connected = Sandbox.connect("sbx-42", client=client)
    assert connected.id == "sbx-42"

    # CLI create / exec / delete parity
    api = Sandboxes(client)
    monkeypatch.setattr("fi._cli.sandbox._build_api", lambda _args: api)
    assert cli_main(["sandbox", "create", "--template", "python", "--cpu", "2", "--memory-mb", "4096", "--format", "id"]) == 0
    assert capsys.readouterr().out.strip() == "sbx-42"

    assert cli_main(["sandbox", "exec", "sbx-42", "--", "python3", "-c", "print(42)"]) == 0
    assert capsys.readouterr().out.strip() == "42"

    assert cli_main(["sandbox", "delete", "sbx-42", "--json"]) == 0
    deleted_json = json.loads(capsys.readouterr().out)
    assert deleted_json["deleted"] is True


@pytest.mark.asyncio
async def test_async_sandbox_lifecycle():
    def handler(method, path, query, body, decode):
        if method == "POST" and path == "/workspace/sandboxes":
            return {"sandbox": {"id": "sbx-async", "status": "running"}}
        if method == "POST" and path == "/workspace/sandboxes/sbx-async/exec":
            return {"stdout": "ok", "stderr": "", "exitCode": 0}
        if method == "DELETE" and path == "/workspace/sandboxes/sbx-async":
            return {"id": "sbx-async", "deleted": True}
        raise AssertionError(f"Unexpected async sandbox call: {method} {path}")

    transport = _FakeAsyncTransport(handler)
    client = _FakeAsyncClient(transport)
    async with await AsyncSandbox.create(template="python", client=client) as sb:
        res = await sb.exec("echo ok")
        assert res.stdout == "ok"
        assert res.exit_code == 0
    assert ("DELETE", "/workspace/sandboxes/sbx-async", None, None) in transport.calls


def test_wait_preserves_distinct_run_id_and_all_typed_sources_and_matrix_routes():
    from fi.experiments import (
        A2ASource,
        EvalMetric,
        HarnessSource,
        HttpSource,
        McpToolSource,
        VoiceSource,
    )
    from fi.platform.resources.datasets import Datasets
    from fi.platform.resources.experiments import Experiments

    polls = {"exp": 0, "opt": 0, "job": 0, "sim": 0}

    def handler(method, path, query, body, decode):
        if method == "POST" and path == "/model-hub/experiments/v2/":
            return {"result": {"experiment_id": "exp-99", "run_id": "run-distinct-777", "status": "RUNNING"}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-99/":
            polls["exp"] += 1
            # Server detail omits run_id; wait() MUST preserve "run-distinct-777".
            return {"result": {"id": "exp-99", "status": "COMPLETED" if polls["exp"] >= 2 else "RUNNING"}}
        if method == "GET" and path == "/model-hub/datasets/ds-1/versions/":
            return {"result": {"versions": [{"id": "dv-1", "version_number": 1}]}}
        if method == "POST" and path == "/model-hub/datasets/ds-1/trace-runs/":
            assert body["dataset_version_id"] == "dv-1"
            return {"result": {"trace_run_id": "tr-1"}}
        if method == "GET" and path == "/model-hub/develops/ds-1/get-dataset-table/":
            if (query or {}).get("column_config_only") == "true":
                return {"result": {"column_config": [{"id": "expr-1", "name": "len", "status": "completed"}]}}
            return {
                "result": {
                    "rows": [
                        {
                            "id": "r-1",
                            "cells": [{"column_id": "expr-1", "column_name": "len", "value": 42, "score": 0.95}],
                        }
                    ]
                }
            }
        if method == "POST" and path == "/model-hub/datasets/ds-1/quick-tests/":
            return {"result": {"experiment_id": "exp-qt", "run_id": "run-qt", "status": "STARTED"}}
        if method == "POST" and path == "/model-hub/experiments/v2/carry-over-preview/":
            return {"result": {"carried_over": 4}}
        if method == "PUT" and path == "/model-hub/experiments/v2/exp-99/":
            assert body["append_only"] is True
            return {"result": {"appended": True}}
        if method == "POST" and path == "/model-hub/experiments/v2/exp-99/runs/":
            return {"result": {"experiment_id": "exp-99", "run_id": "child-run-2", "status": "STARTED"}}
        if method == "POST" and path == "/model-hub/experiments/v2/exp-99/resume/":
            return {"result": {"status": "RUNNING"}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-99/run-control/":
            return {"result": {"state": "running"}}
        if method == "POST" and path == "/model-hub/r4/runs/run-distinct-777/control/":
            return {"result": {"action": body["action"]}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-99/schedule/":
            return {"result": {"frequency": "daily"}}
        if method == "PUT" and path == "/model-hub/experiments/v2/exp-99/schedule/":
            return {"result": {"frequency": body["frequency"], "webhook_url": body["webhook_url"]}}
        if method == "POST" and path == "/model-hub/experiments/v2/exp-99/runs/child-run-2/record/":
            return {"result": {"recorded": True}}
        if method == "POST" and path == "/model-hub/develops/ds-1/add_expression_column/":
            return {"result": {"column_id": "expr-1"}}
        if method == "POST" and path == "/model-hub/datasets/ds-1/compare-datasets/":
            return {"result": {"comparison_id": "cmp-1"}}
        if method == "POST" and path == "/model-hub/datasets/ds-1/compare-datasets/add-eval/":
            return {"result": {"added": True}}
        if method == "POST" and path == "/model-hub/datasets/ds-1/compare-datasets/start-eval/":
            return {"result": {"started": True}}
        if method == "POST" and path == "/model-hub/dataset-optimization/opt-1/stop/":
            return {"result": {"stopped": True}}
        if method == "GET" and path == "/model-hub/dataset-optimization/opt-1/":
            polls["opt"] += 1
            return {"result": {"status": "completed" if polls["opt"] >= 2 else "running"}}
        if method == "POST" and path == "/agent-playground/graphs/g-1/dataset/execute/":
            return {"result": {"execution_id": "gx-1"}}
        if method == "POST" and path == "/model-hub/eval-templates/t-1/dag/runs/":
            return {"result": {"dag_run_id": "dag-1"}}
        if method == "POST" and path == "/model-hub/eval-templates/t-1/remote/score-run/":
            return {"result": {"job_id": "job-1"}}
        if method == "GET" and path == "/model-hub/eval-templates/remote/jobs/job-1/":
            polls["job"] += 1
            return {"result": {"status": "completed" if polls["job"] >= 2 else "running"}}
        if method == "GET" and path == "/simulate/test-executions/sim-1/":
            polls["sim"] += 1
            return {"result": {"status": "completed" if polls["sim"] >= 2 else "running"}}
        if method == "POST" and path == "/model-hub/version-evaluations/":
            return {"result": {"id": "ve-1"}}
        if method == "GET" and path == "/model-hub/version-evaluations/ve-1/":
            return {"result": {"id": "ve-1", "status": "completed"}}
        if method == "GET" and path == "/model-hub/version-evaluations/ve-1/verdicts/":
            return {"result": {"verdicts": []}}
        if method == "POST" and path == "/model-hub/version-evaluations/ve-1/cancel/":
            return {"result": {"cancelled": True}}
        raise AssertionError(f"Unexpected call: {method} {path}")

    transport = _FakeSyncTransport(handler)
    exps = Experiments(transport)
    ds = Datasets(transport)

    sources = [
        HttpSource(url="https://example.invalid/chat", output_path="$.text", name="http-v1"),
        A2ASource(card_url="https://example.invalid/.well-known/agent.json", skill_id="qa", name="a2a-v1"),
        McpToolSource(server="srv-1", tool="search", arguments={"q": "{{question}}"}, name="mcp-v1"),
        VoiceSource(agent_definition_id="voice-1", scenario_id="scen-1", name="voice-v1"),
        HarnessSource(harness_config={"cmd": "pytest"}, name="harness-v1"),
    ]
    run = exps.run(
        name="all-sources-exp",
        dataset_id="ds-1",
        sources=sources,
        evaluations=[EvalMetric(template_id="t-1", name="quality")],
        row_ids=["r-1"],
        split_ids=["sp-1"],
        trials=2,
        start_from_experiment_id="exp-prev",
    )
    assert run.experiment_id == "exp-99"
    assert run.run_id == "run-distinct-777"
    run.wait(timeout=5, poll_interval=0.01, sleep_fn=lambda _: None)
    assert run.status == "COMPLETED"
    assert run.run_id == "run-distinct-777"  # MUST NOT be clobbered by exp-99!

    create_body = transport.calls[0][3]
    assert [s["target_type"] for s in create_body["prompt_config"]] == [
        "http", "a2a", "mcp_tool", "http", "harness"
    ]
    assert create_body["prompt_config"][3]["http"]["protocol"] == "voice"
    assert create_body["row_ids"] == ["r-1"]
    assert create_body["start_from_experiment_id"] == "exp-prev"

    assert exps.create_trace_run("ds-1", name="tr", trace_ids=["tr-a"])["trace_run_id"] == "tr-1"

    qt = exps.quick_test("ds-1", sources=[sources[0]], row_id="r-1")
    assert qt.experiment_id == "exp-qt" and qt.run_id == "run-qt"
    assert exps.carry_over_preview(start_from_experiment_id="exp-prev", dataset_id="ds-1", sources=[sources[0]])["carried_over"] == 4
    assert exps.add_variant("exp-99", sources=[sources[1]])["appended"] is True
    waited_variant = exps.add_variant("exp-99", sources=[sources[1]], append_only=True, wait=True, poll_interval=0.01, sleep_fn=lambda _: None)
    assert waited_variant.status == "COMPLETED"
    child = exps.create_run("exp-99", sources=[sources[2]])
    assert child.run_id == "child-run-2"
    assert exps.resume("exp-99")["status"] == "RUNNING"
    waited_resume = exps.resume("exp-99", wait=True, poll_interval=0.01, sleep_fn=lambda _: None)
    assert waited_resume.status == "COMPLETED"
    assert exps.run_control("exp-99")["state"] == "running"
    assert exps.control_run("run-distinct-777", action="pause")["action"] == "pause"
    assert exps.get_schedule("exp-99")["frequency"] == "daily"
    assert exps.set_schedule("exp-99", frequency="weekly", webhook_url="https://hooks.invalid/a")["frequency"] == "weekly"
    assert exps.record_run("exp-99", "child-run-2", items=[{"row_id": "r-1"}], scores=[{"name": "acc", "score": 1.0}], status="completed")["recorded"] is True

    expr_waited = ds.run_expression_column("ds-1", name="len", expression="len(output)", wait=True, poll_interval=0.01, sleep_fn=lambda _: None)
    assert expr_waited["column_id"] == "expr-1"
    assert expr_waited["status"] == "completed"
    assert expr_waited["rows"][0]["output"] == 42
    assert expr_waited["rows"][0]["score"] == 0.95
    assert ds.compare("ds-1", compare_dataset_ids=["ds-2"], base_column_name="output")["comparison_id"] == "cmp-1"
    assert ds.compare_add_eval("ds-1", template_id="t-1")["added"] is True
    assert ds.compare_start_eval("ds-1")["started"] is True
    assert ds.stop_optimization("opt-1")["stopped"] is True
    assert ds.wait_for_optimization("opt-1", sleep_fn=lambda _: None)["status"] == "completed"
    assert ds.run_agent_graph("g-1", row_ids=["r-1"])["execution_id"] == "gx-1"
    assert ds.run_eval_dag("t-1", dataset_id="ds-1", mapping={"output": "output"})["dag_run_id"] == "dag-1"
    assert ds.score_run_remote("t-1", run_id="run-distinct-777")["job_id"] == "job-1"
    assert ds.wait_for_remote_score_job("t-1", "job-1", sleep_fn=lambda _: None)["status"] == "completed"
    assert ds.wait_for_simulation_execution("sim-1", sleep_fn=lambda _: None)["status"] == "completed"
    assert ds.create_version_evaluation(version_id="v-1")["id"] == "ve-1"
    assert ds.get_version_evaluation("ve-1")["status"] == "completed"
    assert ds.version_evaluation_verdicts("ve-1")["verdicts"] == []
    assert ds.cancel_version_evaluation("ve-1")["cancelled"] is True


def test_release_aligned_dataset_start_bodies_and_multipage_table_read():
    calls = []

    class FakeT:
        def raw(self, method, path, **kw):
            calls.append((method, path, kw.get("body"), kw.get("query")))
            if path == "/model-hub/develops/ds-1/get-dataset-table/":
                q = kw.get("query") or {}
                page_idx = int(q.get("current_page_index", 0))
                if page_idx == 0:
                    return {
                        "result": {
                            "column_config": [{"id": "col-p", "name": "gen", "status": "completed"}],
                            "table": [
                                {"id": "r-1", "cells": [{"column_id": "col-p", "value": "out-1", "score": 0.9}]}
                            ],
                            "metadata": {"total_pages": 2, "has_more": True, "next_page_index": 1},
                        }
                    }
                return {
                    "result": {
                        "column_config": [{"id": "col-p", "name": "gen", "status": "completed"}],
                        "table": [
                            {"id": "r-2", "cells": [{"column_id": "col-p", "value": "out-2", "score": 0.8}]}
                        ],
                        "metadata": {"total_pages": 2, "has_more": False, "next_page_index": None},
                    }
                }
            return {"result": {"column_id": "col-p"}}

    ds = Datasets(FakeT())
    res = ds.run_prompt(
        "ds-1",
        name="gen",
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": "hi"}],
        model_params={"temperature": 0.2},
        wait=True,
        poll_interval=0.001,
        sleep_fn=lambda _: None,
    )
    rp_call = next(c for c in calls if c[1] == "/model-hub/develops/add_run_prompt_column/")
    assert rp_call[2]["dataset_id"] == "ds-1"
    assert rp_call[2]["name"] == "gen"
    assert rp_call[2]["config"]["model"] == "gpt-4o-mini"
    assert rp_call[2]["config"]["run_prompt_config"]["temperature"] == 0.2
    assert "model" not in rp_call[2]
    assert [r["row_id"] for r in res["rows"]] == ["r-1", "r-2"]
    assert [r["output"] for r in res["rows"]] == ["out-1", "out-2"]

    ds.run_prompt_for_rows("ds-1", column_id="rp-1", row_ids=["r-1"])
    rpfr_call = next(c for c in calls if c[1] == "/model-hub/run-prompt-for-rows/")
    assert rpfr_call[2]["run_prompt_ids"] == ["rp-1"]
    assert "column_id" not in rpfr_call[2]

    ds.run_evaluation("ds-1", name="ev", eval_template_id="tpl-1")
    re_call = next(c for c in calls if c[1] == "/model-hub/develops/ds-1/add_user_eval/")
    assert re_call[2]["template_id"] == "tpl-1"
    assert "eval_template_id" not in re_call[2]

    ds.start_evals("ds-1", eval_ids=["ue-1", "ue-2"])
    se_call = next(c for c in calls if c[1] == "/model-hub/develops/ds-1/start_evals_process/")
    assert se_call[2]["user_eval_ids"] == ["ue-1", "ue-2"]
    assert "eval_ids" not in se_call[2]


def test_experiments_open_does_not_fabricate_run_id_and_omits_unserved_routes():
    class DummyT:
        def raw(self, method, path, **kw):
            assert method == "GET" and path == "/model-hub/experiments/v2/exp-abc/"
            return {"result": {"id": "exp-abc", "status": "COMPLETED"}}

    exps = Experiments(DummyT())
    handle = exps.open("exp-abc")
    assert handle.experiment_id == "exp-abc"
    assert handle.run_id == ""
    assert callable(getattr(exps, "upload_results", None))
    assert callable(getattr(exps, "pairwise_judge", None))
    assert callable(getattr(exps, "start_review", None))
    assert callable(getattr(exps, "list_reviews", None))



def test_http_and_mcp_source_serializer_and_optimizations_stop_wait():
    from fi.experiments import HttpSource, McpToolSource
    from fi.platform.resources.optimizations import AsyncOptimizations, Optimizations

    http_payload = HttpSource(
        url="https://api.example.com/run",
        headers={"Authorization": "Bearer tok"},
        body_template={"input": "{{question}}"},
        audio={"format": "wav"},
        timeout_seconds=30,
    ).to_payload()
    assert http_payload["http"]["headers"] == [{"name": "Authorization", "value": "Bearer tok"}]
    assert http_payload["http"]["body_template"] == '{"input": "{{question}}"}'
    assert http_payload["http"]["audio"] == "text"
    assert http_payload["http"]["timeout_seconds"] == 30

    mcp_payload = McpToolSource(server="https://mcp.example.com/sse", tool="search").to_payload()
    assert mcp_payload["mcp_tool"]["server"] == {"transport": "http", "url": "https://mcp.example.com/sse"}

    opt_polls = {"n": 0}

    class _OptTransport:
        def __init__(self):
            self.calls = []
            self.config = type("Cfg", (), {"strict_responses": False})()

        def raw(self, method, path, **kw):
            self.calls.append((method, path, kw))
            return {"status": True, "result": {"stopped": True}}

        def call(self, op, *, path=None, query=None, body=None, model=None, options=None):
            opt_polls["n"] += 1
            return {"id": path["id"], "status": "completed" if opt_polls["n"] >= 2 else "running"}

    opt_res = Optimizations(_OptTransport())
    assert opt_res.stop("opt-1")["stopped"] is True
    settled = opt_res.wait("opt-1", timeout=5.0, poll_interval=0.01, sleep_fn=lambda _: None)
    assert settled["status"] == "completed"

    opt_polls["n"] = 0

    class _AsyncOptTransport:
        def __init__(self):
            self.config = type("Cfg", (), {"strict_responses": False})()

        async def raw(self, method, path, **kw):
            return {"status": True, "result": {"stopped": True}}

        async def acall(self, op, *, path=None, query=None, body=None, model=None, options=None):
            opt_polls["n"] += 1
            return {"id": path["id"], "status": "completed" if opt_polls["n"] >= 2 else "running"}

    import asyncio

    async def _check():
        aopt = AsyncOptimizations(_AsyncOptTransport())
        assert (await aopt.stop("opt-1"))["stopped"] is True
        async def _noop(_):
            return None
        asettled = await aopt.wait("opt-1", timeout=5.0, poll_interval=0.01, sleep_fn=_noop)
        assert asettled["status"] == "completed"

    asyncio.run(_check())
