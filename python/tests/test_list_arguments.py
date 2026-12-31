"""A list argument given as one value (no backend): it is sent as a list of one, or refused."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from typing import Any, Dict, List

import httpx
import pytest
from fi.experiments import A2ASource, ClassifySource, ConditionalSource, ExtractEntitiesSource, InlineMessagesSource
from fi.platform import AsyncClient, Client
from fi.prompt.client import PromptFallbackSelector, _build_selector_chain
from fi.prompt.types import UserMessage
from fi.sandbox import AsyncSandboxes, Sandboxes
from fi.utils._lists import as_list, one_list
from pydantic import BaseModel, RootModel

U = "11111111-1111-4111-8111-111111111111"
V = "22222222-2222-4222-8222-222222222222"
SOURCE = {"prompt_id": U, "prompt_version": U, "name": "p", "model": "m"}
METRIC = {"template_id": V, "name": "e"}
MESSAGE = {"role": "user", "content": "hi"}
CLIENT = {"api_key": "k", "secret_key": "s", "base_url": "https://backend.test", "max_retries": 0}
ROWS = [{"row_id": U, "cells": [{"column_id": "c", "value": "no"}]}, {"row_id": V, "cells": [{"column_id": "c", "value": "yes"}]}]


def _call(call, value, *, use_async):
    """What `call` sends, and its result."""
    requests = []

    def answer(request):
        if request.method != "GET":
            requests.append(f"{request.method} {request.url} {request.read().decode()}")
        result = {"id": U, "run_id": U, "experiment_id": U, "column_config": [{"id": "c", "name": "col"}], "table": ROWS}
        return httpx.Response(200, json={"status": True, "result": result})

    async def awaited():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            result = call(AsyncClient(**CLIENT, http_client=http), value)
            return await result if inspect.isawaitable(result) else result

    if use_async:
        result = asyncio.run(awaited())
    else:
        with httpx.Client(transport=httpx.MockTransport(answer)) as http:
            result = call(Client(**CLIENT, http_client=http), value)
    return requests, result


def _run(c, **given):
    return c.experiments.run(**{"name": "n", "dataset_id": U, "sources": [SOURCE], "evaluations": [METRIC], **given})


def _trace_run(c, **given):
    return c.experiments.create_trace_run(U, dataset_version_id=U, **given)


def _upload(c, **given):
    return c.experiments.upload_results([{"example_id": V}], run_id=U, dataset_version_id=U, **given)


ONE_VALUE = {
    "run sources": (lambda c, x: _run(c, sources=x), SOURCE),
    "run evaluations": (lambda c, x: _run(c, evaluations=x), METRIC),
    "run row_ids": (lambda c, x: _run(c, row_ids=x), V),
    "run split_ids": (lambda c, x: _run(c, split_ids=x), V),
    "messages of a source": (
        lambda c, x: _run(c, sources=[InlineMessagesSource(messages=x, model="m")], experiment_type="tts"),
        MESSAGE,
    ),
    "messages of a mapping": (
        lambda c, x: _run(c, sources=[{"messages": x, "model": "m"}], experiment_type="tts"),
        MESSAGE,
    ),
    "data_columns of a source": (lambda c, x: _run(c, sources=[A2ASource(card_url="https://a.test", data_columns=x)]), "answer"),
    "data_columns of a mapping": (lambda c, x: _run(c, sources=[{"card_url": "https://a.test", "data_columns": x}]), "answer"),
    "delete": (lambda c, x: c.experiments.delete(x), V),
    "rerun experiment_ids": (lambda c, x: c.experiments.rerun(U, experiment_ids=x), V),
    "rerun_cells source_ids": (lambda c, x: c.experiments.rerun_cells(U, source_ids=x), V),
    "rerun_cells cells": (lambda c, x: c.experiments.rerun_cells(U, cells=x), {"column_id": U, "row_id": V}),
    "rerun_cells rows of a column": (lambda c, x: c.experiments.rerun_cells(U, cells={U: x}), V),
    "rerun_cells user_eval_metric_ids": (lambda c, x: c.experiments.rerun_cells(U, user_eval_metric_ids=x), V),
    "compare eval_template_ids": (lambda c, x: c.experiments.compare(U, eval_template_ids=x), V),
    "run_evaluations eval_template_ids": (lambda c, x: c.experiments.run_evaluations(U, eval_template_ids=x), V),
    "run_evaluations evaluation_ids": (lambda c, x: c.experiments.run_evaluations(U, evaluation_ids=x), V),
    "create_trace_run filters": (lambda c, x: _trace_run(c, filters=x), {"column_id": V}),
    "create_trace_run evaluator_metric_ids": (lambda c, x: _trace_run(c, evaluator_metric_ids=x), V),
    "create_trace_run evaluations": (lambda c, x: _trace_run(c, evaluations=x), {"name": "e", "template_id": V}),
    "create_trace_run evaluations (id)": (lambda c, x: _trace_run(c, evaluations=x), V),
    "quick_test sources": (lambda c, x: c.experiments.quick_test(U, sources=x), SOURCE),
    "carry_over_preview sources": (
        lambda c, x: c.experiments.carry_over_preview(carry_over_from_experiment_id=U, dataset_id=U, sources=x), SOURCE),
    "carry_over_preview evaluations": (
        lambda c, x: c.experiments.carry_over_preview(
            carry_over_from_experiment_id=U, dataset_id=U, sources=[SOURCE], evaluations=x), METRIC),
    "add_variant sources": (lambda c, x: c.experiments.add_variant(U, sources=x), SOURCE),
    "add_variant evaluations": (lambda c, x: c.experiments.add_variant(U, sources=[SOURCE], evaluations=x), METRIC),
    "create_run changes": (lambda c, x: c.experiments.create_run(U, changes=x), {"axis": "model", "field": "id", "value": V}),
    "create_run sources": (lambda c, x: c.experiments.create_run(U, sources=x), {**SOURCE, "model": V}),
    "set_schedule notification_emails": (
        lambda c, x: c.experiments.set_schedule(U, frequency="daily", notification_emails=x), "a@b.test"),
    "evaluate_external_run item_ids": (
        lambda c, x: c.experiments.evaluate_external_run(
            U, evaluator_metric_id=U, eval_run_id=U, item_ids=x, mapping={"output": "output"}
        ), V),
    "upload_results items": (lambda c, x: c.experiments.upload_results(x, run_id=U), {"example_id": V}),
    "upload_results expected_items": (lambda c, x: _upload(c, expected_items=x), {"example_id": "planned"}),
    "upload_results evaluator_metric_ids": (lambda c, x: _upload(c, evaluator_metric_ids=x), "metric"),
    "start_review example_ids": (lambda c, x: c.experiments.start_review(U, name="n", example_ids=x), V),
    "start_review row_ids": (lambda c, x: c.experiments.start_review(U, name="n", row_ids=x), V),
    "start_review label_ids": (lambda c, x: c.experiments.start_review(U, name="n", label_ids=x), V),
    "classify labels": (lambda c, x: c.datasets.run_classify_column(U, ClassifySource(column_id=U, labels=x)), "spam"),
    "conditional conditions": (
        lambda c, x: c.datasets.run_conditional_column(U, ConditionalSource(new_column_name="n", conditions=x)), {"if": "a"}),
    "conditional config": (
        lambda c, x: c.datasets.run_conditional_column(U, ConditionalSource(new_column_name="n", config=x)), {"if": "a"}),
    "extract entities": (
        lambda c, x: c.datasets.run_extract_entities(U, ExtractEntitiesSource(column_id=U, entities=x)), "person"),
    "run_prompt messages": (lambda c, x: c.datasets.run_prompt(U, name="n", model="m", messages=x), MESSAGE),
    "run_prompt messages (model object)": (
        lambda c, x: c.datasets.run_prompt(U, name="n", model="m", messages=x), UserMessage(content="hi")),
    "run_prompt_for_rows run_prompt_ids": (
        lambda c, x: c.datasets.run_prompt_for_rows(U, run_prompt_ids=x, row_ids=[U]), V),
    "run_prompt_for_rows row_ids": (lambda c, x: c.datasets.run_prompt_for_rows(U, run_prompt_ids=[U], row_ids=x), V),
    "evaluate_rows user_eval_metric_ids": (lambda c, x: c.datasets.evaluate_rows(U, user_eval_metric_ids=x, row_ids=[U]), V),
    "evaluate_rows eval_ids": (lambda c, x: c.datasets.evaluate_rows(U, eval_ids=x, row_ids=[U]), V),
    "evaluate_rows row_ids": (lambda c, x: c.datasets.evaluate_rows(U, eval_ids=[U], row_ids=x), V),
    "start_evals user_eval_ids": (lambda c, x: c.datasets.start_evals(U, user_eval_ids=x), V),
    "start_evals eval_ids": (lambda c, x: c.datasets.start_evals(U, eval_ids=x), V),
    "run_optimization messages": (lambda c, x: c.datasets.run_optimization(U, messages=x), MESSAGE),
    "run_optimization user_eval_template_ids": (lambda c, x: c.datasets.run_optimization(U, user_eval_template_ids=x), V),
    "run_optimization eval_ids": (
        lambda c, x: c.datasets.run_optimization(U, optimizer_algorithm="a", column_id=U, eval_ids=x), V),
    "run_expression_column reads": (lambda c, x: c.datasets.run_expression_column(U, name="n", expr="e", reads=x), "question"),
    "compare dataset_ids": (lambda c, x: c.datasets.compare(U, base_column_name="b", dataset_ids=x), V),
    "compare common_column_names": (
        lambda c, x: c.datasets.compare(U, base_column_name="b", dataset_ids=[U], common_column_names=x), "question"),
    "run_agent_graph row_ids": (lambda c, x: c.datasets.run_agent_graph(U, row_ids=x), V),
    "score_run_remote row_ids": (lambda c, x: c.datasets.score_run_remote(U, run_id=U, row_ids=x), V),
    "spans.ingest": (lambda c, x: c.spans.ingest(x), {"name": "root"}),
    "providers models_list": (
        lambda c, x: c.gateway.providers.create(provider_name="p", credentials={}, models_list=x), "gpt"),
    "api_keys allowed_models": (lambda c, x: c.gateway.api_keys.create(name="n", allowed_models=x), "gpt"),
    "api_keys allowed_providers": (lambda c, x: c.gateway.api_keys.create(name="n", allowed_providers=x), "openai"),
}


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("name", ONE_VALUE)
def test_one_value_for_a_list_argument_is_a_list_of_one(name, use_async):
    call, value = ONE_VALUE[name]
    sent, _ = _call(call, [value], use_async=use_async)
    assert _call(call, value, use_async=use_async)[0] == sent
    text = value if isinstance(value, str) else list(dict(value).values())[-1]
    assert json.dumps(text) in "".join(sent) or f"entities: {text}" in "".join(sent)


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("argument, value", [("row_ids", V), ("fields", "col")])
def test_get_examples_takes_one_row_id_or_field(argument, value, use_async):
    def call(c, x):
        return c.datasets.get_examples(U, **{argument: x})

    result = _call(call, value, use_async=use_async)[1]
    assert result == _call(call, [value], use_async=use_async)[1]
    assert "yes" in json.dumps(result)
    assert result == _call(call, (x for x in [value]), use_async=use_async)[1]


class _ListModel(RootModel[List[Dict[str, Any]]]):
    def __iter__(self):
        return iter(self.root)


class _BatchModel(BaseModel):
    spans: List[Dict[str, Any]]

    def __iter__(self):
        return iter(self.spans)


class _Sequence:
    def __init__(self, items):
        self.items = items

    def __getitem__(self, index):
        return self.items[index]


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("batch", [
    tuple, _ListModel, lambda spans: _BatchModel(spans=spans), _Sequence, lambda spans: (span for span in spans),
    lambda spans: dict(enumerate(spans)).values(),
])
def test_spans_ingest_takes_any_batch(batch, use_async):
    spans = [{"name": "a"}, {"name": "b"}]
    sent, _ = _call(lambda c, x: c.spans.ingest(x), spans, use_async=use_async)
    assert _call(lambda c, x: c.spans.ingest(x), batch(spans), use_async=use_async)[0] == sent


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("nothing", [[], {}, "", b""])
def test_spans_ingest_takes_an_empty_batch(nothing, use_async):
    (sent,), _ = _call(lambda c, x: c.spans.ingest(x), nothing, use_async=use_async)
    assert sent.endswith(" []")


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("argument", ["allow_domains", "deny_domains"])
def test_one_domain_of_a_network_policy_is_a_list_of_one(argument, use_async):
    def call(c, x):
        return (AsyncSandboxes if use_async else Sandboxes)(c).network_policy_set("sb", **{argument: x})

    (sent,), _ = _call(call, "evil.test", use_async=use_async)
    assert json.loads(sent.split(" ", 2)[2]) == {argument: ["evil.test"]}


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("call, reason", [
    (lambda c, _: c.experiments.run_evaluations(U, eval_template_ids=[U], evaluation_ids=[V]),
     "only one of eval_template_ids and evaluation_ids"),
    (lambda c, _: c.datasets.evaluate_rows(U, eval_ids=[U], eval_id=V, row_ids=[V]), "only one of eval_ids and eval_id"),
    (lambda c, _: _trace_run(c, evaluator_metric_ids=[U], evaluations=[V]), "only one of evaluator_metric_ids and evaluations"),
    (lambda c, _: _trace_run(c, evaluations=[{"name": "e"}]), "needs the id of a saved evaluator"),
    (lambda c, _: c.experiments.quick_test(U, sources=[SOURCE, SOURCE]), "takes one source, not 2"),
    (lambda c, _: c.experiments.quick_test(U, config={"kind": "prompt"}, sources=[SOURCE]), "config or sources"),
    (lambda c, _: c.experiments.create_run(U, sources=[SOURCE, SOURCE]), "takes one source, not 2"),
    (lambda c, _: c.experiments.create_run(U, changes=[], sources=[SOURCE]), "changes or sources"),
    (lambda c, _: c.experiments.compare(U, compare_experiment_ids=[V]), "cannot send 'compare_experiment_ids'"),
    (lambda c, _: c.experiments.start_review(U, name="n", reviewer_ids=[V]), "cannot send 'reviewer_ids'"),
    (lambda c, _: c.datasets.run_extract_entities(
        U, ExtractEntitiesSource(column_id=U, instruction="i", entities=["person"])), "instruction or entities"),
    (lambda c, _: c.datasets.run_optimization(U, optimizer_algorithm="a", column_id=U, messages=[MESSAGE]),
     "messages cannot be sent"),
])
def test_a_list_that_cannot_be_sent_is_refused(call, reason, use_async):
    with pytest.raises(ValueError, match=re.escape(reason)):
        _call(call, None, use_async=use_async)


@pytest.mark.parametrize("selector", [{"label": "staging"}, PromptFallbackSelector(label="staging")])
def test_one_fallback_selector_is_a_chain_of_one(selector):
    def chain(value):
        return _build_selector_chain(
            version=None, label=None, environment=None, fallback_selector=None, fallback_chain=value,
            allow_default_fallback=False)

    assert chain(selector) == chain([selector])
    assert chain(selector)[0][-1][1] == "staging"


def test_as_list_and_one_list():
    assert [as_list("ab"), as_list(("ab",)), as_list({"a": 1}), as_list(i for i in "ab")] == [["ab"], ["ab"], [{"a": 1}], ["a", "b"]]
    with pytest.raises(TypeError, match="A list is needed, not None"):
        as_list(None)

    def fails():
        yield 1
        raise TypeError("from the generator")

    with pytest.raises(TypeError, match="from the generator"):
        as_list(fails())
    assert one_list(a=None, b=None) is None
    assert one_list(a=None, b="x") == ["x"]
