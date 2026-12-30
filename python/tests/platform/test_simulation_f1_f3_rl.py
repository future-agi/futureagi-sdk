"""RL v1 operations on client.simulation, against an in-process httpx MockTransport (no backend)."""

from __future__ import annotations

import asyncio
import json

import fi.platform as fp
import httpx
import pytest
from fi.platform import models
from fi.platform._errors import NotFoundError

BASE = "http://backend.test"
EVAL_ID = "33333333-3333-4333-8333-33333333333a"
RUN_ID = "44444444-4444-4444-8444-44444444444a"
RL = "/simulate/api/rl/v1/"
POLICY = {"base_url": "https://trainer.test/v1", "api_key": "tok-test"}

RUNNING_EVAL_PAYLOAD = {
    "evaluation_id": EVAL_ID,
    "env_name": "deals-desk",
    "checkpoint_id": "ckpt-1",
    "mode": "policy_only",
    "split": "test",
    "state": "running",
    "stop_reason": None,
    "trials_per_task": 2,
    "test_tasks": 5,
    "total": 10,
    "graded": 4,
    "passed": None,
    "failed": None,
    "ungraded": 0,
    "running": 4,
    "waiting": 2,
    "ungraded_by": {},
    "per_task": [
        {"task_id": "task-1", "trials": 2, "passed": 2, "failed": 0, "ungraded": 0},
        {"task_id": "task-2", "trials": 2, "passed": 1, "failed": 1, "ungraded": 0},
    ],
    "pass_rate": None,
    "pass_rate_wilson_95": None,
    "coverage_too_low": False,
    "limited_validation": False,
    "test_exposures": 1,
    "reward_definition": "binary",
    "provenance": {"environment": {"name": "deals-desk", "digest": "sha256:aaa"}, "suite": {"name": "s1", "digest": "sha256:bbb"}},
    "created_at": "2026-12-07T00:00:00Z",
    "ended_at": None,
}

COMPLETED_EVAL_PAYLOAD = {
    **RUNNING_EVAL_PAYLOAD,
    "state": "completed",
    "stop_reason": "finished",
    "graded": 10,
    "passed": 8,
    "failed": 2,
    "running": 0,
    "waiting": 0,
    "per_task": [
        {"task_id": f"task-{index}", "trials": 2, "passed": passed, "failed": 2 - passed, "ungraded": 0}
        for index, passed in enumerate((2, 2, 2, 1, 1), start=1)
    ],
    "pass_rate": 0.8,
    "pass_rate_wilson_95": [0.49, 0.94],
    "ended_at": "2026-12-07T00:05:00Z",
}

RUN_CREATE_PAYLOAD = {
    "run_id": RUN_ID,
    "env_name": "deals-desk",
    "split": "train",
    "task_specs": ["t1"],
    "trials": 1,
    "episodes": 2,
    "policy": {"base_url": "https://trainer.test/v1"},
    "state": "running",
    "parallelism": 1,
}

RUN_EPISODES_PAYLOAD = {
    **RUN_CREATE_PAYLOAD,
    "total": 2,
    "has_more": False,
    "next_offset": None,
    "episodes": [
        {
            "episode_id": "ep-1",
            "task_spec": "t1",
            "trial_index": 0,
            "finished": True,
            "reward": 1.0,
            "grading": {"graded": True, "status": "passed", "reward_definition": "binary"},
            "transcript": [{"role": "user", "content": "hi"}],
            "policy_calls": 1,
        },
        {
            "episode_id": "ep-2",
            "task_spec": "t1",
            "trial_index": 1,
            "finished": False,
            "reward": None,
            "grading": None,
            "transcript": None,
            "policy_calls": None,
        },
    ],
}


def _client(sent: list[httpx.Request], status: int = 200, payload: dict | None = None, *, strict: bool = False) -> fp.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, json=payload if payload is not None else {})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    return fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=http, strict_responses=strict)


def _async_client(sent: list[httpx.Request], status: int = 200, payload: dict | None = None, *, strict: bool = False) -> fp.AsyncClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, json=payload if payload is not None else {})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=http, strict_responses=strict)


