"""``Dataset.add_evaluation`` refuses a mapping that certainly leaves out an input of a code evaluator."""

import pytest
from fi.utils.errors import DatasetError, DatasetValidationError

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


COLUMNS = {name: f"id-of-{name}" for name in ("answer", "truth", "note")}


def _add_evaluation(monkeypatch, code, mapping, *more_answers, config=None, language="python", call_config=None):
    """The requests of a dataset, and a call that adds an evaluation with an evaluator that runs ``code``."""
    dataset = _dataset()
    monkeypatch.setattr(dataset, "get_column_id", COLUMNS.get)
    config = {"required_keys": [], "code": code, "language": language, **(config or {})}
    evaluator = {"name": "same", "eval_id": 0, "id": "t-1", "config": config}
    detail = {"code": code, "code_language": language, "version_count": 1}
    sent = _sent(monkeypatch, dataset, answers=[[evaluator], *(more_answers or [detail])])
    return sent, lambda: dataset.add_evaluation(
        name="same", eval_template="same", required_keys_to_column_names=mapping, model="turing_flash", config=call_config
    )


@pytest.mark.parametrize("listed,asked,attached", [
    (["tts_accuracy", "TTS_accuracy"], "TTS_accuracy", "TTS_accuracy"),
    (["TTS_accuracy", "tts_accuracy"], "tts_accuracy", "tts_accuracy"),
    (["other", "Same"], "same", "Same"),
    (["Same", "Same"], "same", "Same"),
    (["Same", "SAME"], "same", None),
])
def test_an_evaluator_is_taken_by_its_exact_name_first(monkeypatch, listed, asked, attached):
    dataset = _dataset()
    monkeypatch.setattr(dataset, "get_column_id", COLUMNS.get)
    evaluators = [{"name": name, "eval_id": 0, "id": f"id-of-{name}", "config": {"required_keys": ["output"]}} for name in listed]
    sent = _sent(monkeypatch, dataset, answers=[evaluators])

    def add():
        dataset.add_evaluation(name="e", eval_template=asked, required_keys_to_column_names={"output": "answer"}, model="m")

    if attached:
        add()
        assert sent[-1].json["template_id"] == f"id-of-{attached}"
        return
    with pytest.raises(DatasetValidationError) as refused:
        add()
    assert str(refused.value) == (
        "Evaluation template 'same' fits more than one evaluator: 'SAME', 'Same'. Nothing was added. Use the exact name.")
    assert len(sent) == 1


NAMED = {"output": "id-of-answer"}
FULL_ROW = {"data_injection": {"full_row": True}}


@pytest.mark.parametrize(
    ("code", "language", "config", "mapping", "sent_mapping", "warned"),
    [
        # Python refuses a call with an argument that the function does not have.
        ("def evaluate(output):\n    return output == 'a'\n", "python", {}, {"output": "answer", "expected": "truth"}, NAMED, "expected"),
        ("def evaluate(output, limit=3):\n    return output\n", "python", {}, {"output": "answer", "limit": "note"}, {**NAMED, "limit": "id-of-note"}, "limit"),
        ("def evaluate(output, context):\n    return context\n", "python", {}, {"output": "answer", "context": "note"}, {**NAMED, "context": "id-of-note"}, None),
        ("def evaluate(output, **kwargs):\n    return kwargs\n", "python", {}, {"output": "answer", "extra": "note"}, {**NAMED, "extra": "id-of-note"}, None),
        ("function evaluate({ output }) { return output; }", "javascript", {}, {"output": "answer", "extra": "note"}, {**NAMED, "extra": "id-of-note"}, None),
        ("evaluate = other\n", "python", {}, {"output": "answer", "extra": "note"}, {**NAMED, "extra": "id-of-note"}, None),
        # The runner gives the row itself. The mapping may not be empty, so it names some column.
        ("def evaluate(row_context):\n    return row_context\n", "python", FULL_ROW, {"output": "answer"}, {}, "output"),
        ("def evaluate(row_context):\n    return row_context\n", "python", FULL_ROW, {"row_context": "answer"}, {}, "row_context"),
        ("def evaluate(row_context):\n    return row_context\n", "python", FULL_ROW, {"row": "no such column"}, {}, "row"),
        ("evaluate = lambda row_context: True\n", "python", FULL_ROW, {"output": "answer"}, {}, "output"),
        (ROW, "python", FULL_ROW, {"output": "answer"}, NAMED, None),
        (ROW, "python", FULL_ROW, {"expected": "no such column"}, {}, "expected"),
    ],
)
def test_an_evaluator_gets_only_the_keys_that_its_function_takes(monkeypatch, caplog, code, language, config, mapping, sent_mapping, warned):
    sent, add = _add_evaluation(monkeypatch, code, mapping, config=config, language=language)
    add()
    assert sent[-1].json["config"]["mapping"] == sent_mapping
    assert len(caplog.records) == (1 if warned else 0)
    assert not warned or f"'{warned}'" in caplog.text


def test_the_keys_are_those_of_the_version_that_runs(monkeypatch):
    """The draft takes ``expected`` already; the version that runs would fail with it."""
    versions = {"versions": [{"id": "v1", "is_default": True, "config_snapshot": {"code": "def evaluate(output):\n    return output\n"}}]}
    sent, add = _add_evaluation(
        monkeypatch, POSITIONAL, {"output": "answer", "expected": "truth"}, {"code": POSITIONAL, "has_unsaved_changes": True}, versions
    )
    add()
    assert sent[-1].json["config"]["mapping"] == NAMED


