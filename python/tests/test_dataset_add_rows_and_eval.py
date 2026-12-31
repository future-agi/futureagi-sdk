"""The legacy ``fi.datasets.Dataset`` client sends add-rows in the server's contract and adds an
evaluation in a futureagi-only install (no ai-evaluation).

The add-rows contract (product ``DatasetAddRowsRequestSerializer``) is strict: a row is an optional
``id`` and ``cells``, and a cell is ``column_name`` and ``value`` only. Any other field is refused.
"""

import importlib.abc
import json
import sys
import uuid
from unittest.mock import MagicMock

import pytest
from fi.datasets.dataset import Dataset, EvalInfoResponseHandler
from fi.datasets.types import Cell, DatasetConfig, Row
from fi.utils.errors import DatasetError, DatasetValidationError, InvalidAuthError
from fi.utils.types import ModelTypes
from requests import Response

DATASET_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")


def _dataset():
    return Dataset(
        dataset_config=DatasetConfig(id=DATASET_ID, name="d", model_type=ModelTypes.GENERATIVE_LLM),
        fi_api_key="k",
        fi_secret_key="s",
        fi_base_url="http://api.test",
    )


def _response(data, status_code=200):
    response = MagicMock(spec=Response)
    response.status_code = status_code
    response.ok = 200 <= status_code < 300
    response.json.return_value = data
    response.text = json.dumps(data)
    response.url = "http://api.test/"
    return response


def _sent(monkeypatch, dataset, answers=()):
    """Record every request config; answer them in order from ``answers`` (default None)."""
    sent, queue = [], list(answers)

    def request_with_retry(config, response_handler, max_retries=3):
        sent.append(config)
        return queue.pop(0) if queue else None

    monkeypatch.setattr(dataset, "request_with_retry", request_with_retry)
    return sent


# ---- add_rows ---------------------------------------------------------------------------------------------------


def test_rows_go_out_with_only_the_fields_the_contract_takes(monkeypatch):
    dataset = _dataset()
    sent = _sent(monkeypatch, dataset)
    row = Row(cells=[Cell(column_name="question", value="hi"), Cell(column_name="answer", value=None)])

    dataset.add_rows([row])

    (config,) = sent
    assert config.url == f"http://api.test/model-hub/develops/{DATASET_ID}/add_rows/"
    assert config.json == {
        "rows": [{"id": str(row.id), "cells": [{"column_name": "question", "value": "hi"}, {"column_name": "answer", "value": None}]}]
    }


def test_dict_rows_go_out_in_the_same_shape(monkeypatch):
    dataset = _dataset()
    sent = _sent(monkeypatch, dataset)

    dataset.add_rows([{"cells": [{"column_name": "question", "value": {"nested": [1, 2]}}]}])

    (row,) = sent[0].json["rows"]
    assert set(row) == {"id", "cells"}
    uuid.UUID(row["id"])
    assert row["cells"] == [{"column_name": "question", "value": {"nested": [1, 2]}}]


def test_stored_cell_fields_are_never_sent(monkeypatch):
    dataset = _dataset()
    sent = _sent(monkeypatch, dataset)
    stored_like = Cell(column_name="question", value="hi", metadata={"k": "v"}, status="passed", failure_reason="x",
                       value_infos=[{"a": 1}])

    dataset.add_rows([Row(cells=[stored_like])])

    assert sent[0].json["rows"][0]["cells"] == [{"column_name": "question", "value": "hi"}]


def test_a_cell_without_a_column_name_is_refused_before_sending(monkeypatch):
    dataset = _dataset()
    sent = _sent(monkeypatch, dataset)

    with pytest.raises(DatasetValidationError, match="column_name"):
        dataset.add_rows([Row(cells=[Cell(value="hi")])])
    assert sent == []


# ---- add_evaluation without ai-evaluation ----------------------------------------------------------------------