CASES = [
    (
        lambda c: c.simulation.rl.evaluations.create(
            checkpoint_id="ckpt-1", mode="hosted_agent", policy=POLICY, env_name="deals-desk", trials=2
        ),
        "POST",
        RL + "evaluations/",
        {"checkpoint_id": "ckpt-1", "mode": "hosted_agent", "policy": POLICY, "env_name": "deals-desk", "trials": 2},
        {},
        202,
    ),
    (
        lambda c: c.simulation.rl.evaluations.get(EVAL_ID),
        "GET",
        RL + f"evaluations/{EVAL_ID}/",
        None,
        {},
        200,
    ),
    (
        lambda c: c.simulation.rl.runs.create(
            policy=POLICY, env_name="deals-desk", task_specs=["t1"], trials=1
        ),
        "POST",
        RL + "runs/",
        {"policy": POLICY, "env_name": "deals-desk", "task_specs": ["t1"], "trials": 1},
        {},
        201,
    ),
    (
        lambda c: c.simulation.rl.runs.create(
            policy=POLICY, lock_id="lock-1", release_digest="sha256:abc", parallelism=4
        ),
        "POST",
        RL + "runs/",
        {"policy": POLICY, "lock_id": "lock-1", "release_digest": "sha256:abc", "parallelism": 4},
        {},
        201,
    ),
    (
        lambda c: c.simulation.rl.runs.create(
            policy=POLICY, harness={"kind": "react"}, training_run="tr-1", round=2, checkpoint="ckpt-1", max_credits=5.5
        ),
        "POST",
        RL + "runs/",
        {"policy": POLICY, "harness": {"kind": "react"}, "training_run": "tr-1", "round": 2, "checkpoint": "ckpt-1", "max_credits": 5.5},
        {},
        201,
    ),
    (
        lambda c: c.simulation.rl.runs.create(
            policy=POLICY, harness=None, training_run=None, round=None, checkpoint=None, max_credits=None
        ),
        "POST",
        RL + "runs/",
        {"policy": POLICY},
        {},
        201,
    ),
    (
        lambda c: c.simulation.rl.evaluations.create(
            checkpoint_id="ckpt-1", mode="hosted_agent", policy=POLICY, harness={"kind": "react"}, training_run="tr-1"
        ),
        "POST",
        RL + "evaluations/",
        {"checkpoint_id": "ckpt-1", "mode": "hosted_agent", "policy": POLICY, "harness": {"kind": "react"}, "training_run": "tr-1"},
        {},
        202,
    ),
    (
        lambda c: c.simulation.rl.evaluations.create(
            checkpoint_id="ckpt-1", mode="hosted_agent", policy=POLICY, harness=None, training_run=None
        ),
        "POST",
        RL + "evaluations/",
        {"checkpoint_id": "ckpt-1", "mode": "hosted_agent", "policy": POLICY},
        {},
        202,
    ),
    (
        lambda c: c.simulation.rl.runs.create(policy=POLICY, lock_id=None, release_digest=None, parallelism=None),
        "POST",
        RL + "runs/",
        {"policy": POLICY},
        {},
        201,
    ),
    (
        lambda c: c.simulation.rl.runs.episodes(RUN_ID),
        "GET",
        RL + f"runs/{RUN_ID}/episodes/",
        None,
        {},
        200,
    ),
]


@pytest.mark.parametrize("call,method,path,body,query,status", CASES)
def test_each_operation_sends_its_method_path_query_and_body(call, method, path, body, query, status):
    sent: list[httpx.Request] = []
    call(_client(sent, status))
    request = sent[0]
    assert (request.method, request.url.path) == (method, path)
    assert dict(request.url.params) == query
    if body is None:
        assert request.content in (b"", b"{}")
    else:
        assert json.loads(request.content or b"{}") == body


def test_async_client_matches_sync_for_every_operation():
    async def run_all():
        sent: list[httpx.Request] = []
        client = _async_client(sent)
        for call, _, _, body, *_ in CASES:
            await call(client)
            if body is not None:
                assert json.loads(sent[-1].content or b"{}") == body
        return sent

    sent = asyncio.run(run_all())
    assert [(r.method, r.url.path) for r in sent] == [(c[1], c[2]) for c in CASES]


