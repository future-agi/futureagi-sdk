from __future__ import annotations

import asyncio
import uuid
from typing import Any

import fi.platform.resources.evals as evals_module
import pytest
from fi.platform.resources.evals import AsyncEvals, Evals
from fi.platform.resources.experiments import (
    AsyncExperiments,
    EvalMetric,
    Experiments,
    InlineMessagesSource,
    PromptSource,
)


class _SyncTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None, Any]] = []

    def raw(self, method: str, path: str, *, query=None, body=None, unwrap=None, options=None):
        self.calls.append((method, path, query, body))
        return {"result": {"experiment_id": "exp-1", "run_id": "run-1", "status": "started"}}


class _AsyncTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None, Any]] = []

    async def raw(self, method: str, path: str, *, query=None, body=None, unwrap=None, options=None):
        self.calls.append((method, path, query, body))
        return {"result": {"experiment_id": "exp-1", "run_id": "run-1", "status": "started"}}


@pytest.mark.parametrize("field", ["score", "scores", "passed"])
def test_upload_results_rejects_inline_scores_before_network(field: str) -> None:
    transport = _SyncTransport()
    with pytest.raises(ValueError, match="does not accept inline"):
        Experiments(transport).upload_results(
            [{"example_id": "row-1", field: False}], create=False
        )
    assert transport.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["score", "scores", "passed"])
async def test_async_upload_results_rejects_inline_scores_before_network(field: str) -> None:
    transport = _AsyncTransport()
    with pytest.raises(ValueError, match="does not accept inline"):
        await AsyncExperiments(transport).upload_results(
            [{"example_id": "row-1", field: False}], create=False
        )
    assert transport.calls == []


def test_experiments_run_normalizes_uuid_dataset_and_rejects_llm_inline_messages() -> None:
    dataset_id = uuid.uuid4()
    transport = _SyncTransport()
    run = Experiments(transport).run(
        name="uuid-run",
        dataset_id=dataset_id,  # type: ignore[arg-type]
        sources=[PromptSource(prompt_id="p-1", prompt_version="v-1", model="m")],
        evaluations=[EvalMetric(template_id="t-1", name="quality")],
    )
    assert run.experiment_id == "exp-1"
    assert transport.calls[0][3]["dataset_id"] == str(dataset_id)

    with pytest.raises(ValueError, match="InlineMessagesSource.*llm"):
        Experiments(_SyncTransport()).run(
            name="bad-inline",
            dataset_id="ds-1",
            sources=[InlineMessagesSource(messages=[{"role": "user", "content": "hi"}], model="m")],
            evaluations=[EvalMetric(template_id="t-1", name="quality")],
        )


@pytest.mark.asyncio
async def test_async_experiments_run_normalizes_uuid_dataset() -> None:
    dataset_id = uuid.uuid4()
    transport = _AsyncTransport()
    run = await AsyncExperiments(transport).run(
        name="uuid-run",
        dataset_id=dataset_id,  # type: ignore[arg-type]
        sources=[PromptSource(prompt_id="p-1", prompt_version="v-1", model="m")],
        evaluations=[EvalMetric(template_id="t-1", name="quality")],
    )
    assert run.experiment_id == "exp-1"
    assert transport.calls[0][3]["dataset_id"] == str(dataset_id)


@pytest.mark.parametrize("identifier", ["row-1", uuid.uuid4()])
def test_experiments_run_normalizes_scalar_row_and_split_ids(identifier: Any) -> None:
    transport = _SyncTransport()
    Experiments(transport).run(
        name="scalar-identifiers",
        dataset_id="ds-1",
        row_ids=identifier,  # type: ignore[arg-type]
        split_ids=identifier,  # type: ignore[arg-type]
        sources=[PromptSource(prompt_id="p-1", prompt_version="v-1", model="m")],
        evaluations=[EvalMetric(template_id="t-1", name="quality")],
    )
    expected = str(identifier) if isinstance(identifier, uuid.UUID) else identifier
    assert transport.calls[0][3]["row_ids"] == [expected]
    assert transport.calls[0][3]["split_ids"] == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["row-1", uuid.uuid4()])
async def test_async_experiments_run_normalizes_scalar_row_and_split_ids(identifier: Any) -> None:
    transport = _AsyncTransport()
    await AsyncExperiments(transport).run(
        name="scalar-identifiers",
        dataset_id="ds-1",
        row_ids=identifier,  # type: ignore[arg-type]
        split_ids=identifier,  # type: ignore[arg-type]
        sources=[PromptSource(prompt_id="p-1", prompt_version="v-1", model="m")],
        evaluations=[EvalMetric(template_id="t-1", name="quality")],
    )
    expected = str(identifier) if isinstance(identifier, uuid.UUID) else identifier
    assert transport.calls[0][3]["row_ids"] == [expected]
    assert transport.calls[0][3]["split_ids"] == [expected]


@pytest.mark.asyncio
async def test_async_experiments_run_rejects_llm_inline_messages() -> None:
    with pytest.raises(ValueError, match="InlineMessagesSource.*llm"):
        await AsyncExperiments(_AsyncTransport()).run(
            name="bad-inline",
            dataset_id="ds-1",
            sources=[InlineMessagesSource(messages=[{"role": "user", "content": "hi"}], model="m")],
            evaluations=[EvalMetric(template_id="t-1", name="quality")],
        )


