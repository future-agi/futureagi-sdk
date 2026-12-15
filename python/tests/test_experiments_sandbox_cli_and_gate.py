"""Tests for experiment upload/pairwise/review APIs, sandbox CLI subcommands,
staging dataset gate signature validation, and documentation link hygiene."""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from fi._cli.main import build_parser, main as cli_main
from fi.platform.resources.datasets import Datasets
from fi.platform.resources.experiments import AsyncExperiments, Experiments
from fi.sandbox._client import ExecResult, Sandboxes

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeSyncTransport:
    def __init__(self, responder):
        self.calls: List[Tuple[str, str, Any, Any]] = []
        self._responder = responder

    def raw(self, method: str, path: str, *, query=None, body=None, unwrap=None, options=None):
        self.calls.append((method, path, query, body))
        return self._responder(method, path, query, body)


class _FakeAsyncTransport:
    def __init__(self, responder):
        self.calls: List[Tuple[str, str, Any, Any]] = []
        self._responder = responder

    async def raw(self, method: str, path: str, *, query=None, body=None, unwrap=None, options=None):
        self.calls.append((method, path, query, body))
        return self._responder(method, path, query, body)


# ── Staging dataset gate workflow signature contract ────────────────────────


def test_staging_dataset_gate_workflow_calls_valid_datasets_api():
    publish_wf = (REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    gate_wf = (REPO_ROOT / ".github" / "workflows" / "staging-dataset-gate.yml").read_text(encoding="utf-8")
    gate_script = (REPO_ROOT / ".github" / "scripts" / "staging_dataset_gate.py").read_text(encoding="utf-8")

    assert "staging-dataset-gate:" in publish_wf
    assert "python -I -W error .github/scripts/staging_dataset_gate.py" in publish_wf
    assert "python -I -W error .github/scripts/staging_dataset_gate.py" in gate_wf

    # Gate script must only invoke real SDK methods/kwargs (no TypeErrors or stale names).
    assert "datasets.evals.add" not in gate_script
    assert "datasets.add_rows" not in gate_script
    assert "datasets.get_table" not in gate_script
    assert "new_dataset_name=" in gate_script
    assert "client.datasets.columns.add(" in gate_script
    assert "client.datasets.rows.add(" in gate_script
    assert "client.datasets.run_evaluation(" in gate_script
    assert "client.datasets.get(" in gate_script
    assert "dataset_ids=[dataset_id]" in gate_script

    # Validate exact keyword arguments used in staging-dataset-gate against real SDK signatures.
    from fi.platform.resources.base import DatasetsColumnsResource, DatasetsRowsResource

    inspect.signature(Datasets.create).bind(
        object(),
        new_dataset_name="sdk-staging-gate-123",
        model_type="GenerativeLLM",
        is_sdk=True,
    )
    inspect.signature(DatasetsColumnsResource.add).bind(
        object(),
        "ds-123",
        new_columns_data=[{"name": "input", "data_type": "text"}],
    )
    inspect.signature(DatasetsRowsResource.add).bind(
        object(),
        "ds-123",
        rows=[{"cells": [{"column_name": "input", "value": "ping"}]}],
    )
    sig = inspect.signature(Datasets.run_evaluation)
    bound = sig.bind(
        object(),  # self
        "ds-123",
        name="staging-gate-eval",
        template_id="tpl-123",
        run=True,
        wait=True,
        timeout=300,
    )
    assert bound.arguments["dataset_id"] == "ds-123"
    assert bound.arguments["wait"] is True
    assert bound.arguments["timeout"] == 300
    inspect.signature(Datasets.get).bind(object(), "ds-123")
    inspect.signature(Datasets.delete).bind(object(), dataset_ids=["ds-123"])


def test_staging_dataset_gate_executes_against_real_platform_client_under_strict_warnings(monkeypatch):
    import importlib
    import warnings
    import httpx
    from fi.platform import BetaWarning, Client, _stability

    monkeypatch.setattr(_stability, "_warned", set())
    scripts_dir = str(REPO_ROOT / ".github" / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    gate_mod = importlib.import_module("staging_dataset_gate")

    seen: list[tuple[str, str, Any]] = []
    dataset_uuid = "11111111-1111-1111-1111-111111111111"
    eval_col_uuid = "22222222-2222-2222-2222-222222222222"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen.append((request.method, request.url.path, body))
        path = request.url.path
        if request.method == "POST" and path == "/model-hub/develops/create-empty-dataset/":
            assert body["new_dataset_name"].startswith("sdk-staging-gate-")
            return httpx.Response(200, json={
                "status": True,
                "result": {
                    "dataset_id": dataset_uuid,
                    "dataset_name": body["new_dataset_name"],
                    "message": "created",
                },
            })
        if request.method == "POST" and path == f"/model-hub/develops/{dataset_uuid}/add_columns/":
            return httpx.Response(200, json={
                "status": True,
                "result": {
                    "message": "columns added",
                    "data": [
                        {"id": "c1", "name": "input", "data_type": "text"},
                        {"id": "c2", "name": "output", "data_type": "text"},
                    ],
                },
            })
        if request.method == "POST" and path == f"/model-hub/develops/{dataset_uuid}/add_rows/":
            return httpx.Response(200, json={"status": True, "result": "rows added"})
        if request.method == "POST" and path == f"/model-hub/develops/{dataset_uuid}/add_user_eval/":
            assert body["template_id"] == "tpl-123"
            assert body["run"] is True
            return httpx.Response(200, json={"status": True, "result": {"id": eval_col_uuid, "name": "staging-gate-eval"}})
        if request.method == "GET" and path == f"/model-hub/develops/{dataset_uuid}/get-dataset-table/":
            return httpx.Response(200, json={
                "status": True,
                "result": {
                    "metadata": {"total_pages": 1},
                    "column_config": [
                        {"id": "c1", "name": "input"},
                        {"id": "c2", "name": "output"},
                        {"id": eval_col_uuid, "name": "staging-gate-eval", "status": "completed"},
                    ],
                    "table": [
                        {
                            "row_id": "row-1",
                            "cells": [
                                {"column_id": eval_col_uuid, "column_name": "staging-gate-eval", "value": 1.0, "score": 1.0},
                            ],
                        }
                    ],
                },
            })
        if request.method == "DELETE" and path == "/model-hub/develops/delete_dataset/":
            assert body == {"dataset_ids": [dataset_uuid]}
            return httpx.Response(200, json={"status": True, "result": "deleted"})
        raise AssertionError(f"Unexpected HTTP call: {request.method} {path}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://staging.example.com", http_client=http)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            created_id = gate_mod.run_staging_dataset_gate(
                client,
                eval_template_id="tpl-123",
                beta_warning=BetaWarning,
                timeout=30.0,
            )

    assert created_id == dataset_uuid
    assert [entry[:2] for entry in seen] == [
        ("POST", "/model-hub/develops/create-empty-dataset/"),
        ("POST", f"/model-hub/develops/{dataset_uuid}/add_columns/"),
        ("POST", f"/model-hub/develops/{dataset_uuid}/add_rows/"),
        ("POST", f"/model-hub/develops/{dataset_uuid}/add_user_eval/"),
        ("GET", f"/model-hub/develops/{dataset_uuid}/get-dataset-table/"),
        ("GET", f"/model-hub/develops/{dataset_uuid}/get-dataset-table/"),
        ("GET", f"/model-hub/develops/{dataset_uuid}/get-dataset-table/"),
        ("DELETE", "/model-hub/develops/delete_dataset/"),
    ]


# ── Experiments upload_results, pairwise_judge, start_review, list_reviews ──


def test_experiments_upload_results_batches_and_returns_run_id():
    polls = {"run": 0}

    def responder(method, path, query, body):
        if method == "GET" and path == "/model-hub/datasets/ds-1/versions/":
            return {"status": True, "result": {"versions": [{"id": "dv-55", "version_number": 1}]}}
        if method == "POST" and path == "/model-hub/experiment-runs/":
            assert body["dataset_version_id"] == "dv-55"
            assert body["metadata"]["name"] == "code-run"
            assert len(body["expected_items"]) == 230
            assert body["expected_items"][0] == {"example_id": "r-0", "trial_number": 1}
            return {"status": True, "result": {"run_id": "run-55"}}
        if method == "POST" and path == "/model-hub/experiment-runs/run-55/results/":
            first = body["items"][0]
            assert first["example_id"] == first["receipt_key"].split(":")[1]
            assert first["status"] == "completed"
            return {"status": True, "result": {"accepted": len(body["items"])}}
        if method == "GET" and path == "/model-hub/experiment-runs/run-55/":
            polls["run"] += 1
            return {"status": True, "result": {"run_id": "run-55", "status": "completed" if polls["run"] >= 2 else "running"}}
        if method == "POST" and path == "/model-hub/experiment-runs/run-55/evaluate/":
            assert body["evaluator_metric_id"] == "metric-1"
            assert "run_id" in body
            return {"status": True, "result": {"eval_run_id": body["run_id"], "status": "started"}}
        raise AssertionError(f"Unexpected call: {method} {path}")

    t = _FakeSyncTransport(responder)
    exps = Experiments(t)
    items = [{"row_id": f"r-{i}", "output": f"val-{i}"} for i in range(230)]
    res = exps.upload_results(items, dataset_id="ds-1", name="code-run", wait=True, poll_interval=0.01, sleep_fn=lambda _: None)
    assert res["run_id"] == "run-55"
    assert res["status"] == "completed"
    assert res["uploaded_count"] == 230
    assert res["batch_count"] == 3
    assert exps.get_external_run("run-55")["run_id"] == "run-55"
    assert exps.evaluate_external_run("run-55", evaluator_metric_id="metric-1")["status"] == "started"
    batch_lens = [len(c[3]["items"]) for c in t.calls if c[1].endswith("/results/")]
    assert batch_lens == [100, 100, 30]

    with pytest.raises(ValueError, match="batch_size"):
        exps.upload_results(items[:1], dataset_id="ds-1", name="bad", batch_size=101)


def test_experiments_pairwise_judge_and_reviews_sync_and_async():
    poll_state = {"count": 0}

    def responder(method, path, query, body):
        if method == "POST" and path == "/model-hub/experiments/v2/exp-1/pairwise/judges/":
            assert body == {"run_a": "v1", "run_b": "v2"}
            return {"status": True, "result": {"job_id": "pj-1", "status": "running"}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-1/pairwise/judges/":
            assert query == {"run_a": "v1", "run_b": "v2", "offset": 0, "limit": 50}
            return {"status": True, "result": {"results": [{"job_id": "pj-1"}]}}
        if method == "POST" and path == "/model-hub/experiments/v2/exp-1/pairwise/":
            assert body == {"run_a": "v1", "run_b": "v2", "row_id": "r1", "winner": "a", "note": "clearer"}
            return {"status": True, "result": {"saved": True}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-1/pairwise/judges/pj-1/":
            poll_state["count"] += 1
            return {"status": True, "result": {"job_id": "pj-1", "status": "completed", "winner": "candidate_a"}}
        if method == "POST" and path == "/model-hub/experiments/v2/exp-1/pairwise/judges/pj-1/cancel/":
            return {"status": True, "result": {"job_id": "pj-1", "status": "canceled"}}
        if method == "GET" and path == "/model-hub/experiments/v2/exp-1/pairwise/summary/":
            return {"status": True, "result": {"wins_a": 7, "wins_b": 3}}
        if method == "POST" and path == "/model-hub/datasets/ds-1/result-reviews/":
            assert body["mode"] == "rubric"
            assert "experiment_id" not in body and "row_ids" not in body
            return {"status": True, "result": {"id": "rev-1", "name": body["name"]}}
        if method == "GET" and path == "/model-hub/datasets/ds-1/result-reviews/":
            assert query is None
            return {"status": True, "result": [{"id": "rev-1", "name": "qa-review"}]}
        raise AssertionError(f"Unexpected call: {method} {path}")

    t = _FakeSyncTransport(responder)
    exps = Experiments(t)
    pj = exps.pairwise_judge(
        "exp-1",
        candidate_a="v1",
        candidate_b="v2",
        model="gpt-4o",
        wait=True,
        sleep_fn=lambda _: None,
    )
    assert pj["status"] == "completed"
    assert pj["winner"] == "candidate_a"
    assert exps.list_pairwise_judges("exp-1", run_a="v1", run_b="v2")["results"] == [{"job_id": "pj-1"}]
    assert exps.pairwise_preference("exp-1", run_a="v1", run_b="v2", row_id="r1", winner="a", note="clearer")["saved"] is True
    assert exps.pairwise_summary("exp-1")["wins_a"] == 7
    assert exps.cancel_pairwise_judge("exp-1", "pj-1")["status"] == "canceled"

    created_rev = exps.start_review("ds-1", name="qa-review", experiment_id="exp-1", row_ids=["r1"])
    assert created_rev["id"] == "rev-1"
    listed = exps.list_reviews("ds-1", experiment_id="exp-1")
    assert len(listed) == 1 and listed[0]["id"] == "rev-1"

    # Async parity
    at = _FakeAsyncTransport(responder)
    aexps = AsyncExperiments(at)

    async def _run_async():
        apj = await aexps.pairwise_judge(
            "exp-1",
            candidate_a="v1",
            candidate_b="v2",
            wait=True,
            sleep_fn=lambda _: asyncio.sleep(0),
        )
        assert apj["status"] == "completed"
        arev = await aexps.start_review("ds-1", name="async-review", experiment_id="exp-1")
        assert arev["id"] == "rev-1"
        alist = await aexps.list_reviews("ds-1")
        assert len(alist) == 1

    asyncio.run(_run_async())


# ── Sandbox CLI subcommands (get, cat, cp, ls, mkdir, mv, rm, snapshot, settings, network-policy) ──


class _FakeSandboxAPI:
    _client = None
    def __init__(self):
        self.exec_commands: List[str] = []
        self.calls: List[Tuple[str, Any]] = []

    def close(self) -> None:
        return None

    def get(self, sandbox_id: str) -> Dict[str, Any]:
        self.calls.append(("get", sandbox_id))
        return {"id": sandbox_id, "status": "running", "template": "python"}

    def settings(self) -> Dict[str, Any]:
        self.calls.append(("settings", None))
        return {"templates": [{"id": "python"}], "default_size": "small"}

    def exec(self, sandbox_id: str, command: str, **_kw) -> ExecResult:
        self.exec_commands.append(command)
        return ExecResult(stdout="ok\n", stderr="", exit_code=0)

    def snapshots_create(self, sandbox_id: str) -> Dict[str, Any]:
        self.calls.append(("snapshots_create", sandbox_id))
        return {"id": "snap-1", "status": "ready"}

    def snapshots_list(self, sandbox_id: str) -> List[Dict[str, Any]]:
        self.calls.append(("snapshots_list", sandbox_id))
        return [{"id": "snap-1", "status": "ready"}]

    def snapshots_restore(self, sandbox_id: str, snapshot_id: str) -> Dict[str, Any]:
        self.calls.append(("snapshots_restore", (sandbox_id, snapshot_id)))
        return {"id": sandbox_id, "restored": snapshot_id}

    def network_policy_get(self, sandbox_id: str) -> Dict[str, Any]:
        self.calls.append(("network_policy_get", sandbox_id))
        return {"mode": "allowlist", "allow_domains": ["pypi.org"]}

    def network_policy_set(self, sandbox_id: str, **kw) -> Dict[str, Any]:
        self.calls.append(("network_policy_set", (sandbox_id, kw)))
        return {"mode": kw.get("mode") or "allowlist", "allow_domains": kw.get("allow_domains") or []}


def _run_cli(argv: List[str], fake_api: _FakeSandboxAPI) -> Tuple[int, str]:
    parser = build_parser()
    args = parser.parse_args(argv)
    args._sandbox_api_factory = lambda: fake_api
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = args.handler(args)
    return rc, buf.getvalue()


def test_sandbox_cli_exposes_and_runs_all_documented_subcommands(tmp_path):
    api = _FakeSandboxAPI()

    rc, out = _run_cli(["sandbox", "get", "sb-1", "--json"], api)
    assert rc == 0 and json.loads(out)["id"] == "sb-1"

    rc, out = _run_cli(["sandbox", "settings", "--json"], api)
    assert rc == 0 and json.loads(out)["default_size"] == "small"

    for argv, expected_prefix in (
        (["sandbox", "ls", "sb-1", "/workspace"], "ls -la -- /workspace"),
        (["sandbox", "cat", "sb-1", "/workspace/app.py"], "cat -- /workspace/app.py"),
        (["sandbox", "mkdir", "sb-1", "/workspace/out", "-p"], "mkdir -p -- /workspace/out"),
        (["sandbox", "mv", "sb-1", "/a.txt", "/b.txt"], "mv -- /a.txt /b.txt"),
        (["sandbox", "rm", "sb-1", "/tmp/dir", "-r", "-f"], "rm -rf -- /tmp/dir"),
        (["sandbox", "cp", "sb-1", "/a.txt", "/b.txt"], "cp -r -- /a.txt /b.txt"),
    ):
        rc, _ = _run_cli(argv, api)
        assert rc == 0
        assert api.exec_commands[-1] == expected_prefix

    local_src = tmp_path / "hello.txt"
    local_src.write_text("hi sandbox", encoding="utf-8")
    rc, out = _run_cli(["sandbox", "cp", "sb-1", f"local:{local_src}", "/workspace/hello.txt", "--json"], api)
    assert rc == 0 and json.loads(out)["copied"] == "local_to_sandbox"

    rc, out = _run_cli(["sandbox", "snapshot", "create", "sb-1", "--json"], api)
    assert rc == 0 and json.loads(out)["id"] == "snap-1"

    rc, out = _run_cli(["sandbox", "snapshot", "list", "sb-1", "--json"], api)
    assert rc == 0 and json.loads(out)["snapshots"][0]["id"] == "snap-1"

    rc, out = _run_cli(["sandbox", "snapshot", "restore", "sb-1", "snap-1", "--json"], api)
    assert rc == 0 and json.loads(out)["restored"] == "snap-1"

    rc, out = _run_cli(["sandbox", "network-policy", "get", "sb-1", "--json"], api)
    assert rc == 0 and json.loads(out)["mode"] == "allowlist"

    rc, out = _run_cli(
        ["sandbox", "network-policy", "set", "sb-1", "--mode", "allowlist", "--allow-domain", "api.openai.com", "--json"],
        api,
    )
    assert rc == 0 and json.loads(out)["allow_domains"] == ["api.openai.com"]


def test_readme_and_contributing_markdown_links_are_valid():
    docs = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "CONTRIBUTING.md",
        REPO_ROOT / "python" / "README.md",
        REPO_ROOT / "typescript" / "futureagi" / "README.md",
    ]
    for path in docs:
        text = path.read_text(encoding="utf-8")
        # No old docs URL prefix remaining
        assert "https://docs.futureagi.com/future-agi/get-started/" not in text, f"Stale docs link in {path}"
        # Every relative markdown file link must exist in the repo
        for target in re.findall(r"\]\(([^)#]+)(?:#[^)]+)?\)", text):
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            resolved = (path.parent / target).resolve()
            assert resolved.exists(), f"Broken relative link {target!r} in {path}"


def test_npm_and_pypi_package_metadata_are_complete():
    import json

    ts_pkg = json.loads((REPO_ROOT / "typescript" / "futureagi" / "package.json").read_text(encoding="utf-8"))
    assert "README.md" in ts_pkg["files"]
    assert (REPO_ROOT / "typescript" / "futureagi" / "README.md").is_file()
    assert ts_pkg.get("homepage")
    assert ts_pkg.get("repository")
    assert len(ts_pkg.get("keywords", [])) >= 10
    assert "futureagi" in ts_pkg["keywords"]

    py_toml = (REPO_ROOT / "python" / "pyproject.toml").read_text(encoding="utf-8")
    assert 'readme = "README.md"' in py_toml
    assert (REPO_ROOT / "python" / "README.md").is_file()
    assert 'homepage = "https://www.futureagi.com"' in py_toml
    assert 'repository = "https://github.com/future-agi/futureagi-sdk"' in py_toml
    assert 'keywords = [' in py_toml
    assert '"futureagi"' in py_toml