def test_rl_responses_parse_strictly():
    sent: list[httpx.Request] = []
    running = _client(sent, 202, RUNNING_EVAL_PAYLOAD, strict=True).simulation.rl.evaluations.create(
        checkpoint_id="ckpt-1", mode="policy_only", policy=POLICY
    )
    assert isinstance(running, models.RlEvaluation)
    assert running.passed is None
    assert running.failed is None
    assert running.pass_rate is None
    assert running.provenance.environment.name == "deals-desk"
    assert running.provenance.suite.name == "s1"

    completed = _client(sent, 200, COMPLETED_EVAL_PAYLOAD, strict=True).simulation.rl.evaluations.get(EVAL_ID)
    assert isinstance(completed, models.RlEvaluation)
    assert completed.passed == 8
    assert completed.pass_rate == 0.8
    assert all(isinstance(task, models.RlEvaluationPerTask) for task in completed.per_task)
    assert sum(task.passed for task in completed.per_task) == completed.passed
    assert sum(task.failed for task in completed.per_task) == completed.failed

    run = _client(sent, 201, RUN_CREATE_PAYLOAD, strict=True).simulation.rl.runs.create(policy=POLICY)
    assert isinstance(run, models.RlRun)
    assert run.run_id == RUN_ID
    assert run.episodes == 2

    episodes = _client(sent, 200, RUN_EPISODES_PAYLOAD, strict=True).simulation.rl.runs.episodes(RUN_ID)
    assert isinstance(episodes, models.RlRunEpisodes)
    assert len(episodes.episodes) == 2
    assert episodes.episodes[0].reward == 1.0
    assert episodes.episodes[1].reward is None


def test_unrouted_404_on_evaluations_gives_clear_message():
    def html_404(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="<h1>Not Found</h1>")

    sync_client = fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=httpx.Client(transport=httpx.MockTransport(html_404)))
    with pytest.raises(NotFoundError, match="this server does not support RL evaluations yet"):
        sync_client.simulation.rl.evaluations.create(checkpoint_id="ckpt-1", mode="policy_only", policy=POLICY)
    with pytest.raises(NotFoundError, match="this server does not support RL evaluations yet"):
        sync_client.simulation.rl.evaluations.get(EVAL_ID)

    async def check_async():
        async_client = fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=httpx.AsyncClient(transport=httpx.MockTransport(html_404)))
        with pytest.raises(NotFoundError, match="this server does not support RL evaluations yet"):
            await async_client.simulation.rl.evaluations.create(checkpoint_id="ckpt-1", mode="policy_only", policy=POLICY)
        with pytest.raises(NotFoundError, match="this server does not support RL evaluations yet"):
            await async_client.simulation.rl.evaluations.get(EVAL_ID)

    asyncio.run(check_async())


def test_structured_404_on_evaluations_preserves_backend_code():
    def api_404(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "evaluation_not_found", "message": "No such evaluation."})

    client = fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=httpx.Client(transport=httpx.MockTransport(api_404)))
    with pytest.raises(NotFoundError, match="No such evaluation.") as exc_info:
        client.simulation.rl.evaluations.get(EVAL_ID)
    assert exc_info.value.code == "evaluation_not_found"


def test_rl_create_operations_send_idempotency_key():
    sent: list[httpx.Request] = []
    sim = _client(sent).simulation

    sim.rl.evaluations.create(checkpoint_id="ckpt-1", mode="policy_only", policy=POLICY)
    sim.rl.runs.create(policy=POLICY)
    sim.rl.evaluations.create(checkpoint_id="ckpt-1", mode="policy_only", policy=POLICY, idempotency_key="eval-key-1")
    sim.rl.runs.create(policy=POLICY, idempotency_key="run-key-1")

    assert all(req.headers.get("Idempotency-Key") for req in sent)
    assert sent[2].headers["Idempotency-Key"] == "eval-key-1"
    assert sent[3].headers["Idempotency-Key"] == "run-key-1"


def test_rl_wrappers_accept_every_generated_argument():
    import inspect

    from fi.platform.resources import base

    async_client = _async_client([])
    for rl, generated in (
        (_client([]).simulation.rl, (base.SimulationRlRunsResource, base.SimulationRlEvaluationsResource)),
        (async_client.simulation.rl, (base.AsyncSimulationRlRunsResource, base.AsyncSimulationRlEvaluationsResource)),
    ):
        for resource, parent in zip((rl.runs, rl.evaluations), generated):
            expected = set(inspect.signature(parent.create).parameters) - {"self"}
            assert set(inspect.signature(resource.create).parameters) == expected