@pytest.mark.parametrize("async_mode", [False, True])
def test_evals_run_normalizes_uuid_dataset(monkeypatch: pytest.MonkeyPatch, async_mode: bool) -> None:
    dataset_id = uuid.uuid4()
    captured: dict[str, Any] = {}

    def fake_dataset_run(*args: Any) -> None:
        captured["dataset_id"] = args[3]

    monkeypatch.setattr(evals_module, "_dataset_run", fake_dataset_run)
    if async_mode:
        async def fake_adrive(steps: Any) -> Any:
            return steps

        monkeypatch.setattr(evals_module, "_adrive", fake_adrive)
        result = asyncio.run(
            AsyncEvals(_AsyncTransport()).run(
                dataset=dataset_id,  # type: ignore[arg-type]
                eval_templates="template-1",
                wait=False,
            )
        )
    else:
        monkeypatch.setattr(evals_module, "_drive", lambda steps: steps)
        result = Evals(_SyncTransport()).run(
            dataset=dataset_id,  # type: ignore[arg-type]
            eval_templates="template-1",
            wait=False,
        )
    assert result is None
    assert captured["dataset_id"] == str(dataset_id)


def test_evaluate_external_run_requires_scope_without_version() -> None:
    transport = _SyncTransport()
    exps = Experiments(transport)
    with pytest.raises(ValueError, match="evaluator_version_id.*item_ids.*mapping"):
        exps.evaluate_external_run("run-1", evaluator_metric_id="metric-1")
    assert transport.calls == []

    result = exps.evaluate_external_run(
        "run-1",
        evaluator_metric_id="metric-1",
        item_ids=["row-1"],
        mapping={"output": "output"},
    )
    assert result["experiment_id"] == "exp-1"
    assert transport.calls[-1][3]["item_ids"] == ["row-1"]
    assert transport.calls[-1][3]["mapping"] == {"output": "output"}


@pytest.mark.parametrize("async_mode", [False, True])
def test_external_run_calls_take_uuid_objects(async_mode: bool) -> None:
    dataset, run, metric, version, item = (uuid.uuid4() for _ in range(5))
    transport = _AsyncTransport() if async_mode else _SyncTransport()
    exps: Any = AsyncExperiments(transport) if async_mode else Experiments(transport)
    upload = exps.upload_results(
        [{"row_id": item, "output": "x"}],
        dataset_id=dataset, run_id=run, experiment_id=item, evaluator_metric_ids=[metric],
    )
    if async_mode:
        asyncio.run(upload)
    created, stored = transport.calls[0], transport.calls[1]
    assert created[3]["run_id"] == str(run)
    assert created[3]["dataset_id"] == str(dataset)
    assert created[3]["experiment_id"] == str(item)
    assert created[3]["evaluator_metric_ids"] == [str(metric)]
    assert stored[3]["items"][0]["example_id"] == str(item)

    transport.calls.clear()
    scored = exps.evaluate_external_run(
        run, evaluator_metric_id=metric, eval_run_id=item, evaluator_version_id=version, item_ids=[item]
    )
    if async_mode:
        asyncio.run(scored)
    assert transport.calls[0][1] == f"/model-hub/experiment-runs/{run}/evaluate/"
    assert transport.calls[0][3] == {
        "run_id": str(item), "evaluator_metric_id": str(metric),
        "evaluator_version_id": str(version), "item_ids": [str(item)],
    }

    transport.calls.clear()
    row = {"row_id": item, "score_refs": [{"metric_id": metric, "evaluator_version_id": version, "value": 0.75}]}
    for call in (lambda: exps.get_external_run(run), lambda: exps.upload_results([row], run_id=run, create=False)):
        result = call()
        if async_mode:
            asyncio.run(result)
    assert transport.calls[0][1] == f"/model-hub/experiment-runs/{run}/"
    assert transport.calls[1][3]["items"][0]["score_refs"] == [
        {"metric_id": str(metric), "evaluator_version_id": str(version), "value": 0.75}
    ]


@pytest.mark.parametrize("async_mode", [False, True])
def test_add_variant_does_not_replace_all_sources_by_none(async_mode: bool) -> None:
    transport = _AsyncTransport() if async_mode else _SyncTransport()
    exps = AsyncExperiments(transport) if async_mode else Experiments(transport)
    source = PromptSource(prompt_id="p-1", prompt_version="v-1", model="gpt-4o")

    def add(**kwargs: Any) -> None:
        result = exps.add_variant("exp-1", **kwargs)
        if async_mode:
            asyncio.run(result)

    for empty in ([], (), iter([])):
        with pytest.raises(ValueError, match="sources is empty.*nothing was sent"):
            add(sources=empty, append_only=False)
    assert transport.calls == []

    add(sources=[source], append_only=False)
    assert transport.calls[0][3]["append_only"] is False
    assert len(transport.calls[0][3]["prompt_config"]) == 1

    # None, as a wrapper passes it on, is the default and does not replace the other sources.
    add(sources=[source], append_only=None)
    add(sources=[source])
    assert [call[3]["append_only"] for call in transport.calls[1:]] == [True, True]


def test_refused_scores_name_what_the_server_needs() -> None:
    with pytest.raises(
        ValueError,
        match=r"evaluator_metric_ids.*evaluate_external_run\(\).*evaluator_version_id.*mapping.*score_refs",
    ):
        Experiments(_SyncTransport()).upload_results([{"row_id": "r-1", "scores": {"a": 1}}], dataset_id="ds-1")


@pytest.mark.asyncio
async def test_async_evaluate_external_run_requires_scope_without_version() -> None:
    transport = _AsyncTransport()
    exps = AsyncExperiments(transport)
    with pytest.raises(ValueError, match="evaluator_version_id.*item_ids.*mapping"):
        await exps.evaluate_external_run("run-1", evaluator_metric_id="metric-1")
    assert transport.calls == []
    await exps.evaluate_external_run(
        "run-1",
        evaluator_metric_id="metric-1",
        item_ids=["row-1"],
        mapping={"output": "output"},
    )
    assert transport.calls[-1][3]["mapping"] == {"output": "output"}