def test_the_code_of_the_call_says_which_keys_it_takes(monkeypatch):
    """As custom_code_evaluation, whose template has no code."""
    for code, mapping in (("def main(output):\n    return output\n", NAMED), ("def main(**kwargs):\n    return kwargs\n", {**NAMED, "x": "id-of-note"})):
        sent, add = _add_evaluation(monkeypatch, None, {"output": "answer", "x": "note"}, None, call_config={"code": code})
        add()
        assert sent[-1].json["config"]["mapping"] == mapping


def test_a_column_that_the_code_needs_must_exist(monkeypatch):
    sent, add = _add_evaluation(monkeypatch, POSITIONAL, {"output": "answer", "expected": "trth"})
    with pytest.raises(DatasetError, match="Column 'trth' \\(mapped from key 'expected'\\) not found"):
        add()
    sent, add = _add_evaluation(monkeypatch, WITH_DEFAULT, {"output": "answer", "expected": "trth"})
    add()
    assert sent[-1].json["config"]["mapping"] == NAMED


@pytest.mark.parametrize("mapping", [{"output": "answer"}, {"output": "answer", "expected": None}], ids=["absent", "none"])
def test_an_input_without_a_default_may_not_be_left_out(monkeypatch, mapping):
    sent, add = _add_evaluation(monkeypatch, POSITIONAL, mapping, {"code": POSITIONAL, "version_count": 1})
    with pytest.raises(DatasetValidationError, match="'same' needs a value for 'expected'"):
        add()
    assert not [config for config in sent if config.url.endswith("/add_user_eval/")]


@pytest.mark.parametrize("mapping", [{"output": "answer"}, {"output": "answer", "expected": None}], ids=["absent", "none"])
def test_an_input_that_the_code_compares_with_none_may_be_left_out(monkeypatch, caplog, mapping):
    sent, add = _add_evaluation(monkeypatch, STARTER, mapping)
    add()
    assert sent[-1].json["config"]["mapping"] == NAMED
    assert "runs without a value for 'expected'" in caplog.text
    # A column that is asked for must still exist.
    with pytest.raises(DatasetError, match="Column 'trth'"):
        _add_evaluation(monkeypatch, STARTER, {"output": "answer", "expected": "trth"})[1]()


@pytest.mark.parametrize(
    ("code", "language", "warned"),
    [
        ("function evaluate({ output, gold }) { return output === gold; }", "javascript", "without a value for 'gold'"),
        ("def evaluate(output, labels=['a']):\n    return output in labels\n", "python", "runs with None for 'labels', and not with the default in its function. Write the"),
        ("def evaluate(output, expected='a'):\n    return output == expected\n", "python", "without a value for 'expected'. Add it"),
        ("def evaluate(output, **kwargs):\n    return kwargs['gold']\n", "python", "without a value for 'gold'"),
        ("def main(output, limit=3):\n    return limit\n", "python", "runs with None for 'limit', and not with the default in its function"),
        ("def evaluate(output, context):\n    return context['row']['gold']\n", "python", "reads 'context', but the template does not ask for the row"),
        ("def evaluate(output, limit=3):\n    return limit\n", "python", None),  # the platform fills in the default
        ("def evaluate(output, gold=None, **kwargs):\n    return kwargs.get('limit', 3)\n", "python", None),
    ],
)
def test_what_the_code_does_not_get_is_named(monkeypatch, caplog, code, language, warned):
    detail = {"code": code, "code_language": language, "version_count": 1, "config": {"function_params_schema": {"limit": {}} if "evaluate" in code else {}}}
    sent, add = _add_evaluation(monkeypatch, code, {"output": "answer"}, detail, language=language)
    add()
    assert sent[-1].json["config"]["mapping"] == NAMED
    assert len(caplog.records) == bool(warned) and (not warned or warned in caplog.text)


@pytest.mark.parametrize(
    ("code", "language", "warned"),
    [
        ("def evaluate(output, note=False):\n    return note\n", "python", True),
        ("def evaluate(output, note=3):\n    return note\n", "python", True),
        ("def evaluate(output, note=['a']):\n    return note\n", "python", True),
        ("function evaluate({ output, note = false }) { return note; }", "javascript", True),
        ("def evaluate(output, note='a'):\n    return note\n", "python", False),
        ("def evaluate(output, note):\n    return note\n", "python", False),
    ],
)
def test_a_setting_that_a_column_gives_as_text_is_named(monkeypatch, caplog, code, language, warned):
    detail = {"code": code, "code_language": language, "version_count": 1, "config": {"function_params_schema": {"note": {}}}}
    sent, add = _add_evaluation(monkeypatch, code, {"output": "answer", "note": "note"}, detail, language=language)
    add()
    assert sent[-1].json["config"]["mapping"] == {**NAMED, "note": "id-of-note"}
    assert len(caplog.records) == warned
    assert not warned or "gets the mapped value of 'note' as text: \"false\" counts as true" in caplog.text


@pytest.mark.parametrize("flag", ["full_row", "fullRow", "dataset_row"])
@pytest.mark.parametrize("code", [ROW, POSITIONAL])
def test_an_evaluator_that_gets_the_whole_row_needs_no_mapping(monkeypatch, code, flag):
    """The mapping may not be empty, so it names some column."""
    sent, add = _add_evaluation(monkeypatch, code, {"output": "answer"}, config={"data_injection": {flag: True}})
    add()
    assert sent[-1].url.endswith("/add_user_eval/")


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
    assert len(sent) == 2 + (len(answers) or 1)