def test_rl_evaluations_wrapper_preserves_signature_and_omits_explicit_none():
    import inspect

    sent: list[httpx.Request] = []
    sim = _client(sent).simulation

    sig = inspect.signature(sim.rl.evaluations.create)
    assert "checkpoint_id" in sig.parameters
    assert "env_name" in sig.parameters
    assert "idempotency_key" in sig.parameters
    assert "args" not in sig.parameters

    async_client = _async_client([])
    async_sig = inspect.signature(async_client.simulation.rl.evaluations.create)
    assert "checkpoint_id" in async_sig.parameters
    assert "args" not in async_sig.parameters

    sim.rl.evaluations.create(
        checkpoint_id="ckpt-1",
        mode="policy_only",
        policy=POLICY,
        env_name=None,
        trials=None,
        agent_prompt=None,
    )
    sim.rl.runs.create(policy=POLICY, env_name=None, task_specs=None, trials=None)
    eval_body = json.loads(sent[0].content)
    assert "env_name" not in eval_body
    assert "trials" not in eval_body
    assert "agent_prompt" not in eval_body
    run_body = json.loads(sent[1].content)
    assert "env_name" not in run_body
    assert "task_specs" not in run_body
    assert "trials" not in run_body

    from fi.platform.resources.simulation import RlEvalPolicy, RlRunPolicy

    assert RlRunPolicy.__required_keys__ == frozenset({"base_url", "api_key"})
    assert RlRunPolicy.__optional_keys__ == frozenset({"url_mode", "model"})
    assert RlEvalPolicy.__required_keys__ == frozenset({"base_url", "api_key"})
    assert RlEvalPolicy.__optional_keys__ == frozenset({"model"})

    import sys

    for fn, expected_policy in ((sim.rl.evaluations.create, RlEvalPolicy), (sim.rl.runs.create, RlRunPolicy)):
        ann = inspect.signature(fn).parameters["policy"].annotation
        if isinstance(ann, str):
            ann = eval(ann, vars(sys.modules[fn.__module__]))
        assert ann is expected_policy


def test_live_rl_v1_requires_coded_404_when_paired_contract_has_evaluations(tmp_path, monkeypatch):
    from tests.platform import test_all_operations_live as live

    contract = tmp_path / "swagger.json"
    contract.write_text(json.dumps({"paths": {"/simulate/api/rl/v1/evaluations/": {}}}))
    monkeypatch.setenv("FI_PAIRED_PRODUCT_CONTRACT", str(contract))

    def unrouted_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/runs/"):
            return httpx.Response(404, json={"error": "environment_not_found"})
        if request.url.path.endswith("/episodes/"):
            return httpx.Response(404, json={"error": "run_not_found"})
        return httpx.Response(404, text="<h1>Not Found</h1>")

    unrouted_client = fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=httpx.Client(transport=httpx.MockTransport(unrouted_handler)))
    with pytest.raises(AssertionError, match=r"<h1>Not Found</h1>"):
        live.test_rl_v1_operations(unrouted_client)

    def coded_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/runs/") or request.url.path.endswith("/evaluations/"):
            return httpx.Response(404, json={"error": "environment_not_found"})
        if request.url.path.endswith("/episodes/"):
            return httpx.Response(404, json={"error": "run_not_found"})
        return httpx.Response(404, json={"error": "evaluation_not_found"})

    coded_client = fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=httpx.Client(transport=httpx.MockTransport(coded_handler)))
    live.test_rl_v1_operations(coded_client)


def test_live_rl_v1_strict_without_contract_and_lenient_only_when_contract_omits_evaluations(tmp_path, monkeypatch):
    from tests.platform import test_all_operations_live as live

    def unrouted_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/runs/"):
            return httpx.Response(404, json={"error": "environment_not_found"})
        if request.url.path.endswith("/episodes/"):
            return httpx.Response(404, json={"error": "run_not_found"})
        return httpx.Response(404, text="<h1>Not Found</h1>")

    unrouted_client = fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=httpx.Client(transport=httpx.MockTransport(unrouted_handler)))

    # Strict by default when FI_PAIRED_PRODUCT_CONTRACT is unset.
    monkeypatch.delenv("FI_PAIRED_PRODUCT_CONTRACT", raising=False)
    with pytest.raises(AssertionError, match=r"<h1>Not Found</h1>"):
        live.test_rl_v1_operations(unrouted_client)

    # Lenient only when FI_PAIRED_PRODUCT_CONTRACT explicitly omits evaluations.
    older_contract = tmp_path / "older-swagger.json"
    older_contract.write_text(json.dumps({"paths": {"/simulate/api/rl/v1/runs/": {}}}))
    monkeypatch.setenv("FI_PAIRED_PRODUCT_CONTRACT", str(older_contract))
    live.test_rl_v1_operations(unrouted_client)


def test_sdk_reference_documents_rl_episodes_mcp_limit_cap():
    from pathlib import Path

    doc_path = Path(__file__).resolve().parents[3] / "docs" / "sdk-reference" / "simulation.mdx"
    text = doc_path.read_text()
    start = text.index("### simulation.rl.runs.episodes")
    end = text.index("## client.simulation.scenarios", start)
    section = text[start:end]
    assert "list_rl_run_episodes" in section
    assert "caps `limit` at 100" in section