class _NoAiEvaluation(importlib.abc.MetaPathFinder):
    """Makes ``fi.evals`` (the retired ai-evaluation package) unimportable, as in a futureagi-only install."""

    def find_spec(self, name, path, target=None):
        if name == "fi.evals" or name.startswith("fi.evals."):
            raise ImportError(f"No module named {name!r}")
        return None


@pytest.fixture
def without_ai_evaluation(monkeypatch):
    for name in [n for n in sys.modules if n == "fi.evals" or n.startswith("fi.evals.")]:
        monkeypatch.delitem(sys.modules, name)
    finder = _NoAiEvaluation()
    sys.meta_path.insert(0, finder)
    yield
    sys.meta_path.remove(finder)


def test_add_evaluation_works_without_ai_evaluation(monkeypatch, without_ai_evaluation):
    with pytest.raises(ImportError):
        importlib.import_module("fi.evals")
    dataset = _dataset()
    columns = {"text": "aaaaaaaa-0000-0000-0000-000000000001", "expected_text": "aaaaaaaa-0000-0000-0000-000000000002"}
    monkeypatch.setattr(dataset, "get_column_id", lambda name: columns.get(name))
    sent = _sent(
        monkeypatch,
        dataset,
        answers=[
            [{"name": "Equals", "eval_id": 7, "id": "t-uuid"}],  # get-evals
            {"id": "t-uuid", "config": {"required_keys": ["text", "expected_text"]}},  # eval/7
            None,  # add_user_eval
        ],
    )

    dataset.add_evaluation(
        name="eq",
        eval_template="equals",
        required_keys_to_column_names={"text": "text", "expected_text": "expected_text"},
        model="turing_flash",
        run=False,
    )

    assert len(sent) == 3
    get_evals, eval_info, add_eval = sent
    assert add_eval.json["model"] == "turing_flash"
    assert get_evals.url.endswith("/sdk/api/v1/get-evals/") and eval_info.url.endswith("/sdk/api/v1/eval/7/")
    assert add_eval.url == f"http://api.test/model-hub/develops/{DATASET_ID}/add_user_eval/"
    assert add_eval.json["template_id"] == "t-uuid" and add_eval.json["run"] is False
    assert add_eval.json["config"]["mapping"] == columns


CODE_EVALUATOR = {"name": "same_answer", "eval_id": 0, "id": "t-code", "config": {"required_keys": []}}


def _add_code_evaluation(monkeypatch, mapping, evaluator=CODE_EVALUATOR):
    """Add an evaluation to a dataset with the columns ``answer`` and ``truth``; return its requests."""
    dataset = _dataset()
    monkeypatch.setattr(dataset, "get_column_id", {"answer": "c-answer", "truth": "c-truth"}.get)
    sent = _sent(monkeypatch, dataset, answers=[[evaluator]])
    dataset.add_evaluation(
        name="same", eval_template="same_answer", required_keys_to_column_names=mapping, model="gpt-4o-mini"
    )
    return [config.json for config in sent if config.url.endswith("/add_user_eval/")]


@pytest.mark.parametrize(
    "keys",
    [{"required_keys": []}, {}, {"required_keys": ["output"], "optional_keys": ["expected"]}],
    ids=["none", "not-given", "optional"],
)
def test_every_mapped_column_reaches_an_evaluator(monkeypatch, keys):
    evaluator = {**CODE_EVALUATOR, "config": keys}
    [add] = _add_code_evaluation(monkeypatch, {"output": "answer", "expected": "truth"}, evaluator)
    assert add["config"]["mapping"] == {"output": "c-answer", "expected": "c-truth"}


@pytest.mark.parametrize("extra", ["truth", "no such column", None, ""])
def test_a_key_that_an_evaluator_does_not_declare_is_left_out(monkeypatch, caplog, extra):
    evaluator = {**CODE_EVALUATOR, "config": {"required_keys": ["output"]}}
    [add] = _add_code_evaluation(monkeypatch, {"output": "answer", "summary": extra}, evaluator)
    assert add["config"]["mapping"] == {"output": "c-answer"}
    assert "has no input 'summary'" in caplog.text


