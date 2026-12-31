"""``Dataset.add_evaluation`` refuses a mapping that certainly leaves out an input of a code evaluator."""

import pytest
from fi.utils.errors import DatasetValidationError

from .test_dataset_add_rows_and_eval import _dataset, _sent

POSITIONAL = "def evaluate(output, expected):\n    return output == expected\n"
WITH_DEFAULT = "def evaluate(output, expected=None):\n    return bool(output)\n"


# The evaluator that the app starts a new one with. It never uses ``input``.
STARTER = (
    "def evaluate(input, output, expected, context, **kwargs):\n"
    "    if expected is None:\n        return None\n"
    "    return {'score': 1.0 if output == expected else 0.0, 'reason': 'Exact match check'}\n"
)
ROW = (
    "def evaluate(input, output, expected, context, **kwargs):\n    row = kwargs['row_context']\n"
    "    return row['output'] == row['answer'] or (input, output, expected)\n"
)


def _add_evaluation(monkeypatch, code, mapping, *more_answers, config=None):
    """The requests of a dataset, and a call that adds an evaluation with an evaluator that runs ``code``."""
    dataset = _dataset()
    monkeypatch.setattr(dataset, "get_column_id", lambda name: f"id-of-{name}")
    config = {"required_keys": [], "code": code, "language": "python", **(config or {})}
    evaluator = {"name": "same", "eval_id": 0, "id": "t-1", "config": config}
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


@pytest.mark.parametrize("flag", ["full_row", "fullRow", "dataset_row"])
@pytest.mark.parametrize("code", [ROW, POSITIONAL])
def test_an_evaluator_that_gets_the_whole_row_needs_no_mapping(monkeypatch, code, flag):
    """The mapping may not be empty, so it names some column."""
    sent, add = _add_evaluation(monkeypatch, code, {"output": "answer"}, config={"data_injection": {flag: True}})
    add()
    assert len(sent) == 2


@pytest.mark.parametrize(
    ("code", "mapping", "answers"),
    [
        (STARTER, {"output": "answer", "expected": "truth"}, []),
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
    ids=["starter", "full", "has-default", "unreadable", "other-version", "no-detail"],
)
def test_the_call_goes_on_when_no_input_is_certainly_missing(monkeypatch, code, mapping, answers):
    sent, add = _add_evaluation(monkeypatch, code, mapping, *answers)
    add()
    assert sent[-1].url.endswith("/add_user_eval/")
    assert len(sent) == 2 + len(answers)
