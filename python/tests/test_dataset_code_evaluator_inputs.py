"""``Dataset.add_evaluation`` refuses a mapping that certainly leaves out an input of a code evaluator."""

import pytest
from fi.utils.errors import DatasetValidationError

from .test_dataset_add_rows_and_eval import _dataset, _sent

POSITIONAL = "def evaluate(output, expected):\n    return output == expected\n"
WITH_DEFAULT = "def evaluate(output, expected=None):\n    return bool(output)\n"


def _add_evaluation(monkeypatch, code, mapping, *more_answers):
    """The requests of a dataset, and a call that adds an evaluation with an evaluator that runs ``code``."""
    dataset = _dataset()
    monkeypatch.setattr(dataset, "get_column_id", lambda name: f"id-of-{name}")
    evaluator = {"name": "same", "eval_id": 0, "id": "t-1", "config": {"required_keys": [], "code": code, "language": "python"}}
    sent = _sent(monkeypatch, dataset, answers=[[evaluator], *more_answers])
    return sent, lambda: dataset.add_evaluation(
        name="same", eval_template="same", required_keys_to_column_names=mapping, model="turing_flash"
    )


@pytest.mark.parametrize("mapping", [{"output": "answer"}, {"output": "answer", "expected": None}], ids=["absent", "none"])
def test_an_input_without_a_default_may_not_be_left_out(monkeypatch, mapping):
    sent, add = _add_evaluation(monkeypatch, POSITIONAL, mapping, {"code": POSITIONAL, "version_count": 1})
    with pytest.raises(DatasetValidationError, match="'same' needs a value for 'expected'"):
        add()
    assert not [config for config in sent if config.url.endswith("/add_user_eval/")]


@pytest.mark.parametrize(
    ("code", "mapping", "answers"),
    [
        (POSITIONAL, {"output": "answer", "expected": "truth"}, []),
        (WITH_DEFAULT, {"output": "answer"}, []),
        ("def evaluate(:", {"output": "answer"}, []),
        # The draft needs the input, but the version that runs does not.
        (
            POSITIONAL,
            {"output": "answer"},
            [
                {"code": POSITIONAL, "version_count": 2},
                {"versions": [{"id": "v1", "is_default": True, "config_snapshot": {"code": WITH_DEFAULT}}, {"id": "v2"}]},
            ],
        ),
        # The template cannot be read: nothing is certain.
        (POSITIONAL, {"output": "answer"}, [None]),
    ],
    ids=["full", "has-default", "unreadable", "other-version", "no-detail"],
)
def test_the_call_goes_on_when_no_input_is_certainly_missing(monkeypatch, code, mapping, answers):
    sent, add = _add_evaluation(monkeypatch, code, mapping, *answers)
    add()
    assert sent[-1].url.endswith("/add_user_eval/")
    assert len(sent) == 2 + len(answers)