@pytest.mark.parametrize("keys", [{"required_keys": []}, {"required_keys": ["output"], "optional_keys": ["expected"]}], ids=str)
def test_an_optional_input_may_be_none(monkeypatch, keys):
    evaluator = {**CODE_EVALUATOR, "config": keys}
    [add] = _add_code_evaluation(monkeypatch, {"output": "answer", "expected": None}, evaluator)
    assert add["config"]["mapping"] == {"output": "c-answer"}


@pytest.mark.parametrize("keys", [{"required_keys": []}, {"required_keys": ["output"], "optional_keys": ["expected"]}], ids=str)
@pytest.mark.parametrize("column", ["trth", ""])
def test_a_column_that_does_not_exist_is_left_out_when_nothing_needs_it(monkeypatch, caplog, keys, column):
    """The released version ignores it, and the evaluator may score right without it."""
    [add] = _add_code_evaluation(monkeypatch, {"output": "answer", "expected": column}, {**CODE_EVALUATOR, "config": keys})
    assert add["config"]["mapping"] == {"output": "c-answer"}
    assert f"has no column '{column}' for the input 'expected'" in caplog.text


@pytest.mark.parametrize(
    ("column", "error", "message"),
    [
        ("trth", DatasetError, "Column 'trth' \\(mapped from key 'expected'\\) not found"),
        ("", DatasetValidationError, "key 'expected' cannot be empty"),
    ],
)
def test_a_required_key_needs_a_column(monkeypatch, column, error, message):
    evaluator = {**CODE_EVALUATOR, "config": {"required_keys": ["output", "expected"]}}
    with pytest.raises(error, match=message):
        _add_code_evaluation(monkeypatch, {"output": "answer", "expected": column}, evaluator)


@pytest.mark.parametrize("kind", ["CustomPromptEvaluator", "AgentEvaluator", "DeterministicEvaluator"])
@pytest.mark.parametrize("mapping", [{"output": "answer"}, {"row": "no such column"}, {"model": "truth"}], ids=str)
def test_an_evaluator_with_a_prompt_and_no_variables_gets_no_mapping(monkeypatch, caplog, kind, mapping):
    evaluator = {**CODE_EVALUATOR, "config": {"required_keys": [], "eval_type_id": kind}}
    [add] = _add_code_evaluation(monkeypatch, mapping, evaluator)
    assert add["config"]["mapping"] == {}
    assert f"has no input '{next(iter(mapping))}'" in caplog.text


def test_the_dataset_module_imports_nothing_from_ai_evaluation():
    import ast

    import fi.datasets.dataset as module

    tree = ast.parse(open(module.__file__, encoding="utf-8").read())
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    assert not {name for name in imported if name == "fi.evals" or name.startswith("fi.evals.")}


# ---- the eval-info handler -------------------------------------------------------------------------------------


def test_eval_info_handler_returns_the_result():
    assert EvalInfoResponseHandler.parse(_response({"status": True, "result": [{"name": "equals"}]})) == [{"name": "equals"}]


def test_eval_info_handler_refuses_a_body_without_a_result():
    with pytest.raises(DatasetError, match="Unexpected evaluation info response"):
        EvalInfoResponseHandler.parse(_response({"status": True}))


@pytest.mark.parametrize("status_code", [401, 403])
def test_eval_info_handler_names_an_auth_failure(status_code):
    with pytest.raises(InvalidAuthError):
        EvalInfoResponseHandler.parse(_response({"detail": "no"}, status_code=status_code))


def test_eval_info_handler_names_any_other_failure():
    with pytest.raises(DatasetError, match="500"):
        EvalInfoResponseHandler.parse(_response({"detail": "boom"}, status_code=500))
