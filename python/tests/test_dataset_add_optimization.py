"""Dataset.add_optimization names the evaluations of the dataset, not their templates."""

import pytest

from fi.utils.errors import DatasetError

from .test_dataset_add_rows_and_eval import _dataset

EVALUATION = {"id": "evaluation-1", "name": "length_check", "column": "c-prompt"}
UNRELATED = {"id": "evaluation-2", "name": "other_check", "column": "c-answer"}


def _optimize(monkeypatch, *, by_column, stats):
    dataset = _dataset()
    created = []

    def request_with_retry(config, response_handler, max_retries=3):
        if config.url.endswith("/metrics/by-column/"):
            return {"status": True, "result": by_column}
        if config.url.endswith("/optimisation/create/"):
            created.append(config.json)
            return {"status": True}
        assert config.url.endswith("/eval-stats/")
        # As the server: without column_ids every evaluation of the dataset, else those that use the column.
        column = config.params.get("column_ids")
        return {"status": True, "result": [
            template and {**template, "result": [e for e in template["result"] if column in (None, e["column"])]}
            for template in stats
        ]}

    monkeypatch.setattr(dataset, "get_column_id", lambda name: "c-prompt")
    monkeypatch.setattr(dataset, "request_with_retry", request_with_retry)
    dataset.add_optimization(optimization_name="better", prompt_column_name="reply")
    return created[0]


@pytest.mark.parametrize(
    ("by_column", "stats"),
    [
        ([EVALUATION], []),
        # The server leaves some built-in evaluators out of the list by column.
        # A template without statistics is None in the list.
        ([], [None, {"id": "template-1", "name": "length_greater_than", "result": [EVALUATION, UNRELATED]}]),
    ],
    ids=["by-column", "from-stats"],
)
def test_optimization_uses_the_evaluations_of_the_dataset(monkeypatch, by_column, stats):
    body = _optimize(monkeypatch, by_column=by_column, stats=stats)
    assert body["user_eval_template_ids"] == ["evaluation-1"]
    assert body["user_eval_template_mapping"] == {"evaluation-1": "evaluation-1"}


def test_optimization_without_a_finished_evaluation_is_refused(monkeypatch):
    stats = [{"id": "template-1", "name": "length_greater_than", "result": []}]
    with pytest.raises(DatasetError, match="No finished evaluations found"):
        _optimize(monkeypatch, by_column=[], stats=stats)


def test_optimization_is_refused_when_no_evaluation_uses_the_column(monkeypatch):
    stats = [{"id": "template-1", "name": "length_greater_than", "result": [UNRELATED]}]
    with pytest.raises(DatasetError, match="No finished evaluations found"):
        _optimize(monkeypatch, by_column=[], stats=stats)
