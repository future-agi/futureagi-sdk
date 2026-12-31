"""Unit tests for Python client.evals.run (sync & async) and CLI `futureagi-py evals run`."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List

import httpx
import pytest
from fi._cli import build_parser
from fi.platform import AsyncClient, Client, EvalRunError, EvalRunResult
from fi.utils._eval_inputs import code_inputs

DATASET_ID = "11111111-1111-1111-1111-111111111111"
TEMPLATE_JSON_ID = "22222222-2222-2222-2222-222222222222"
TEMPLATE_REL_ID = "33333333-3333-3333-3333-333333333333"
USER_EVAL_1 = "ue-1"
USER_EVAL_2 = "ue-2"


def _mock_dataset_eval_api(
    *,
    existing_evals: List[Dict[str, Any]] | None = None,
    stats_sequence: List[Dict[str, Any]] | None = None,
    rows: List[Dict[str, Any]] | None = None,
    templates: Dict[str, str] | None = None,
) -> tuple[Callable[[httpx.Request], httpx.Response], List[tuple[str, str]]]:
    calls: List[tuple[str, str]] = []
    existing = list(existing_evals or [])
    started = False
    stats_seq = list(stats_sequence or [{"status": "Running"}, {"status": "Completed"}])

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal started
        path = request.url.path
        calls.append((request.method, path))

        def ok(result):
            return httpx.Response(200, json={"status": True, "result": result})

        if path == "/model-hub/develops/get-datasets/":
            return ok({"datasets": [{"id": DATASET_ID, "name": "qa-eval-set"}], "total_pages": 1})
        if path.endswith("/get_evals_list/"):
            assert request.url.params["eval_type"] == "user"
            if started:
                state = stats_seq.pop(0) if len(stats_seq) > 1 else stats_seq[0]
                return ok({"evals": [{**m, **state} for m in existing]})
            return ok({"evals": existing})
        if path.endswith("/eval-templates/list/"):
            search = json.loads(request.content)["search"]
            found = {"is_json": TEMPLATE_JSON_ID, "relevance": TEMPLATE_REL_ID, **(templates or {})}
            return ok({"items": [{"name": search, "id": found[search], "owner": "system"}] if search in found else []})
        if path.endswith("/detail/"):
            tid = path.split("/")[-3]
            return ok({"id": tid, "required_keys": ["output", "input"], "config": {"optional_keys": ["input"]},
                       "pass_threshold": 0.5, "version_count": 1})
        if path.endswith("/versions/"):
            return ok({"template_id": TEMPLATE_JSON_ID, "versions": [
                {"id": "removed", "version_number": 3, "is_default": False, "deleted": True, "pass_threshold": 0.99},
                {"id": "new", "version_number": 2, "is_default": True, "pass_threshold": 0.5},
                {"id": "pin", "version_number": 1, "is_default": False, "pass_threshold": 0.9},
            ]})
        if "/edit_and_run_user_eval/" in path:
            body = json.loads(request.content)
            assert body["run"] is False
            assert body["config"]["mapping"] == {"output": "result-id"}
            eval_id = path.rstrip("/").split("/")[-1]
            for metric in existing:
                if metric.get("id") == eval_id:
                    metric["config"] = body["config"]
                    break
            return ok("success")
        if path.endswith("/add_user_eval/"):
            body = json.loads(request.content)
            assert body["run"] is False
            assert body["config"]["mapping"] == {"output": "result-id"}
            is_json = body["name"] == "is_json"
            existing.append({**body, "id": USER_EVAL_1 if is_json else USER_EVAL_2,
                             "column_id": "col-json" if is_json else "col-rel", "status": "Inactive"})
            return ok("success")
        if path.endswith("/start_evals_process/"):
            started = True
            assert json.loads(request.content)["user_eval_ids"] == [m["id"] for m in existing]
            return ok("Successfully updated eval status")
        if path.endswith("/get-dataset-table/"):
            if "column_config_only" in request.url.params:
                return ok({"column_config": [{"id": "result-id", "name": "output"}]})
            assert started and request.url.params["exact_snapshot"] == "true"
            index = int(request.url.params["current_page_index"])
            assert request.url.params.get("cursor") == (f"page{index + 1}" if index else None)
            pages = rows if rows is not None else [
                {"row_id": "row-1", "col-json": {"cell_value": "Passed", "status": "pass"},
                 "col-rel": {"cell_value": "0.9", "status": "pass"}},
                {"row_id": "row-2", "col-json": {"cell_value": "Failed", "status": "pass"},
                 "col-rel": {"cell_value": "{'score': 0.85, 'choice': 'ok'}", "status": "pass"}},
            ]
            return ok({"metadata": {"is_exact": True, "total_rows": len(pages),
                                    "has_more": index + 1 < len(pages), "next_cursor": f"page{index + 2}", "next_page_index": index + 1},
                       "table": pages[index:index + 1]})
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    return handler, calls


BOTH = "def evaluate(output=None, expected=None, **kwargs):\n    return output == expected\n"
POSITIONAL = "def evaluate(output, expected):\n    return output == expected\n"
OPTIONAL = "def evaluate(output, expected=None, max_words=100):\n    return bool(output)\n"
ANY_NAME = "def evaluate(**kwargs):\n    return bool(kwargs)\n"
WHOLE_ROW = {"run_config": {"data_injection": {"full_row": True}}}


class _CodeEvalServer:
    """A dataset with the columns ``output`` and ``answer`` (and more on request) and one code evaluator."""

    def __init__(self, code, columns=("output", "answer"), language="python", attached=None, template=None, versions=()):
        self.columns = [{"id": f"{name}-id", "name": name} for name in columns]
        self.template = {"id": TEMPLATE_JSON_ID, "required_keys": [], "config": {"required_keys": []}, "eval_type": "code",
                         "code": code, "code_language": language, "version_count": 1, **(template or {})}
        if code and "evaluate" in code:  # the platform finds the settings only in a function with this name
            schema = {key: {"default": value} for key, value in code_inputs(code, language).settings.items() if value is not None}
            self.template["config"] = {**({"function_params_schema": schema} if schema else {}), **self.template["config"]}
        self.versions = list(versions)
        self.metrics = [] if attached is None else [
            {"id": USER_EVAL_1, "name": "quality", "template_id": TEMPLATE_JSON_ID, "config": attached}]
        self.changes: List[tuple[str, Dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        result: Any
        if path.endswith("/get_evals_list/"):
            result = {"evals": self.metrics}
        elif path.endswith("/eval-templates/list/"):
            result = {"items": [{"name": "quality", "id": TEMPLATE_JSON_ID, "owner": "user"}]}
        elif path.endswith("/detail/"):
            result = self.template
        elif path.endswith("/versions/"):
            result = {"template_id": TEMPLATE_JSON_ID, "versions": self.versions}
        elif path.endswith("/get-dataset-table/"):
            result = {"column_config": self.columns}
        else:
            body = json.loads(request.content)
            self.changes.append((path.split("/")[4], body))
            if path.endswith("/add_user_eval/"):
                self.metrics.append({**body, "id": USER_EVAL_1})
            result = "success"
        return httpx.Response(200, json={"status": True, "result": result})

    def run(self, is_async=False, **kwargs):
        """Start the evaluator and return the config that reached the server, or None when it was not sent."""
        transport = httpx.MockTransport(self)
        settings = {"api_key": "k", "secret_key": "s", "base_url": "https://api.example.com"}
        call = {"dataset": DATASET_ID, "eval_templates": "quality", "wait": False, **kwargs}

        async def run_async():
            async with httpx.AsyncClient(transport=transport) as http:
                await AsyncClient(**settings, http_client=http).evals.run(**call)

        if is_async:
            asyncio.run(run_async())
        else:
            with httpx.Client(transport=transport) as http:
                Client(**settings, http_client=http).evals.run(**call)
        sent = [body["config"] for step, body in self.changes if step != "start_evals_process"]
        return sent[0] if sent else None


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("attached", [None, {"mapping": {}}])
@pytest.mark.parametrize("code,language", [
    (BOTH, "python"),
    (POSITIONAL, "python"),
    ("def main(output, expected):\n    return output == expected\n", "python"),
    ("function evaluate({ output, expected, limit = 3, ...rest }) { return output === expected; }", "javascript"),
])
def test_an_input_without_a_column_stops_the_run_before_any_change(code, language, attached, is_async) -> None:
    server = _CodeEvalServer(code, language=language, attached=attached)
    with pytest.raises(EvalRunError) as error:
        server.run(is_async)
    message = str(error.value)
    assert "'quality' needs a value for 'expected'," in message
    assert "Columns: 'output', 'answer'." in message
    assert server.changes == []


@pytest.mark.parametrize("attached", [None, {"mapping": {}, "reason_column": True}])
@pytest.mark.parametrize("code", [BOTH, POSITIONAL])
def test_a_code_evaluator_gets_the_columns_with_its_input_names(code, attached) -> None:
    server = _CodeEvalServer(code, columns=("output", "expected", "other"), attached=attached)
    assert server.run() == {**(attached or {}), "mapping": {"output": "output-id", "expected": "expected-id"}}
    # The second run finds the evaluator attached with that mapping and leaves it as it is.
    if attached is None:
        server.changes.clear()
        assert server.run() is None
        assert [step for step, _ in server.changes] == ["start_evals_process"]


@pytest.mark.parametrize("code,mapping,sent", [
    (BOTH, {"output": "output", "expected": "answer"}, {"output": "output-id", "expected": "answer-id"}),
    (BOTH, {"output": "answer"}, {"output": "answer-id"}),
    (OPTIONAL, {"output": "answer"}, {"output": "answer-id"}),
    (ANY_NAME, {"text": "answer"}, {"text": "answer-id"}),
    (ANY_NAME, {}, {}),
    # An input that must have a value may come from the column with its name.
    ("def evaluate(output, reference): return output == reference", {"reference": "answer"}, {"reference": "answer-id", "output": "output-id"}),
])
def test_a_mapping_may_leave_out_an_optional_input(code, mapping, sent) -> None:
    assert _CodeEvalServer(code).run(mapping=mapping) == {"mapping": sent}


@pytest.mark.parametrize("mapping,name", [({"output": "answer"}, "'expected'"), ({"expected": "answer"}, None)])
def test_a_mapping_may_not_leave_out_an_input_without_a_default(mapping, name) -> None:
    server = _CodeEvalServer(POSITIONAL)
    if name is None:
        assert server.run(mapping=mapping) == {"mapping": {"expected": "answer-id", "output": "output-id"}}
        return
    with pytest.raises(EvalRunError, match=f"needs a value for {name}"):
        server.run(mapping=mapping)
    assert server.changes == []


@pytest.mark.parametrize("code,language", [
    ("def evaluate():\n    return True\n", "python"),
    ("def evaluate(limit=3, strict=True, context=None):\n    return True\n", "python"),
    ("function evaluate() { return true; }", "javascript"),
])
def test_an_evaluator_without_inputs_runs(code, language) -> None:
    server = _CodeEvalServer(code, language=language)
    assert server.run() == {"mapping": {}}
    server.changes.clear()
    server.metrics[0]["config"]["params"] = {"limit": 3, "strict": True} if "limit" in code else {}  # as the platform stores it
    assert server.run() is None


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("attached", [None, {"mapping": {}}])
@pytest.mark.parametrize("code", [
    ANY_NAME,
    "evaluate = lambda output: output\n",
    "def evaluate(:\n",
    "import functools\n@functools.cache\ndef evaluate(output):\n    return True\n",
])
def test_an_evaluator_with_unknown_inputs_runs_with_a_warning(code, attached, is_async) -> None:
    server = _CodeEvalServer(code, attached=attached)
    with pytest.warns(UserWarning, match="'quality' cannot be read from its code") as caught:
        assert server.run(is_async) == (None if attached else {"mapping": {}})
    assert caught[0].filename == __file__
    assert server.changes[-1][0] == "start_evals_process"


@pytest.mark.parametrize("mapping", [{"output": "output"}, {}])
def test_an_evaluator_that_ignores_its_extra_arguments_is_not_doubted(recwarn, mapping) -> None:
    code = "def evaluate(**kwargs):\n    return True\n"
    assert _CodeEvalServer(code).run() == {"mapping": {}}
    _CodeEvalServer(ANY_NAME).run(mapping=mapping)
    assert not recwarn.list


@pytest.mark.parametrize("owner,refused", [("system", True), ("user", False)])
def test_only_a_system_evaluator_certainly_needs_its_declared_keys(owner, refused) -> None:
    template = {"required_keys": ["output", "question", "hint"], "config": {"optional_keys": ["hint"]}, "owner": owner,
                "code": None, "eval_type": "llm"}
    server = _CodeEvalServer(None, template=template)
    if refused:
        with pytest.raises(EvalRunError, match="needs a value for 'question', and"):
            server.run(mapping={"output": "answer"})
        assert server.changes == []
    else:
        # The prompt of a user may handle a missing variable, and the server runs it.
        with pytest.warns(UserWarning, match="without a value for 'question'"):
            assert server.run(mapping={"output": "answer"}) == {"mapping": {"output": "answer-id"}}


def test_a_javascript_input_that_is_left_out_gives_a_warning() -> None:
    server = _CodeEvalServer("function evaluate({ output, expected, note = null }) { return output === expected; }", language="javascript")
    with pytest.warns(UserWarning, match="without a value for 'expected'. Add"):
        assert server.run(mapping={"output": "answer"}) == {"mapping": {"output": "answer-id"}}


@pytest.mark.parametrize("code", [BOTH, ANY_NAME])
def test_an_evaluator_that_gets_the_whole_row_needs_no_mapping(code) -> None:
    sent = {"output": "output-id"} if code == BOTH else {}
    assert _CodeEvalServer(code).run(config=WHOLE_ROW) == {**WHOLE_ROW, "mapping": sent}
    assert _CodeEvalServer(code, attached={**WHOLE_ROW, "mapping": sent}).run() is None
    by_template = _CodeEvalServer(code, template={"config": {"data_injection": {"full_row": True}}})
    assert by_template.run() == {"mapping": sent}


@pytest.mark.parametrize("is_async", [False, True])
def test_a_new_mapping_keeps_the_other_settings_of_an_attached_evaluation(is_async) -> None:
    attached = {"mapping": {"output": "output-id", "expected": "output-id"}, "run_config": {"pass_threshold": 0.9, "model": "m"},
                "params": {"limit": 5}, "reason_column": True}
    mapping = {"output": "output", "expected": "answer"}
    sent = {**attached, "mapping": {"output": "output-id", "expected": "answer-id"}}
    assert _CodeEvalServer(BOTH, attached=attached).run(is_async, mapping=mapping) == sent
    assert _CodeEvalServer(BOTH, attached=attached).run(is_async, config={"mapping": mapping}) == sent
    # A setting in the same call replaces only itself.
    changed = _CodeEvalServer(BOTH, attached=attached).run(is_async, mapping=mapping, config={"run_config": {"pass_threshold": 0.5}})
    assert changed == {**sent, "run_config": {"pass_threshold": 0.5, "model": "m"}}


TEXT_DEFAULT = "def evaluate(output, reference='', limit=3):\n    return output == reference\n"
JS_TEXT_DEFAULT = "function evaluate({ output, reference = '', limit = 3 }) { return output === reference; }"
WITH_REFERENCE = {"output": "output-id", "reference": "reference-id"}


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("attached", [None, {"mapping": {}, "params": {"reference": "", "limit": 3}}])
@pytest.mark.parametrize("code,language", [(TEXT_DEFAULT, "python"), (JS_TEXT_DEFAULT, "javascript")])
def test_a_parameter_with_a_default_takes_the_column_with_its_name(code, language, attached, is_async) -> None:
    server = _CodeEvalServer(code, columns=("output", "reference"), language=language, attached=attached)
    with pytest.warns(UserWarning, match="default for 'reference', and there is a column of the dataset") as caught:
        assert server.run(is_async)["mapping"] == WITH_REFERENCE
    assert len(caught) == 1
    assert caught[0].filename == __file__


@pytest.mark.parametrize("columns,call,attached,sent", [
    (("output", "answer"), {}, None, {"mapping": {"output": "output-id"}}),
    (("output", "reference"), {"mapping": {"output": "output"}}, None, {"mapping": {"output": "output-id"}}),
    (("output", "reference"), {"config": {"params": {"reference": ""}}}, None,
     {"params": {"reference": ""}, "mapping": {"output": "output-id"}}),
    (("output", "reference"), {}, {"mapping": {"output": "output-id"}, "params": {"reference": "x", "limit": 3}}, None),
    (("output", "reference"), {}, {"mapping": WITH_REFERENCE, "params": {"limit": 3}}, None),
])
def test_a_default_counts_without_a_word_when_it_was_chosen_or_no_column_has_its_name(recwarn, columns, call, attached, sent) -> None:
    assert _CodeEvalServer(TEXT_DEFAULT, columns=columns, attached=attached).run(**call) == sent
    assert not recwarn.list


def test_a_default_that_an_attached_evaluation_uses_is_named_and_not_changed() -> None:
    attached = {"mapping": {"output": "output-id"}, "params": {"reference": "", "limit": 3}}
    server = _CodeEvalServer(TEXT_DEFAULT, columns=("output", "reference"), attached=attached)
    with pytest.warns(UserWarning, match="so the default is used. Add it to mapping"):
        assert server.run() is None


@pytest.mark.parametrize("is_async", [False, True])
def test_a_number_or_a_boolean_takes_no_column(is_async) -> None:
    """The cell would come as a text: ``5 < "7"`` fails, and ``"false"`` counts as true."""
    code = "def evaluate(output, limit=5, strict=True, mode='slow'):\n    return True\n"
    server = _CodeEvalServer(code, columns=("output", "limit", "strict", "mode"))
    with pytest.warns(UserWarning) as caught:
        assert server.run(is_async)["mapping"] == {"output": "output-id", "mode": "mode-id"}
    taken, kept = (str(w.message) for w in caught)
    assert "'mode', and there is a column of the dataset for it. That value is used" in taken
    assert "'limit', 'strict', and there is a column" in kept and "the default is used" in kept
    server.changes.clear()
    assert server.run(is_async, mapping={"output": "output", "limit": "limit"})["mapping"]["limit"] == "limit-id"


@pytest.mark.parametrize("is_async", [False, True])
def test_a_setting_that_the_evaluator_got_after_it_was_attached_gets_its_default(is_async) -> None:
    """The runner gives the code None for a setting that is not stored with the evaluation."""
    code = "def evaluate(output, max_words=50, strict=True, mode=''):\n    return True\n"
    schema = {key: {"default": value} for key, value in {"max_words": 50, "strict": True, "mode": ""}.items()}
    template = {"config": {"required_keys": [], "function_params_schema": schema}}
    for stored in (None, {}, {"max_words": 2}, {"max_words": 2, "gone": 1}):
        attached = {"mapping": {"output": "output-id"}, "reason_column": True, **({} if stored is None else {"params": stored})}
        server = _CodeEvalServer(code, columns=("output",), attached=attached, template=template)
        kept = 2 if stored else 50
        assert server.run(is_async) == {
            "mapping": {"output": "output-id"}, "reason_column": True, "params": {"max_words": kept, "strict": True, "mode": ""}}
        assert [step for step, _ in server.changes] == ["edit_and_run_user_eval", "start_evals_process"]
        assert server.changes[0][1]["pinned_version_id"] is None
    # JavaScript code takes its own default then.
    js = "function evaluate({ output, maxWords = 50 }) { return true; }"
    assert _CodeEvalServer(js, language="javascript", attached={"mapping": {"output": "output-id"}}).run(is_async) is None


def test_a_setting_that_the_platform_does_not_take_is_named() -> None:
    """The evaluation is bound to a version with a setting that the evaluator does not have any more."""
    attached = {"mapping": {"output": "output-id"}, "params": {"limit": 5}}
    code = "def evaluate(output, limit=5, strict=True):\n    return True\n"
    server = _CodeEvalServer(code, attached=attached, template=SETTINGS)
    with pytest.warns(UserWarning, match="runs with None for 'strict'"):
        assert server.run() is None


def test_a_setting_of_a_system_evaluator_takes_no_column(recwarn) -> None:
    """There the server uses the setting and not the mapped column."""
    server = _CodeEvalServer(TEXT_DEFAULT, columns=("output", "reference"), template={"owner": "system"})
    assert server.run() == {"mapping": {"output": "output-id"}}
    assert not recwarn.list


@pytest.mark.parametrize("code", [BOTH, POSITIONAL, TEXT_DEFAULT])
@pytest.mark.parametrize("flag", ["full_row", "fullRow", "dataset_row"])
def test_a_template_that_asks_for_the_whole_row_runs_without_a_mapping(recwarn, code, flag) -> None:
    template = {"config": {"data_injection": {flag: True}}}
    server = _CodeEvalServer(code, columns=("q", "reference"), template=template)
    assert server.run() == {"mapping": {}}
    # The platform hands the row over as an argument, which only the first of them takes.
    assert ("The function must take row_context or **kwargs" in " ".join(str(w.message) for w in recwarn.list)) == (code != BOTH)
    assert code != BOTH or not recwarn.list


# The evaluator that the app starts a new one with. It never uses ``input``.
STARTER = (
    "def evaluate(input, output, expected, context, **kwargs):\n"
    "    if expected is None:\n        return None\n"
    "    return {'score': 1.0 if output == expected else 0.0, 'reason': 'Exact match check'}\n"
)
JS_STARTER = (
    "// Compares the output, whatever the input is.\n"
    "function evaluate({ input, output, expected, context, ...kwargs }) {\n  return { score: output === expected ? 1 : 0 };\n}"
)


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("code,language", [(STARTER, "python"), (JS_STARTER, "javascript")])
def test_a_standard_input_that_the_code_does_not_use_may_be_missing(recwarn, code, language, is_async) -> None:
    sent = {"mapping": {"output": "output-id", "expected": "expected-id"}}
    for call in ({}, {"mapping": {"output": "output", "expected": "expected"}}):
        assert _CodeEvalServer(code, columns=("output", "expected"), language=language).run(is_async, **call) == sent
    assert not recwarn.list
    if language == "python":  # it compares ``expected`` with None
        assert _CodeEvalServer(code).run(is_async) == {"mapping": {"output": "output-id"}}
        assert "without a value for 'expected'" in str(recwarn.pop(UserWarning).message)
        code = code.replace("if expected is None", "if not expected")
    with pytest.raises(EvalRunError, match="needs a value for 'expected', and"):
        _CodeEvalServer(code, language=language).run(is_async)


def test_an_unused_input_of_another_name_is_needed() -> None:
    """The runner calls the function without it, and Python refuses that."""
    with pytest.raises(EvalRunError, match="needs a value for 'reference'"):
        _CodeEvalServer("def evaluate(output, reference):\n    return bool(output)\n").run(mapping={"output": "output"})


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("params", [{"expected": "a"}, {"expected": ""}])
def test_an_input_with_a_value_for_all_rows_needs_no_column(recwarn, params, is_async) -> None:
    config = {"params": params}
    mapped = {"mapping": {"output": "output-id"}}
    for call in ({}, {"mapping": {"output": "output"}}):
        assert _CodeEvalServer(POSITIONAL).run(is_async, config=config, **call) == {**config, **mapped}
    # The column with its name is not used, and the value of an attached evaluation counts too.
    assert _CodeEvalServer(POSITIONAL, columns=("output", "expected")).run(is_async, config=config) == {**config, **mapped}
    assert _CodeEvalServer(POSITIONAL, attached={**config, **mapped}).run(is_async) is None
    assert not recwarn.list
    with pytest.raises(EvalRunError, match="'expected'"):
        _CodeEvalServer(POSITIONAL).run(is_async, config={"params": {"expected": None}})


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("pin", ["v1", None, ""])
def test_an_edit_keeps_the_version_that_an_attached_evaluation_is_bound_to(pin, is_async) -> None:
    """Without the field the server saves a new version of the evaluator and binds the evaluation to it."""
    attached = {"mapping": {"output": "output-id", "expected": "output-id"}, "run_config": {"pass_threshold": 0.9}}
    versions = [{"id": "v1", "version_number": 1, "config_snapshot": {"code": BOTH}}, {"id": "v2", "version_number": 2, "is_default": True}]
    server = _CodeEvalServer(BOTH, attached=attached, versions=versions)
    server.metrics[0]["pinned_version_id"] = pin
    server.run(is_async, mapping={"output": "output", "expected": "answer"})
    [body] = [body for step, body in server.changes if step == "edit_and_run_user_eval"]
    assert body["pinned_version_id"] == (pin or None)


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("pin", ["v1", None])
def test_an_edit_leaves_out_the_code_that_is_stored_with_an_evaluation(pin, is_async) -> None:
    """The app stores a copy of the code. The server takes older code for an edit of the evaluator."""
    copy = {"code": BOTH, "code_language": "python", "output": "score"}
    attached = {"mapping": {"output": "output-id", "expected": "output-id"}, "config": copy, "run_config": {"pass_threshold": 0.9}}
    kept = {**attached, "config": {"code_language": "python", "output": "score"}}
    newer = "def evaluate(output=None, expected=None, **kwargs):\n    return 0.9\n"
    versions = [{"id": "v1", "version_number": 1, "config_snapshot": {"code": BOTH}},
                {"id": "v2", "version_number": 2, "is_default": True, "config_snapshot": {"code": newer}}]

    def edit(**call):
        server = _CodeEvalServer(newer, attached=attached, versions=versions)
        server.metrics[0]["pinned_version_id"] = pin
        server.run(is_async, **call)
        assert [step for step, _ in server.changes][1:] == ["start_evals_process"] * (len(server.changes) - 1)
        return server.changes[0][1] if len(server.changes) > 1 else None

    mapping = {"output": "output", "expected": "answer"}
    body = edit(mapping=mapping)
    assert body["config"] == {**kept, "mapping": {"output": "output-id", "expected": "answer-id"}}
    assert body["pinned_version_id"] == pin
    # So does a change of another setting. A call without a change sends nothing.
    assert edit(config={"config": {"output": "Pass/Fail"}})["config"]["config"] == {"code_language": "python", "output": "Pass/Fail"}
    assert edit() is None
    assert edit(mapping={"output": "output", "expected": "output"}) is None


@pytest.mark.parametrize("is_async", [False, True])
def test_code_in_the_config_of_the_call_is_sent(is_async) -> None:
    attached = {"mapping": {"output": "output-id", "expected": "answer-id"}, "config": {"code": BOTH, "output": "score"}}
    # The stored copy counts for nothing, so the same code is sent as well: the evaluator may have newer code.
    mapping = {"output": "output", "expected": "answer"}
    assert _CodeEvalServer(POSITIONAL, attached=attached).run(is_async, config={"config": {"code": BOTH}}, mapping=mapping) == attached
    code = "def evaluate(output, gold):\n    return output == gold\n"
    server = _CodeEvalServer(POSITIONAL, attached=attached)
    assert server.run(is_async, config={"config": {"code": code}}, mapping={"output": "output", "gold": "answer"}) == {
        "mapping": {"output": "output-id", "gold": "answer-id"}, "config": {"code": code, "output": "score"}}


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("own", [True, False])
def test_inputs_of_earlier_code_are_left_out(own, is_async) -> None:
    """The runner passes every key of the mapping and of ``params`` to the function, which fails on one it does not take."""
    code = "def evaluate(output, gold, limit=1):\n    return output == gold\n"
    attached = {"mapping": {"output": "output-id", "expected": "answer-id"}, "params": {"limit": 3, "strict": True}}

    def run(code, **config):
        server = _CodeEvalServer(POSITIONAL if own else code, columns=("output", "answer", "gold"), attached=attached)
        sent = server.run(is_async, config={**({"config": {"code": code}} if own else {}), **config})
        return sent and {key: sent[key] for key in ("mapping", "params")}

    given = {"params": {"limit": 3}} if own else {}
    assert run(code, **given) == {"mapping": {"output": "output-id", "gold": "gold-id"}, "params": {"limit": 3}}
    # A value of this call is sent as it is. With own code it is refused.
    assert own or run(code, params={"limit": 3, "strict": False}) == {
        "mapping": {"output": "output-id", "gold": "gold-id"}, "params": {"limit": 3, "strict": False}}
    # These take every name, or may do so: nothing is left out.
    for other in (BOTH, "def evaluate(*args, **kwargs):\n    return 1.0\n", "evaluate = lambda output, expected: 1.0\n"):
        assert own or run(other) in (attached, None)


STRICT = "def evaluate(output, expected, strict: bool = True):\n    return output == expected\n"
GOLD = "def evaluate(output, gold=None):\n    return output == gold\n"
JS_GOLD = "function evaluate({ output, gold }) { return output === gold ? 1 : 0; }"
JS_STRICT = "function evaluate({ output, expected, strict = true }) { return output === expected; }"
SETTINGS = {"config": {"required_keys": [], "function_params_schema": {"limit": {"type": "integer", "default": 5}}}}
WORD = {"config": {"required_keys": [], "function_params_schema": {"word": {"type": "string", "default": "a"}}}}
IDS = {"output": "output-id", "expected": "expected-id"}


def _own(code, params=None, language="python"):
    return {"config": {"code": code, "language": language}, **({"params": params} if params is not None else {})}


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("attached", [None, {"mapping": IDS}])
@pytest.mark.parametrize("columns,template,config,call,lines", [
    # An input that no column has, also when it has a default or the code is JavaScript.
    ("output expected", {}, _own(GOLD), {}, ["'gold'", "mapping={'output': 'output', 'gold': '<column>'}"]),
    ("output expected", {}, _own(JS_GOLD, language="javascript"), {}, ["'gold'"]),
    ("output expected", {}, _own(GOLD), {"mapping": {"output": "output"}}, ["'gold'"]),
    ("output expected", {}, _own(POSITIONAL.replace("expected", "gold"), {"gold": None}), {}, ["'gold'"]),
    # A setting that only this code has, or with another default than the one of the evaluator, which the server sends.
    ("output expected", {}, _own(STRICT), {}, ["'strict'", '"params": {\'strict\': True}']),
    ("output expected", {}, _own(STRICT), {"mapping": {"output": "output", "expected": "expected"}}, ["'strict'"]),
    ("output expected", SETTINGS, _own("def evaluate(output, limit=7):\n    return 1.0\n"), {}, ["'limit'", "{'limit': 7}"]),
    # The server refuses other names in params when the evaluator has settings, so params is no advice then.
    ("output expected", SETTINGS, _own(STRICT.replace("strict", "limit=5, strict")), {}, ["'strict'", "new version of the evaluator"]),
    ("output expected", SETTINGS, _own(STRICT, {"strict": True}), {}, ["does not take 'strict' in params", "new version of the evaluator"]),
    ("output", SETTINGS, _own(POSITIONAL, {"expected": "1"}), {}, ["does not take 'expected' in params"]),
    # A number or a boolean never takes a column: the cell would come as a text, and "false" counts as true.
    ("output expected strict", {}, _own(STRICT), {}, ["'strict'", '"params": {\'strict\': True}']),
    ("output expected limit", SETTINGS, _own("def evaluate(output, limit=7):\n    return output\n"), {}, ["{'limit': 7}"]),
    ("output expected strict", {}, _own(STRICT), {"mapping": {"output": "output", "expected": "expected"}}, ["'strict'"]),
    # For an empty text in params, the server fills in the default of the evaluator.
    ("output expected", WORD, _own("def evaluate(output, word=''):\n    return output\n"), {}, ["an empty text in params", "'word'"]),
    ("output expected", WORD, _own("def evaluate(output, word='a'):\n    return output\n", {"word": " "}), {}, ["an empty text in params"]),
    # A value for something that this code does not take.
    ("output expected", SETTINGS, _own(POSITIONAL, {"limit": 3}), {}, ["does not take 'limit' from params"]),
    ("output expected", {}, _own(POSITIONAL, {"x": 3}), {}, ["does not take 'x' from params"]),
    # Several at once.
    ("output", {}, _own(STRICT.replace("expected", "gold"), {"gold": None}), {}, ["'gold'", "'strict'", "<column>", "'strict': True"]),
    # Nothing tells the inputs.
    ("output expected", {}, _own("evaluate = lambda output, expected: 1.0\n"), {}, ["cannot be read", "mapping={}"]),
    ("output expected", {}, _own(ANY_NAME), {}, ["cannot be read"]),
])
def test_own_code_without_a_value_for_everything_it_takes_is_refused(columns, template, config, call, lines, attached, is_async) -> None:
    server = _CodeEvalServer(POSITIONAL, columns=columns.split(), attached=attached, template=template)
    with pytest.raises(EvalRunError) as refused:
        server.run(is_async, config=config, **call)
    assert all(line in str(refused.value) for line in lines), refused.value
    assert "new version of the evaluator" not in str(refused.value) or '"params"' not in str(refused.value)
    assert server.changes == []


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("columns,attached,template,config,call,mapping,params", [
    # The columns with the names of the inputs.
    ("output gold", None, {}, _own(GOLD), {}, {"output": "output-id", "gold": "gold-id"}, None),
    ("output expected gold", {"mapping": IDS}, {}, _own(GOLD), {}, {"output": "output-id", "gold": "gold-id"}, None),
    ("output gold", None, {}, _own(JS_GOLD, language="javascript"), {}, {"output": "output-id", "gold": "gold-id"}, None),
    # Values for all rows, also in place of a column.
    ("output expected", {"mapping": IDS}, {}, _own(POSITIONAL, {"expected": "1"}), {}, {"output": "output-id"}, {"expected": "1"}),
    ("output other", {"mapping": {"output": "output-id", "expected": "other-id"}}, {}, _own(POSITIONAL, {"expected": "1"}), {},
     {"output": "output-id"}, {"expected": "1"}),
    ("output", None, {}, _own(POSITIONAL, {"expected": "1"}), {}, {"output": "output-id"}, {"expected": "1"}),
    ("output", None, {}, _own(GOLD, {"gold": None}), {}, {"output": "output-id"}, {"gold": None}),
    ("output expected", None, {}, _own(STRICT, {"strict": False}), {}, IDS, {"strict": False}),
    # A setting that the evaluator has too, with the same default or with a value of the call.
    ("output", None, SETTINGS, _own("def evaluate(output, limit=5):\n    return 1.0\n"), {}, {"output": "output-id"}, None),
    ("output", {"mapping": {"output": "output-id"}, "params": {"limit": 3}}, SETTINGS,
     _own("def evaluate(output, limit=7):\n    return 1.0\n", {"limit": 3}), {}, {"output": "output-id"}, {"limit": 3}),
    # A setting that only the evaluator has is sent as None: the server would fill in its default, and the function fails on it.
    ("output", None, SETTINGS, _own("def evaluate(output):\n    return 1.0\n"), {}, {"output": "output-id"}, {"limit": None}),
    ("output", {"mapping": {"output": "output-id"}, "params": {"limit": 3}}, SETTINGS,
     _own("def evaluate(output):\n    return 1.0\n"), {}, {"output": "output-id"}, {"limit": None}),
    # The None of earlier code does not count for code that takes the setting: the server fills in its default again.
    ("output", {"mapping": {"output": "output-id"}, "params": {"limit": None}}, SETTINGS,
     _own("def evaluate(output, limit=5):\n    return 1.0\n"), {}, {"output": "output-id"}, {}),
    # A value counts next to a mapping that leaves the input out.
    ("output expected", None, {}, _own(POSITIONAL, {"expected": "1"}), {"mapping": {"output": "output"}}, {"output": "output-id"}, {"expected": "1"}),
    # Only a setting with a text as default takes the column of its name, and not in place of a value that was set before.
    ("output word", None, {}, _own("def evaluate(output, word=''):\n    return output\n"), {}, {"output": "output-id", "word": "word-id"}, None),
    ("output word", {"mapping": {"output": "output-id"}, "params": {"word": "b"}}, WORD,
     _own("def evaluate(output, word='a'):\n    return output\n"), {}, {"output": "output-id"}, {"word": "b"}),
    ("output word", {"mapping": {"output": "output-id"}, "params": {"word": "a"}}, WORD,
     _own("def evaluate(output, word='c'):\n    return output\n"), {}, {"output": "output-id", "word": "word-id"}, {"word": "a"}),
    ("output", None, {}, _own("def evaluate(output, word='a'):\n    return output\n", {"word": ""}), {}, {"output": "output-id"}, {"word": ""}),
    # What the evaluation has already counts: a value that is no default of the evaluator, which is named when this code has
    # another default, and a column, also one of another name.
    ("output expected", {"mapping": IDS, "params": {"strict": False}}, {}, _own(STRICT), {}, IDS, {"strict": False}),
    ("output expected", {"mapping": IDS, "params": {"strict": False}}, {}, _own(JS_STRICT, language="javascript"), {}, IDS, {"strict": False}),
    ("output expected answer", {"mapping": {**IDS, "expected": "answer-id"}}, {}, _own(POSITIONAL), {}, {**IDS, "expected": "answer-id"}, None),
    ("output answer", {"mapping": {"output": "output-id", "strict": "answer-id"}}, {}, _own("def evaluate(output, strict=True):\n    return 1.0\n"),
     {}, {"output": "output-id", "strict": "answer-id"}, None),
    ("output", {"mapping": {"output": "output-id"}, "params": {"expected": "1"}}, {}, _own(POSITIONAL), {}, {"output": "output-id"}, {"expected": "1"}),
    # JavaScript takes the default of its code, and other names do no harm.
    ("output expected", None, SETTINGS, _own(JS_STRICT, language="javascript"), {}, IDS, None),
    # With a mapping the code need not be readable.
    ("output", None, {}, _own(ANY_NAME), {"mapping": {"x": "output"}}, {"x": "output-id"}, None),
    ("output", None, {}, _own("evaluate = max\n"), {"mapping": {}}, {}, None),
])
def test_own_code_runs_when_the_call_or_a_column_gives_everything(
        columns, attached, template, config, call, mapping, params, is_async, recwarn) -> None:
    server = _CodeEvalServer(POSITIONAL, columns=columns.split(), attached=attached, template=template)
    sent = server.run(is_async, config=config, **call)
    assert (sent["mapping"], sent.get("params"), sent["config"]["code"]) == (mapping, params, config["config"]["code"])
    known = (attached or {}).get("mapping", {})
    by_name = {key for key, column in mapping.items() if "mapping" not in call and known.get(key) != column}
    by_name |= {"strict"} & mapping.keys()  # a boolean that comes as text
    said = " ".join(str(w.message) for w in recwarn.list)
    code, language = config["config"]["code"], config["config"]["language"]
    from_before = {f"runs with {key}={value!r}, which does not come from this call. The default in the code is {key}="
                   for key, value in ((attached or {}).get("params") or {}).items()
                   if value is not None and key not in {*mapping, *config.get("params", {})}
                   and code_inputs(code, language).settings.get(key, value) != value}
    assert all(repr(key) in said for key in by_name) and all(text in said for text in from_before)
    assert bool(said) == bool(by_name or from_before)


# The evaluator that the app writes for "check the JSON", shortened. It returns early when nothing is expected.
APP_JSON = """def evaluate(input, output, expected, context, **kwargs):
    if expected is None:
        return {"score": 1.0, "reason": "Output is valid JSON"}
    return output == expected
"""
JSON_JS = """function evaluate({ input, output, expected, context, ...kwargs }) {
  if (expected == null) return { score: 1, reason: "Valid JSON" };
  return output === expected ? 1 : 0;
}"""


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("code,language", [
    (APP_JSON, "python"), (JSON_JS, "javascript"), (JSON_JS.replace("== null", "=== undefined"), "javascript"),
    ("def evaluate(output, expected=None):\n    return 1.0 if expected != None and output == expected else 0.5\n", "python"),
])
def test_an_input_that_the_code_compares_with_none_may_be_missing(code, language, is_async) -> None:
    for call in ({}, {"mapping": {"output": "output"}}):
        with pytest.warns(UserWarning, match="without a value for 'expected'"):
            assert _CodeEvalServer(code, language=language).run(is_async, **call) == {"mapping": {"output": "output-id"}}
    # Also for an evaluation that is attached without it.
    with pytest.warns(UserWarning, match="without a value for 'expected'"):
        assert _CodeEvalServer(code, language=language, attached={"mapping": {"output": "output-id"}}).run(is_async) is None
    # A column of its name is used.
    assert "expected" in _CodeEvalServer(code, ("output", "expected"), language).run(is_async)["mapping"]
    # Only what may be missing for certain: the other inputs are still needed.
    if language == "python":
        with pytest.raises(EvalRunError, match="'output'"):
            _CodeEvalServer(code, ("answer",)).run(is_async)


@pytest.mark.parametrize("template", [{}, SETTINGS])
@pytest.mark.parametrize("code,language", [(APP_JSON, "python"), (JSON_JS.replace(", ...kwargs", ""), "javascript")])
def test_own_code_may_miss_an_input_that_it_compares_with_none(code, language, template) -> None:
    for call in ({}, {"mapping": {"output": "output"}}):
        server = _CodeEvalServer(POSITIONAL, template=template)
        with pytest.warns(UserWarning, match="without a value for 'expected'"):
            assert server.run(config=_own(code, language=language), **call)["mapping"] == {"output": "output-id"}
    # A column of its name is used, and a None in the call is an answer.
    server = _CodeEvalServer(POSITIONAL, ("output", "expected"))
    assert server.run(config=_own(code, language=language))["mapping"] == IDS


def test_none_in_the_call_says_that_an_input_is_missing(recwarn) -> None:
    server = _CodeEvalServer(POSITIONAL)
    assert server.run(config=_own(APP_JSON, {"expected": None}), mapping={"output": "output"})["mapping"] == {"output": "output-id"}
    assert not recwarn.list


def test_javascript_that_compares_an_input_with_null_only_does_not_handle_a_missing_one() -> None:
    """The runner leaves it undefined, so ``=== null`` is false and the code goes on without a value."""
    code = JSON_JS.replace("== null", "=== null").replace(", ...kwargs", "")
    with pytest.raises(EvalRunError, match="'expected'"):
        _CodeEvalServer(POSITIONAL).run(config=_own(code, language="javascript"))
    with pytest.raises(EvalRunError, match="'expected'"):
        _CodeEvalServer(code, language="javascript").run()


@pytest.mark.parametrize("body,used", [
    ('return check("https://x.example/a", input) ? 1 : 0;', True),
    ("return check('//cdn.example/', input) ? 1 : 0;", True),
    ("return check(`https://x.example/${output}`, input) ? 1 : 0;", True),
    ("return `${output ? `//${input}` : '}'}` ? 1 : 0;", True),
    (r"return /^https?:\/\//.test(output) && input ? 1 : 0;", True),
    ("return /[/]//2 > 1 && input ? 1 : 0;", True),  # a regular expression that is divided
    ('return output === "\\"//" && input ? 1 : 0;', True),
    ("return { a: { b: `${{ c: 1 }.c}//` } } && input ? 1 : 0;", True),
    ("return output / 2 // input\n  > 1 ? 1 : 0;", False),
    ('return output ? 1 : 0; // see "https://x.example" for the input', False),
    ("/* the input\n   is not used */ return output ? 1 : 0;", False),
    ("return `${output /* input */}` ? 1 : 0;", False),
    # Not closed: every name counts as used.
    ("return `${output ? 1 : 0; // input", True),
])
def test_a_javascript_comment_is_no_text_and_a_text_is_no_comment(body, used) -> None:
    server = _CodeEvalServer(f"function evaluate({{ input, output }}) {{ {body}\n}}", language="javascript")
    if used:
        with pytest.raises(EvalRunError, match="'input'"):
            server.run()
    else:
        assert server.run() == {"mapping": {"output": "output-id"}}


def test_own_code_does_not_take_another_column_than_the_one_on_the_platform() -> None:
    server = _CodeEvalServer(BOTH, columns=("output", "expected", "answer"), attached={"mapping": {**IDS, "expected": "answer-id"}})
    with pytest.raises(EvalRunError, match=r"mapping=\{'output': 'output', 'expected': 'answer'\}"):
        server.run(config=_own(POSITIONAL), mapping={"output": "output"})
    assert server.changes == []


def test_a_setting_that_own_code_left_out_stays_left_out() -> None:
    """The server fills in the default of a setting that is not sent, and the function fails on it."""
    code = "def evaluate(output):\n    return 1.0\n"
    attached = {"mapping": {"output": "output-id"}, "params": {"limit": None}}
    versions = [{"id": "v1", "version_number": 1, "is_default": True, "config_snapshot": {"code": OPTIONAL}},
                {"id": "v2", "version_number": 2, "config_snapshot": {"code": code}}]
    for params in ({"limit": None}, {"limit": 5}, {}):
        server = _CodeEvalServer(OPTIONAL, attached={**attached, "params": params}, versions=versions, template=SETTINGS)
        server.metrics[0]["pinned_version_id"] = "v2"
        assert server.run(config={"run_config": {"pass_threshold": 0.4}})["params"] == {"limit": None}
    server = _CodeEvalServer(OPTIONAL, attached=attached, versions=versions, template=SETTINGS)
    server.metrics[0]["pinned_version_id"] = "v2"
    assert server.run() is None


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("attached", [None, {"mapping": IDS}])
@pytest.mark.parametrize("config,path", [
    (["x"], "config"), ({"config": "text"}, r'config\["config"\]'), ({"run_config": "text"}, r'config\["run_config"\]'),
    ({"params": ["x"]}, r'config\["params"\]'), ({"mapping": "output"}, r'config\["mapping"\]'),
])
def test_a_config_of_another_kind_is_refused_before_any_change(config, path, attached, is_async) -> None:
    """The platform stores ``{"config": "text"}``, and then no call about the dataset works any more."""
    server = _CodeEvalServer(BOTH, attached=attached)
    with pytest.raises(EvalRunError, match=f"{path} must be a dict, not"):
        server.run(is_async, config=config)
    assert server.changes == []


@pytest.mark.parametrize("value", [123, True, ["def evaluate(): ..."], {"python": "x"}, "", " \n"])
@pytest.mark.parametrize("attached", [None, {"mapping": IDS}])
def test_code_that_is_no_text_is_refused(value, attached) -> None:
    server = _CodeEvalServer(POSITIONAL, attached=attached)
    with pytest.raises(EvalRunError, match="code as text"):
        server.run(config={"config": {"code": value}})
    assert server.changes == []


@pytest.mark.parametrize("template", [{"owner": "system"}, {"eval_type": "llm"}, {"template_type": "composite"}])
def test_code_for_an_evaluator_that_would_not_run_it_is_refused(template) -> None:
    server = _CodeEvalServer(POSITIONAL, template=template)
    with pytest.raises(EvalRunError, match="does not run code from config"):
        server.run(config=_own(BOTH), mapping={"output": "output", "expected": "answer"})
    assert server.changes == []


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("attached", [None, {"mapping": IDS}])
def test_a_key_that_the_code_does_not_take_is_left_out_of_a_mapping(attached, is_async) -> None:
    mapping = {"output": "output", "expected": "answer", "gold": "no such column"}
    server = _CodeEvalServer(POSITIONAL, attached=attached)
    with pytest.warns(UserWarning, match="no input 'gold'"):
        assert server.run(is_async, mapping=mapping)["mapping"] == {"output": "output-id", "expected": "answer-id"}
    # Code that takes every name gets every key.
    assert "extra" in _CodeEvalServer(BOTH, attached=attached).run(is_async, mapping={"output": "output", "extra": "answer"})["mapping"]


@pytest.mark.parametrize("in_params", [False, True])
@pytest.mark.parametrize("code,language,mapping,warned", [
    (BOTH, "python", {"output": "output", "expectd": "answer"}, True),
    ("function evaluate({ output, expected, ...rest }) { return output === expected; }", "javascript", {"output": "output", "expectd": "answer"}, True),
    (BOTH, "python", {"output": "output", "row_context": "answer"}, False),
    # The code may read the name from its **kwargs, and nothing else is left out.
    ("def evaluate(output, **kwargs):\n    return kwargs.get('gold') == output\n", "python", {"output": "output", "gold": "answer"}, False),
    (ANY_NAME, "python", {"gold": "answer"}, False),
])
def test_a_key_that_the_code_does_not_list_is_named(code, language, mapping, warned, in_params, recwarn) -> None:
    server = _CodeEvalServer(code, language=language)
    if in_params:
        server.run(config={"params": {key: "x" for key in mapping if key != "output"}}, mapping={"output": "output"})
    else:
        assert server.run(mapping=mapping)["mapping"].keys() == mapping.keys()
    assert any("The call names 'expectd'" in str(w.message) for w in recwarn.list) == warned


@pytest.mark.parametrize("code", [
    "def main(output):\n    return 1.0\nevaluate = score\n",
    "def evaluate(output):\n    return 1.0\nif True:\n    def evaluate(output, gold):\n        return 1.0\n",
    "def evaluate(output):\n    return 1.0\nfrom scores import better as evaluate\n",
    "class evaluate:\n    pass\ndef main(output):\n    return 1.0\n",
])
def test_nothing_is_left_out_when_another_function_may_run(code) -> None:
    mapping = {"output": "output", "gold": "answer"}
    assert _CodeEvalServer(code).run(mapping=mapping)["mapping"] == {"output": "output-id", "gold": "answer-id"}


def test_a_function_inside_another_one_does_not_hide_the_inputs() -> None:
    code = ("class Judge:\n    def evaluate(self, a):\n        return 1.0\n\n"
            "def evaluate(output, expected):\n    def main(x):\n        return x\n    return Judge().evaluate(output == expected)\n")
    with pytest.raises(EvalRunError, match="'expected'"):
        _CodeEvalServer(code).run()


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("attached", [None, {"mapping": {"output": "output-id", "expected": "answer-id"}}])
@pytest.mark.parametrize("value", [5, -0.1, "high", True, float("nan")])
def test_a_wrong_threshold_in_the_config_is_refused_before_any_change(value, attached, is_async) -> None:
    for config in ({"pass_threshold": value}, {"run_config": {"pass_threshold": value}}):
        server = _CodeEvalServer(POSITIONAL, attached=attached)
        with pytest.raises(EvalRunError, match="threshold"):
            server.run(is_async, config=config, mapping={"output": "output", "expected": "answer"})
        assert server.changes == []


@pytest.mark.parametrize("is_async", [False, True])
def test_the_threshold_of_the_call_replaces_an_older_one(is_async) -> None:
    mapping = {"output": "output-id", "expected": "answer-id"}
    attached = {"mapping": mapping, "run_config": {"pass_threshold": 0.2, "model": "m"}}

    def sent(attached, **config):
        config = _CodeEvalServer(POSITIONAL, attached=attached).run(is_async, config=config)
        return config.get("run_config"), config.get("pass_threshold")

    # The one in run_config counts first, wherever it comes from.
    assert sent(attached, pass_threshold=0.9) == ({"pass_threshold": 0.9, "model": "m"}, 0.9)
    assert sent(attached, pass_threshold=0) == ({"pass_threshold": 0, "model": "m"}, 0)
    assert sent(attached, pass_threshold=0.9, run_config={"pass_threshold": 0.3}) == ({"pass_threshold": 0.3, "model": "m"}, 0.9)
    assert sent({"mapping": mapping, "pass_threshold": 0.9}, run_config={"pass_threshold": 0.3}) == ({"pass_threshold": 0.3}, 0.9)
    assert sent({"mapping": mapping}, pass_threshold=0.9) == (None, 0.9)


@pytest.mark.parametrize("is_async", [False, True])
def test_code_in_the_config_counts_from_the_first_call(is_async) -> None:
    """The server only stores the code of a new evaluation. An edit makes the run use it."""
    code = "def evaluate(output, gold):\n    return output == gold\n"
    server = _CodeEvalServer(POSITIONAL)
    sent = {"config": {"code": code}, "mapping": {"output": "output-id", "gold": "answer-id"}}
    assert server.run(is_async, config={"config": {"code": code}}, mapping={"output": "output", "gold": "answer"}) == sent
    assert [step for step, _ in server.changes] == ["add_user_eval", "edit_and_run_user_eval", "start_evals_process"]
    edit = server.changes[1][1]
    assert edit["config"] == sent and edit["pinned_version_id"] is None and edit["run"] is False
    # Without code in the call, attaching is enough.
    server = _CodeEvalServer(BOTH)
    server.run(is_async, config={"config": {"output": "score"}}, mapping={"output": "output"})
    assert [step for step, _ in server.changes] == ["add_user_eval", "start_evals_process"]


def test_a_judge_keeps_the_prompt_that_is_stored_with_an_evaluation() -> None:
    prompt = {"rule_prompt": "Is {{output}} right?", "output": "score"}
    server = _CodeEvalServer(None, attached={"mapping": {"output": "answer-id"}, "config": prompt},
                             template={"eval_type": "llm", "required_keys": ["output"], "config": {"required_keys": ["output"]}})
    assert server.run(mapping={"output": "output"}) == {"mapping": {"output": "output-id"}, "config": prompt}


@pytest.mark.parametrize("is_async", [False, True])
def test_a_config_reaches_an_evaluation_that_has_the_mapping_already(is_async) -> None:
    attached = {"mapping": {"output": "output-id"}, "params": {"reference": "", "limit": 3}, "reason_column": True}
    config = {"params": {"reference": "c"}}
    sent = {**attached, "params": {"reference": "c", "limit": 3}}
    for call in ({}, {"mapping": {"output": "output"}}):
        assert _CodeEvalServer(TEXT_DEFAULT, attached=attached).run(is_async, config=config, **call) == sent
        assert _CodeEvalServer(TEXT_DEFAULT, attached=sent).run(is_async, config=config, **call) is None
    # The server prefers a column, so the value for all rows takes its place.
    server = _CodeEvalServer(POSITIONAL, attached={"mapping": {"output": "output-id", "expected": "answer-id"}})
    assert server.run(is_async, config={"params": {"expected": "a"}}) == {
        "mapping": {"output": "output-id"}, "params": {"expected": "a"}}


def test_an_evaluator_that_reads_the_row_without_getting_it_is_told_how_to() -> None:
    code = "def evaluate(output=None, expected=None, **kwargs):\n    return bool(kwargs.get('row_context'))\n"
    with pytest.warns(UserWarning, match="The code reads row_context.*full_row") as caught:
        assert _CodeEvalServer(code, columns=("q", "a")).run() == {"mapping": {}}
    assert len(caught) == 1
    with pytest.raises(EvalRunError, match="pass config=.*full_row"):
        _CodeEvalServer(code.replace("bool(", "output or bool("), columns=("q", "a")).run()
    assert _CodeEvalServer(code, columns=("q", "a")).run(config=WHOLE_ROW) == {**WHOLE_ROW, "mapping": {}}


ONLY_OUTPUT = {"mapping": {"output": "output-id"}}


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("config", [None, {"pass_threshold": 0.4}])
@pytest.mark.parametrize("code,language,said", [
    # The evaluator got the input ``gold`` after it was attached, and no column has its name.
    (JS_GOLD, "javascript", "runs without a value for 'gold'"),
    # One with a default of None may have been left out on purpose, so its column is named and not taken.
    (JS_GOLD.replace("gold }", "gold = null }"), "javascript", "has a default for 'gold', and there is a column"),
    (GOLD, "python", "has a default for 'gold', and there is a column"),
    (GOLD.replace("gold=None", "gold: Optional[str] = None"), "python", "Add it to mapping to use the column"),
    # The platform gives Python code None, whatever default it has.
    ("def evaluate(output, labels=['Paris']):\n    return output in labels\n", "python", "runs with None for 'labels', and not with the default"),
    ("def evaluate(output, expected='a'):\n    return output == expected\n", "python", "runs with None for 'expected'"),
    # The code reads a name that it does not list.
    ("def evaluate(output, **kwargs):\n    return kwargs['gold']\n", "python", "without a value for 'gold'"),
    ("def evaluate(output, **kw):\n    return kw.get('gold') if 'gold' in kw else 0\n", "python", "without a value for 'gold'"),
    ("def evaluate(output, **kwargs):\n    return kwargs.get('gold', 'x') == output\n", "python", "has a default for 'gold', and there is a column"),
    ("def evaluate(output, **kwargs):\n    return score(**kwargs)\n", "python", "can read inputs that it does not list. It runs with 'output'"),
    ("function evaluate({ output, ...rest }) { return rest.gold === output; }", "javascript", "without a value for 'gold'"),
    ("function evaluate({ output, ...rest }) { return rest.gold ?? 1; }", "javascript", "has a default for 'gold', and there is a column"),
    ("function evaluate({ output, ...rest }) { return score(rest); }", "javascript", "can read inputs that it does not list"),
    ("const evaluate = ({ output, gold }) => output === gold;", "javascript", "can read inputs that it does not list"),
    # It reads the row and does not get it.
    ("def evaluate(output, row_context=None):\n    return row_context == output\n", "python", "The code reads row_context, but the evaluator does not ask for the row: pass config="),
    ("def evaluate(output, context):\n    return context['row'] == output\n", "python", "take **kwargs in the function and pass mapping with each of them"),
    ("def evaluate(output, context, **kwargs):\n    return context['row'] == output\n", "python", "To read other columns there, pass mapping with each of them"),
    ("def evaluate(output, context):\n    return context['row']['row_context'] == output\n", "python", "The function must take row_context or **kwargs."),
    ("def evaluate(output, **kwargs):\n    return kwargs['row_context']['a']\n", "python", "does not ask for the row: pass config="),
    ("function evaluate({ output, context }) { return context?.row?.a; }", "javascript", "To read the row, take row_context in the function instead"),
    ("function evaluate({ output, row_context }) { return row_context?.a; }", "javascript", "The code reads row_context, but the evaluator does not ask"),
    ("def evaluate(output, span_context=None):\n    return span_context == output\n", "python", "reads 'span_context', which a dataset does not have"),
    # An older function in a comment is not the one that runs.
    ("// function evaluate({ output }) { return 1; }\n" + JS_GOLD, "javascript", "runs without a value for 'gold'"),
    (JS_GOLD.replace(", gold", "") + "\n" + JS_GOLD, "javascript", "runs without a value for 'gold'"),
])
def test_an_attached_evaluation_says_what_its_code_does_not_get(code, language, said, config, is_async) -> None:
    columns = ("output",) if "value for 'gold'" in said else ("output", "gold")
    server = _CodeEvalServer(code, columns=columns, language=language, attached=ONLY_OUTPUT)
    with pytest.warns(UserWarning) as caught:
        assert server.run(is_async, **({"config": config} if config else {})) == (config and {**ONLY_OUTPUT, **config})
    assert [w for w in caught if said in str(w.message)] and len(caught) == 1, [str(w.message) for w in caught]
    assert caught[0].filename == __file__


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("config", [None, {"pass_threshold": 0.4}])
@pytest.mark.parametrize("code,language", [
    (GOLD.replace("=None", ""), "python"), (JS_GOLD, "javascript"),
])
def test_an_input_without_a_default_that_came_later_takes_the_column_with_its_name(code, language, config, is_async, recwarn) -> None:
    server = _CodeEvalServer(code, columns=("output", "gold"), language=language, attached=ONLY_OUTPUT)
    call = {"config": config} if config else {}
    sent = {**(config or {}), "mapping": {"output": "output-id", "gold": "gold-id"}}
    assert server.run(is_async, **call) == sent
    [said] = [str(w.message) for w in recwarn.list]
    assert "The mapping of 'quality' had nothing for 'gold', so the columns with these names are used and saved with it" in said
    # It is said once.
    recwarn.clear()
    assert _CodeEvalServer(code, columns=("output", "gold"), language=language, attached=sent).run(is_async) is None
    assert not recwarn.list


def test_a_name_of_earlier_code_in_the_mapping_does_not_answer_for_code_that_takes_all() -> None:
    code = "def evaluate(output, **kwargs):\n    return score(**kwargs)\n"
    server = _CodeEvalServer(code, columns=("output", "expected", "gold"), attached={"mapping": IDS})
    with pytest.warns(UserWarning, match="can read inputs that it does not list. It runs with 'output', 'expected'. Pass mapping"):
        assert server.run() is None


def test_a_mapping_in_the_call_may_leave_out_an_input_with_none_as_default(recwarn) -> None:
    assert _CodeEvalServer(GOLD, columns=("output", "gold"), attached=ONLY_OUTPUT).run(mapping={"output": "output"}) is None
    assert not recwarn.list


def test_the_mapped_value_of_a_number_a_boolean_or_a_list_is_named_as_text() -> None:
    code = "def evaluate(output, strict=True, word='a', labels=['a']):\n    return strict and labels\n"
    server = _CodeEvalServer(code, columns=("output", "strict", "word", "labels"))
    with pytest.warns(UserWarning, match="gets the mapped value of 'strict', 'labels' as text") as caught:
        server.run(mapping={"output": "output", "strict": "strict", "word": "word", "labels": "labels"})
    assert len(caught) == 1


@pytest.mark.parametrize("code,template,ways", [
    ("def evaluate(output, labels=['a']):\n    return labels\n", {}, 'If the score needs it, give the value in config={"params": {...}}.'),
    ("def evaluate(output, labels=['a']):\n    return labels\n", SETTINGS, "If the score needs it, write the value into the code."),
    ("def evaluate(output, expected='a'):\n    return expected\n", {}, 'If the score needs it, add it to mapping or give the value in config='),
])
def test_a_column_is_no_way_to_give_a_list(code, template, ways) -> None:
    with pytest.warns(UserWarning) as caught:
        _CodeEvalServer(code, template=template).run(mapping={"output": "output"})
    assert ways in str(caught[0].message) and len(caught) == 1


@pytest.mark.parametrize("config", [WHOLE_ROW, {}])
def test_javascript_code_never_gets_context(config) -> None:
    code = "function evaluate({ output, context, row_context }) { return context?.row ?? row_context; }"
    with pytest.warns(UserWarning, match="reads context, which JavaScript code does not get") as caught:
        _CodeEvalServer(code, language="javascript").run(config=config)
    assert len(caught) == 1


def test_a_none_in_params_is_undefined_in_javascript(recwarn) -> None:
    code = JSON_JS.replace("== null", "=== null").replace(", ...kwargs", "")
    with pytest.raises(EvalRunError, match="give None for it in params. JavaScript code gets undefined then, so compare it with == null"):
        _CodeEvalServer(POSITIONAL).run(config=_own(code, language="javascript"), mapping={"output": "output"})
    _CodeEvalServer(POSITIONAL).run(config=_own(code, {"expected": None}, "javascript"), mapping={"output": "output"})
    assert "JavaScript code gets undefined for 'expected', and not null" in str(recwarn.pop(UserWarning).message)
    recwarn.clear()
    _CodeEvalServer(POSITIONAL).run(config=_own(JSON_JS, {"expected": None}, "javascript"), mapping={"output": "output"})
    assert not recwarn.list


@pytest.mark.parametrize("code,language,attached", [
    (GOLD.replace("output == gold", "output"), "python", ONLY_OUTPUT),  # no column has the name of an input with None
    ("def evaluate(output, **kwargs):\n    return output\n", "python", ONLY_OUTPUT),
    ("function evaluate({ output, ...rest }) { return output; }", "javascript", ONLY_OUTPUT),
    ("def evaluate(output, **kwargs):\n    return kwargs['gold']\n", "python", {"mapping": {**ONLY_OUTPUT["mapping"], "gold": "answer-id"}}),
    ("def evaluate(output, **kwargs):\n    return kwargs.get('limit', 5)\n", "python", ONLY_OUTPUT),
    ("def evaluate(output, context, row_context=None):\n    '''Uses no context.'''\n    return output\n", "python", ONLY_OUTPUT),
    ("def evaluate(output, context):\n    return context == output\n", "python", {"mapping": {**ONLY_OUTPUT["mapping"], "context": "answer-id"}}),
    ("function evaluate({ output, labels = ['a'] }) { return labels.includes(output); }", "javascript", ONLY_OUTPUT),
])
def test_an_attached_evaluation_that_gets_all_runs_without_a_word(recwarn, code, language, attached) -> None:
    assert _CodeEvalServer(code, language=language, attached=attached).run() is None
    assert not recwarn.list, [str(w.message) for w in recwarn.list]


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("attached", [None, ONLY_OUTPUT])
def test_the_settings_of_a_main_function_are_sent(attached, is_async, recwarn) -> None:
    """The platform finds settings only in ``evaluate``, and gives any other function None for them."""
    server = _CodeEvalServer("def main(output, strict=True, limit=5):\n    return strict\n", attached=attached)
    assert server.run(is_async) == {**ONLY_OUTPUT, "params": {"strict": True, "limit": 5}}
    assert not recwarn.list


@pytest.mark.parametrize("own", [False, True])
def test_an_empty_text_in_params_is_named_when_the_default_runs(own) -> None:
    code = "def evaluate(output, word='a'):\n    return word\n"
    server = _CodeEvalServer(code, columns=("output",))
    if own:
        with pytest.raises(EvalRunError, match="an empty text in params"):
            server.run(config=_own(code, {"word": ""}))
        return
    with pytest.warns(UserWarning, match="for an empty text in params, so eval template 'quality' runs with word='a'"):
        server.run(config={"params": {"word": ""}})


def test_a_stored_default_of_another_version_is_named(recwarn) -> None:
    """The platform stores the defaults with an evaluation. They do not follow the evaluator."""
    def code(limit):
        return f"def evaluate(output, limit={limit}):\n    return limit\n"

    def snapshot(limit):
        return {"code": code(limit), "function_params_schema": {"limit": {"type": "integer", "default": limit}}}

    versions = [{"id": "v0", "version_number": 0, "config_snapshot": {"code": code(6)}},  # from code in a call: no schema
                {"id": "v1", "version_number": 1, "config_snapshot": snapshot(5)},
                {"id": "v2", "version_number": 2, "is_default": True, "config_snapshot": snapshot(7)}]
    for stored, word in ((5, "runs with limit=5, which does not come from this call. The default in the code is limit=7"),
                         (7, None), (6, None)):
        server = _CodeEvalServer(code(7), template={"version_count": 2}, versions=versions, attached={**ONLY_OUTPUT, "params": {"limit": stored}})
        assert server.run() is None
        said = [str(w.message) for w in recwarn.list]
        assert len(said) == bool(word) and (not word or word in said[0])
        recwarn.clear()
        server.run(config={"params": {"limit": 5}})  # chosen in the call
        assert not recwarn.list
        # Own code stops when the value is a default from before, and not when somebody chose it.
        for own in (7, 9):
            server.changes.clear()
            if stored == own or stored == 6:
                assert server.run(config=_own(code(own)))["params"] == {"limit": stored}
            else:
                with pytest.raises(EvalRunError, match=rf"'limit' \({own} in the code, but {stored} would be sent\)"):
                    server.run(config=_own(code(own)))
                assert server.changes == []
        recwarn.clear()


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("config", [None, {"pass_threshold": 0.4}])
def test_a_setting_that_the_evaluator_has_again_runs_with_its_default(config, is_async) -> None:
    """While the evaluator did not have it, None was stored for it. The runner would hand that over."""
    code = "def evaluate(output, limit=5):\n    return limit\n"
    server = _CodeEvalServer(code, attached={**ONLY_OUTPUT, "params": {"limit": None}})
    call = {"config": config} if config else {}
    with pytest.warns(UserWarning, match="has None for 'limit'. Eval template 'quality' runs with the default in its code: limit=5"):
        assert server.run(is_async, **call) == {**ONLY_OUTPUT, **(config or {}), "params": {"limit": 5}}
    # None in the call is an answer, and JavaScript code takes its own default.
    server =_CodeEvalServer(code, attached={**ONLY_OUTPUT, "params": {"limit": 5}})
    assert server.run(is_async, config={"params": {"limit": None}}) == {**ONLY_OUTPUT, "params": {"limit": None}}
    js = "function evaluate({ output, limit = 5 }) { return limit; }"
    assert _CodeEvalServer(js, language="javascript", attached={**ONLY_OUTPUT, "params": {"limit": None}}).run(is_async) is None


def test_the_language_of_own_code_is_sent_under_the_name_that_the_platform_reads() -> None:
    sent = _CodeEvalServer(POSITIONAL).run(config={"config": {"code": JS_GOLD, "code_language": "javascript"}}, mapping={"output": "output", "gold": "answer"})
    assert sent["config"] == {"code": JS_GOLD, "code_language": "javascript", "language": "javascript"}
    # The language of earlier code in a call is stored, and does not count for this code.
    stored = {**ONLY_OUTPUT, "config": {"code": JS_GOLD, "language": "javascript"}}
    code = "def evaluate(output):\n    return 1.0\n"
    sent = _CodeEvalServer(POSITIONAL, attached=stored).run(config={"config": {"code": code}})
    assert sent["config"] == {"code": code, "language": "python"}


FORMER = {"config": {"function_params_schema": {"limit": {"type": "integer", "default": 5}}}}


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("own", [False, True])
def test_the_default_of_a_setting_that_is_an_input_now_does_not_count(own, is_async, recwarn) -> None:
    """The platform keeps it for the evaluator and for the evaluations, and still hands it over."""
    limit, none = ("def evaluate(output, limit%s):\n    return limit\n" % default for default in ("", "=None"))

    def run(code, attached, columns=("output",), **call):
        server = _CodeEvalServer(POSITIONAL if own else code, columns=columns, attached=attached, template={"version_count": 1, **FORMER})
        if own:
            call["config"] = {**_own(code), **call.get("config", {})}
        sent = server.run(is_async, **call)
        return sent and (sent["mapping"], sent.get("params"))

    old = {**ONLY_OUTPUT, "params": {"limit": 5}}
    with_column = {"output": "output-id", "limit": "limit-id"}
    # An input without a default takes the column with its name.
    assert run(limit, old, ("output", "limit"))[0] == with_column
    assert run(limit, None, ("output", "limit"))[0] == with_column
    with pytest.raises(EvalRunError, match="'limit'"):
        run(limit, old)
    # One with None gets None, also on a new dataset. A value of this call and one that was chosen before stay.
    if not own:
        assert run(none, old) == (ONLY_OUTPUT["mapping"], {"limit": None})
        assert run(none, None, mapping={"output": "output"}) == (ONLY_OUTPUT["mapping"], {"limit": None})
        assert run(none, {**ONLY_OUTPUT, "params": {"limit": 9}}) is None
    assert run(none, old, config={"params": {"limit": None}}) == (ONLY_OUTPUT["mapping"], {"limit": None})
    assert run(none, old, config={"params": {"limit": 5}}) in (None, (ONLY_OUTPUT["mapping"], {"limit": 5}))


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("attached", [None, {**ONLY_OUTPUT, "params": {"limit": 5}}])
@pytest.mark.parametrize("code,language,sent,said", [
    # Without a default in the code it is as an input that has no value.
    ("def evaluate(output, **kwargs):\n    return kwargs.get('limit')\n", "python", None, "runs without a value for 'limit'"),
    ("function evaluate({ output, ...rest }) { return rest.limit; }", "javascript", None, "runs without a value for 'limit'"),
    # With one, the code runs with the older default, and so may code that does not say which names it reads.
    ("def evaluate(output, **kwargs):\n    return kwargs.get('limit', 10)\n", "python", 5, "runs with limit=5, the default of an earlier version of the evaluator"),
    ("function evaluate({ output, ...rest }) { return rest.limit ?? 10; }", "javascript", 5, "runs with limit=5, the default of an earlier version"),
    ("def evaluate(output, **kwargs):\n    return score(**kwargs)\n", "python", 5, "runs with limit=5 from its settings, which can be the default of an earlier version of the evaluator"),
    ("evaluate = lambda output, limit=10: limit\n", "python", 5, "runs with limit=5 from its settings, which can be the default of an earlier version of the evaluator"),
])
def test_the_default_of_a_former_setting_in_kwargs_is_not_silent(code, language, sent, said, attached, is_async, recwarn) -> None:
    versions = [{"id": "v1", "version_number": 1, "config_snapshot": {"code": "def evaluate(output, limit=5):\n    return limit\n", **FORMER["config"]}},
                {"id": "v2", "version_number": 2, "is_default": True, "config_snapshot": {"code": code, "language": language}}]

    def server():
        return _CodeEvalServer(code, columns=("output",), language=language, attached=attached,
                               template={**FORMER, "version_count": 2}, versions=versions)

    for call in ({}, {"mapping": {"output": "output"}}):
        with pytest.warns(UserWarning) as caught:
            config = server().run(is_async, **call)
        assert sent is not None or config["params"] == {"limit": None}
        assert said in " ".join(str(w.message) for w in caught)
    # A value of the call is the answer.
    recwarn.clear()
    server().run(is_async, mapping={"output": "output"}, config={"params": {"limit": 5}})
    assert not recwarn.list, [str(w.message) for w in recwarn.list]


def test_an_evaluator_with_one_version_has_no_default_of_an_earlier_one(recwarn) -> None:
    """The platform finds the setting of a function with a decorator, and this package does not."""
    code = "@same\ndef evaluate(output, limit=5):\n    return limit\n"
    _CodeEvalServer(code, template=FORMER).run(mapping={"output": "output"})
    assert not recwarn.list, [str(w.message) for w in recwarn.list]


def test_an_async_function_is_named() -> None:
    with pytest.warns(UserWarning, match="is an 'async def'. The platform does not wait for it and scores every row 1.0") as caught:
        _CodeEvalServer("async def evaluate(output):\n    return 0.0\n").run()
    assert len(caught) == 1


@pytest.mark.parametrize("config,wrong,right", [
    ({"strict": False}, 'config["strict"]', {"params": {"strict": False}}),
    ({"run_config": {"strict": False, "threshold": 0.9}}, 'config["run_config"]["strict"], config["run_config"]["threshold"]',
     {"params": {"strict": False}, "pass_threshold": 0.9}),
    ({"config": {"params": {"strict": False}}}, 'config["config"]["params"]', {"params": {"strict": False}}),
    ({"code": "x"}, 'config["code"]', {"config": {"code": "..."}}),
    ({"param": {"strict": False}}, 'config["param"]', {"params": {"strict": False}}),
    ({"mappings": {"output": "output"}}, 'config["mappings"]', {"mapping": {"output": "output"}}),
])
def test_what_nothing_reads_is_named_with_its_place(config, wrong, right) -> None:
    server = _CodeEvalServer("def evaluate(output, strict=True):\n    return strict\n", columns=("output",))
    with pytest.warns(UserWarning) as caught:
        server.run(config=config)
    assert [str(w.message) for w in caught] == [f"Nothing reads {wrong}. The right place is config={right!r}."]


def test_the_id_of_no_column_is_named(recwarn) -> None:
    server = _CodeEvalServer(POSITIONAL)
    server.columns.append({"id": DATASET_ID, "name": "gold"})
    server.run(mapping={"output": "output", "expected": DATASET_ID})
    assert not recwarn.list
    with pytest.warns(UserWarning, match="no column with the ID that the mapping of 'quality' gives for 'expected'") as caught:
        _CodeEvalServer(POSITIONAL).run(mapping={"output": "output", "expected": DATASET_ID})
    assert len(caught) == 1


def test_the_command_says_things_with_its_own_options(capsys) -> None:
    def run(code, *more, **server):
        with httpx.Client(transport=httpx.MockTransport(_CodeEvalServer(code, **server))) as http:
            args = build_parser().parse_args(["evals", "run", "--dataset", DATASET_ID, "--eval", "quality", *more])
            args._platform_client_factory = lambda: Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
            return args.handler(args), capsys.readouterr().err

    in_config = "In this command they stand in --config, as JSON: --config '{\"mapping\": {\"<input>\": \"<column>\"}, "
    # The same warning comes in each call, without the path of this package.
    for _ in range(2):
        status, said = run(STARTER, "--no-wait")
        assert status == 0 and said.count("\n") == 1
        assert said.startswith("warning: Eval template 'quality' runs without a value for 'expected'.") and in_config in said
    status, said = run(POSITIONAL, "--no-wait")
    assert status == 1 and said.startswith("error: Eval template 'quality' needs a value for 'expected'") and in_config in said
    handler, _ = _mock_dataset_eval_api(stats_sequence=[{"status": "Running"}])
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        args = build_parser().parse_args(["evals", "run", "--dataset", DATASET_ID, "--eval", "is_json", "--timeout", "0.001"])
        args._platform_client_factory = lambda: Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        assert args.handler(args) == 1
    said = capsys.readouterr().err
    assert "Pass a longer --timeout to wait" in said and "timeout_s" not in said


def test_a_name_in_mapping_and_params_is_named() -> None:
    with pytest.warns(UserWarning, match="gives 'expected' in mapping and in params. The mapping counts") as caught:
        _CodeEvalServer(POSITIONAL).run(mapping={"output": "output", "expected": "answer"}, config={"params": {"expected": "a"}})
    assert len(caught) == 1


def test_a_config_in_the_right_place_is_not_questioned(recwarn) -> None:
    config = {"params": {"strict": False}, "pass_threshold": 0.9, "reason_column": True,
              "run_config": {"model": "m", "pass_threshold": 0.4}, "config": {"output": "score"}}
    _CodeEvalServer("def evaluate(output, model, strict=True):\n    return strict\n", columns=("output", "model")).run(config=config)
    assert not recwarn.list, [str(w.message) for w in recwarn.list]


def test_the_refusal_for_an_input_with_a_default_says_how_to_run_without_it() -> None:
    with pytest.raises(EvalRunError, match="A mapping that leaves out 'gold' runs without it"):
        _CodeEvalServer(GOLD).run()
    with pytest.raises(EvalRunError) as refused:
        _CodeEvalServer(POSITIONAL).run()
    assert "leaves out" not in str(refused.value)
    # Left out, this one would be None and not its default.
    with pytest.raises(EvalRunError, match="'labels' can also have one value for all rows, in config=") as refused:
        _CodeEvalServer("def evaluate(output, labels=['a']):\n    return output in labels\n").run()
    assert "leaves out" not in str(refused.value)


@pytest.mark.parametrize("template", [{}, SETTINGS])
def test_a_none_for_an_input_is_not_sent_to_an_evaluator_with_settings(template, recwarn) -> None:
    """The platform refuses the name there, and no value says the same."""
    sent = _CodeEvalServer(POSITIONAL, template=template).run(config=_own(GOLD, {"gold": None}))
    assert (sent["mapping"], sent["params"]) == (ONLY_OUTPUT["mapping"], {"limit": None} if template else {"gold": None})


def test_the_inputs_are_those_of_the_version_that_runs() -> None:
    versions = [
        {"id": "v1", "version_number": 1, "is_default": True, "config_snapshot": {"code": OPTIONAL, "language": "python"}},
        {"id": "v2", "version_number": 2, "is_default": False, "config_snapshot": {"code": POSITIONAL}},
    ]
    server = _CodeEvalServer(POSITIONAL, template={"version_count": 2}, versions=versions)
    # The platform fills in the settings of the newest code only, so the one of this version is sent.
    assert server.run(mapping={"output": "output"}) == {"mapping": {"output": "output-id"}, "params": {"max_words": 100}}


def test_no_evaluation_changes_when_a_later_one_is_refused() -> None:
    existing = [{"id": USER_EVAL_1, "name": "is_json", "template_id": TEMPLATE_JSON_ID, "column_id": "col-json",
                 "config": {"mapping": {"output": "old-column-id"}}}]
    handler, calls = _mock_dataset_eval_api(existing_evals=existing)

    def with_code_eval(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/{TEMPLATE_REL_ID}/detail/"):
            return httpx.Response(200, json={"status": True, "result": {
                "id": TEMPLATE_REL_ID, "required_keys": [], "code": POSITIONAL, "code_language": "python"}})
        return handler(request)

    with httpx.Client(transport=httpx.MockTransport(with_code_eval)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        with pytest.raises(EvalRunError, match="'relevance' needs a value for 'expected'"):
            client.evals.run(dataset=DATASET_ID, eval_templates=["is_json", "relevance"], mapping={"output": "output"})
    assert not any("edit_and_run_user_eval" in path or path.endswith("add_user_eval/") for _, path in calls)


def test_evals_run_sync_polls_and_summarizes_per_row_scores() -> None:
    handler, calls = _mock_dataset_eval_api()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        res = client.evals.run(
            dataset="qa-eval-set",
            eval_templates=["is_json", "relevance"],
            poll_interval_s=0.001,
            timeout_s=2.0,
        )

    assert isinstance(res, EvalRunResult)
    assert res.dataset_id == DATASET_ID
    assert res.dataset_name == "qa-eval-set"
    assert res.status == "completed"
    assert res.user_eval_ids == [USER_EVAL_1, USER_EVAL_2]
    assert len(res.rows) == 2
    assert res.rows[0].scores == {"is_json": 1.0, "relevance": 0.9}
    assert res.rows[0].passed == {"is_json": True, "relevance": True}
    assert res.rows[1].passed == {"is_json": False, "relevance": True}
    assert res.summary.total_rows == 2
    assert res.summary.passed == 1
    assert res.summary.failed == 1
    assert res.summary.pending == 0
    assert res.summary.pass_rate == 0.5
    assert res.summary.per_eval["is_json"]["average_score"] == 0.5
    assert res.summary.per_eval["relevance"]["pass_rate"] == 1.0
    assert calls.count(("GET", f"/model-hub/develops/{DATASET_ID}/get_evals_list/")) == 4


def test_evals_run_async_reuses_existing_eval() -> None:
    handler, calls = _mock_dataset_eval_api(
        existing_evals=[{"id": USER_EVAL_1, "name": "is_json", "template_id": TEMPLATE_JSON_ID, "column_id": "col-json"}],
        stats_sequence=[{"status": "Completed"}],
    )

    async def _run() -> EvalRunResult:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = AsyncClient(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
            return await client.evals.run(
                dataset=DATASET_ID,
                eval_templates="is_json",
                poll_interval_s=0.001,
            )

    res = asyncio.run(_run())

    assert res.status == "completed"
    assert res.user_eval_ids == [USER_EVAL_1]
    assert ("POST", f"/model-hub/develops/{DATASET_ID}/add_user_eval/") not in calls
    assert res.summary.total_rows == 2
    assert res.summary.passed == 1
    assert res.summary.failed == 1


def test_evals_run_validation_before_request() -> None:
    calls: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        with pytest.raises(EvalRunError, match="dataset"):
            client.evals.run(dataset="", eval_templates=["is_json"])
        with pytest.raises(EvalRunError, match="at least one"):
            client.evals.run(dataset=DATASET_ID, eval_templates=[])
    assert calls == []


def test_cli_futureagi_evals_run_table_json_and_fail_under(capsys: pytest.CaptureFixture[str]) -> None:
    handler, _ = _mock_dataset_eval_api(stats_sequence=[{"status": "Completed"}])
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        parser = build_parser()

        # Human-readable summary + per-row output
        args = parser.parse_args(["evals", "run", "--dataset", "qa-eval-set", "--eval", "is_json", "--poll-interval", "0.001"])
        args._platform_client_factory = lambda: client
        assert args.handler(args) == 1
        out = capsys.readouterr().out
        assert "1/2 passed" in out
        assert "row[0] (row-1)" in out

        # JSON output + --fail-under 0.8 returns exit code 1 (pass_rate is 0.5)
        args2 = parser.parse_args(
            ["evals", "run", "--dataset", DATASET_ID, "--eval", "is_json", "--json", "--fail-under", "0.8", "--poll-interval", "0.001"]
        )
        args2._platform_client_factory = lambda: client
        assert args2.handler(args2) == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["summary"]["pass_rate"] == 0.5
        assert len(payload["rows"]) == 2


@pytest.mark.parametrize("config,pin,override,passed", [
    ({}, "pin", None, False),
    ({}, "removed", None, True),
    ({"run_config": {"pass_threshold": 0.7}, "pass_threshold": 1}, "pin", None, True),
    ({"pass_threshold": 0.9}, None, None, False),
    ({"pass_threshold": 0.9}, "pin", 0, True),
])
def test_run_honors_pinned_version_and_threshold_precedence(config, pin, override, passed):
    handler, calls = _mock_dataset_eval_api(
        existing_evals=[{"id": USER_EVAL_1, "name": "quality", "template_id": TEMPLATE_JSON_ID,
                         "column_id": "col-json", "pinned_version_id": pin, "config": config,
                         "run_config": {"pass_threshold": 0.5}}],
        stats_sequence=[{"status": "Completed"}],
        rows=[{"row_id": "r", "col-json": {"cell_value": "0.8", "status": "pass"}}],
    )
    with Client(api_key="k", secret_key="s", base_url="https://api.example.com",
                http_client=httpx.Client(transport=httpx.MockTransport(handler))) as client:
        result = client.evals.run(dataset=DATASET_ID, eval_templates="quality", pass_threshold=override)
    assert result.rows[0].passed["quality"] is passed
    assert result.summary.passed == int(passed)
    versions = [p for _, p in calls if p.endswith("/versions/")]
    assert bool(versions) == (pin is not None and not config and override is None)


@pytest.mark.parametrize("status,expected", [("Failed", "failed"), ("Cancelled", "failed"), ("Running", "pending")])
def test_cli_does_not_pass_stale_rows_when_job_fails_or_times_out(status, expected, capsys):
    handler, calls = _mock_dataset_eval_api(stats_sequence=[{"status": status}])
    with Client(api_key="k", secret_key="s", base_url="https://api.example.com",
                http_client=httpx.Client(transport=httpx.MockTransport(handler))) as client:
        args = build_parser().parse_args(["evals", "run", "--dataset", DATASET_ID, "--eval", "is_json",
                                          "--timeout", "0.001", "--json"])
        args._platform_client_factory = lambda: client
        assert args.handler(args) == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == expected
        assert payload["rows"] == []
        assert ("is_json" in payload["error"]) and status in payload["error"]
    # The columns before the run, and after a failure the state of the run. No rows.
    assert len([p for _, p in calls if p.endswith("get-dataset-table/")]) == (2 if expected == "failed" else 1)


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("listed,table,expected,error", [
    # After a failed run the list says so until the next run has ended. The table has the state of that run.
    (["Failed", "Failed", "Completed"], ["NotStarted", "Running"], "completed", None),
    (["PartialCompleted", "Completed"], ["Running"], "completed", None),
    # The run ends between the two requests.
    (["Failed", "Completed"], ["Completed"], "completed", None),
    # The next run fails too: the list never changes.
    (["Failed"], ["NotStarted", "Running", "Failed"], "failed", "The run failed: 'is_json' is Failed"),
    (["Failed"], [None], "failed", "The run failed: 'is_json' is Failed"),
    (["PartialCompleted"], [None], "failed", "The run failed: 'is_json' is PartialCompleted"),
])
def test_the_state_of_an_earlier_run_is_not_the_result(listed, table, expected, error, is_async) -> None:
    result = _run_after(listed, table, is_async, timeout_s=5)
    assert (result.status, result.error, len(result.rows)) == (expected, error, 1 if expected == "completed" else 0)
    assert result.to_dict()["error"] == error


@pytest.mark.parametrize("is_async", [False, True])
def test_a_run_that_never_ends_says_what_happened(is_async) -> None:
    result = _run_after(["Failed"], ["NotStarted"], is_async, timeout_s=0.01)
    assert (result.status, result.rows) == ("pending", [])
    assert result.error.startswith("No result after 0.01 seconds: 'is_json' is NotStarted.")


PARTLY_FAILED = [
    {"row_id": "good", "col-json": {"cell_value": "0.8", "status": "pass"}},
    {"row_id": "broken", "col-json": {"cell_value": "Evaluation failed. Please rerun the evaluation.", "status": "error"}},
    {"row_id": "broken-old", "col-json": {"cell_value": "0.9", "status": "error"}},
]


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("listed,table", [
    (["PartialCompleted"], ["PartialCompleted"]),
    (["Running", "PartialCompleted"], ["PartialCompleted"]),
    # The list still has the end of an earlier run.
    (["Failed"], ["Running", "PartialCompleted"]),
])
def test_a_run_that_failed_for_some_rows_gives_the_others(listed, table, is_async) -> None:
    result = _run_after(listed, table, is_async, timeout_s=5, rows=PARTLY_FAILED)
    assert result.status == "partial"
    assert result.error == ("Some rows have no result: 'is_json' for 2 of 3 rows (broken, broken-old). "
                            "The others are in the result.")
    assert [(row.scores["is_json"], row.passed["is_json"], bool(row.errors["is_json"])) for row in result.rows] == [
        (0.8, True, False), (None, None, True), (None, None, True)]
    summary = result.summary
    assert (summary.total_rows, summary.passed, summary.failed, summary.no_result, summary.skipped) == (3, 1, 0, 2, 0)
    assert (summary.pass_rate, summary.per_eval["is_json"]["average_score"]) == (1.0, 0.8)


# The table of docs/evaluations.md: the cell, its status, and then the verdict, the score and what it counts as.
CELLS = {
    "passed": ("Passed", "pass", True, 1.0, "passed"),
    "failed": ("Failed", "pass", False, 0.0, "failed"),
    "a score that passes": ("0.8", "pass", True, 0.8, "passed"),
    "a score that fails": ("0.2", "pass", False, 0.2, "failed"),
    "skipped": ("N/A", "pass", None, None, "skipped"),
    "broken": ("error", "error", None, None, "no_result"),
    "stopped": ("Evaluation stopped by user", "error", None, None, "no_result"),
    "stopped, with an old value": ("Passed", "error", None, None, "no_result"),
    "running, with an old value": ("Passed", "running", None, None, "no_result"),
    "empty": ("", "pass", None, None, "no_result"),
    "not there": (None, None, None, None, "no_result"),
    "a count": ("7", "pass", None, None, "no_result"),
}


@pytest.mark.parametrize("case", list(CELLS))
def test_what_a_cell_counts_as(case, capsys) -> None:
    value, status, passed, score, counts_as = CELLS[case]
    cell = {} if status is None else {"col-json": {"cell_value": value, "status": status}}
    rows = [{"row_id": "r", **cell}, {"row_id": "good", "col-json": {"cell_value": "Passed", "status": "pass"}}]
    code, out, _ = _command(rows, "--json", "--fail-under", "0.6", capsys=capsys)
    payload = json.loads(out)
    row, summary = payload["rows"][0], payload["summary"]
    assert (row["passed"]["is_json"], row["scores"]["is_json"]) == (passed, score)
    assert (row["errors"]["is_json"] is not None) == (counts_as == "no_result")
    expected = {key: int(key == counts_as) + int(key == "passed") for key in ("passed", "failed", "no_result", "skipped")}
    for counts in (summary, summary["per_eval"]["is_json"]):
        assert {key: counts[key] for key in expected} == expected
        assert counts["pass_rate"] == (0.5 if counts_as == "failed" else 1.0)
    assert payload["status"] == ("partial" if counts_as == "no_result" else "completed")
    assert code == (0 if counts_as in ("passed", "skipped") else 1)


def test_a_row_with_one_evaluation_without_a_result_makes_the_run_partial(capsys) -> None:
    rows = [{"row_id": "r", "col-json": {"cell_value": "Passed", "status": "pass"}, "col-rel": {"cell_value": "0.9", "status": "running"}}]
    payload = json.loads(_command(rows, "--eval", "relevance", "--json", capsys=capsys)[1])
    assert (payload["status"], payload["summary"]["passed"], payload["summary"]["no_result"]) == ("partial", 0, 1)
    assert payload["error"] == "Some rows have no result: 'relevance' for 1 of 1 rows (r). The others are in the result."


def test_a_run_without_any_result_is_failed_and_has_no_pass_rate(capsys) -> None:
    rows = [{"row_id": f"r{i}", "col-json": {"cell_value": "error", "status": "error"}} for i in range(7)] + [
        {"row_id": "skipped", "col-json": SKIPPED}]
    code, out, _ = _command(rows, "--json", "--fail-under", "0", capsys=capsys)
    payload = json.loads(out)
    assert (code, payload["status"], payload["summary"]["pass_rate"]) == (1, "failed", None)
    assert payload["error"] == "No row has a result: 'is_json' for 7 of 8 rows (r0, r1, r2, r3, r4 and 2 more)."
    assert "(pass_rate=-)" in _command(rows, capsys=capsys)[1]


@pytest.mark.parametrize("options,code", [([], 1), (["--fail-under", "0.4"], 1), (["--fail-under", "0.3"], 0)])
def test_rows_without_a_result_count_against_the_gate(options, code, capsys) -> None:
    found, out, err = _command(PARTLY_FAILED, *options, capsys=capsys, status="PartialCompleted")
    assert found == code
    assert "Summary: 1/3 passed, 0 failed, 0 pending, 2 without a result (pass_rate=100.0%)" in out
    assert "row[0] (good): is_json=0.8(PASS)" in out
    assert "row[1] (broken): is_json=None(NO RESULT)" in out
    assert "'is_json' for 2 of 3 rows (broken, broken-old)" in err
    assert "rows without a result count as not passed: 1 of 3 rows passed (33.3%), and" in err


SKIPPED = {"cell_value": "N/A", "status": "pass"}


@pytest.mark.parametrize("cells,code,passed,failed,skipped,rate", [
    (["Passed", "N/A"], 0, 1, 0, 1, 1.0),
    (["Passed", "Failed", "N/A"], 1, 1, 1, 1, 0.5),
    # Nothing was judged, so nothing shows that it is good.
    (["N/A", "N/A"], 1, 0, 0, 2, None),
])
def test_a_row_that_the_evaluator_skipped_did_not_fail(cells, code, passed, failed, skipped, rate, capsys) -> None:
    rows = [{"row_id": f"r{i}", "col-json": {"cell_value": cell, "status": "pass"}} for i, cell in enumerate(cells)]
    assert _command(rows, "--json", capsys=capsys)[0] == code
    assert _command(rows, "--json", "--fail-under", "0", capsys=capsys)[0] == (0 if passed else 1)
    payload = json.loads(_command(rows, "--json", capsys=capsys)[1])
    summary = payload["summary"]
    assert (payload["status"], payload["error"]) == ("completed", None)
    assert [summary[key] for key in ("passed", "failed", "no_result", "skipped", "pass_rate")] == [passed, failed, 0, skipped, rate]
    assert {key: summary["per_eval"]["is_json"][key] for key in ("skipped", "pass_rate")} == {"skipped": skipped, "pass_rate": rate}
    last = payload["rows"][-1]
    assert (last["scores"], last["passed"], last["errors"], last["results"]) == (
        {"is_json": None}, {"is_json": None}, {"is_json": None}, {"is_json": "N/A"})
    out = _command(rows, capsys=capsys)[1]
    assert f"{skipped} skipped (pass_rate={'-' if rate is None else format(rate, '.1%')})" in out and "is_json=N/A(SKIPPED)" in out


def test_a_row_passes_when_one_evaluator_passed_it_and_another_skipped_it(capsys) -> None:
    rows = [{"row_id": "r", "col-json": {"cell_value": "Passed", "status": "pass"}, "col-rel": SKIPPED}]
    payload = json.loads(_command(rows, "--eval", "relevance", "--json", capsys=capsys)[1])
    assert (payload["summary"]["passed"], payload["summary"]["skipped"]) == (1, 0)


def _command(rows, *options, capsys, status="Completed"):
    """``evals run`` for ``is_json`` with these rows as the result: the exit code, stdout and stderr."""
    api, _ = _mock_dataset_eval_api(stats_sequence=[{"status": status}], rows=rows)

    def handler(request):
        response = api(request)
        if request.url.path.endswith("/get-dataset-table/") and "column_config_only" in request.url.params:
            columns = [{"id": "result-id", "name": "output"}, {"id": "col-json", "name": "is_json", "status": status}]
            return httpx.Response(200, json={"status": True, "result": {"column_config": columns}})
        return response

    with Client(api_key="k", secret_key="s", base_url="https://api.example.com",
                http_client=httpx.Client(transport=httpx.MockTransport(handler))) as client:
        args = build_parser().parse_args(["evals", "run", "--dataset", DATASET_ID, "--eval", "is_json",
                                          "--poll-interval", "0.001", *options])
        args._platform_client_factory = lambda: client
        code = args.handler(args)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("used", ["check_v1", None])
@pytest.mark.parametrize("call", [{}, {"mapping": {"output": "output"}}, {"config": {"params": {"strict": True}}}], ids=str)
def test_an_attached_evaluation_that_uses_another_evaluator_is_not_taken_for_the_one_named(call, used, is_async) -> None:
    """The evaluator "check" was renamed to "check_v1", and another one was made with the name "check"."""
    named = "33333333-3333-3333-3333-333333333333"
    api, calls = _mock_dataset_eval_api(
        existing_evals=[{"id": USER_EVAL_1, "name": "check", "template_id": TEMPLATE_JSON_ID, "column_id": "col-json",
                         "config": {"mapping": {"output": "old-id"}}, **({"eval_template_name": used} if used else {})}],
        templates={"check": named})
    with pytest.raises(EvalRunError) as refused:
        _call(api, is_async, eval_templates="check", wait=False, **call)
    assert str(refused.value) == (
        f"The evaluation 'check' attached to this dataset uses {'the evaluator ' + repr(used) if used else 'another evaluator'}, "
        "not the evaluator named 'check'. Nothing was run or changed. To run the evaluator named 'check', attach it to the "
        "dataset under another name (client.datasets.evals.add) and pass that name. To run the attached evaluation, start it "
        f"by its ID '{USER_EVAL_1}' (client.datasets.evals.run).")
    assert not [path for _, path in calls if path.endswith(("/start_evals_process/", "/add_user_eval/"))
                or "/edit_and_run_user_eval/" in path]


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("templates", [None, {"quality": TEMPLATE_JSON_ID}])
def test_an_attached_evaluation_with_a_name_of_its_own_still_runs(templates, is_async) -> None:
    api, calls = _mock_dataset_eval_api(
        existing_evals=[{"id": USER_EVAL_1, "name": "quality", "template_id": TEMPLATE_JSON_ID, "column_id": "col-json",
                         "eval_template_name": "is_json"}], templates=templates)
    assert _call(api, is_async, eval_templates="quality", wait=False).user_eval_ids == [USER_EVAL_1]


def test_an_attached_evaluation_named_like_its_evaluator_needs_no_lookup() -> None:
    api, calls = _mock_dataset_eval_api(
        existing_evals=[{"id": USER_EVAL_1, "name": "is_json", "template_id": TEMPLATE_JSON_ID, "column_id": "col-json",
                         "eval_template_name": "is_json"}])
    _call(api, False, eval_templates="is_json", wait=False)
    assert not [path for _, path in calls if path.endswith("/eval-templates/list/")]


def _call(api, is_async, **call):
    keys = {"api_key": "k", "secret_key": "s", "base_url": "https://api.example.com"}
    call = {"dataset": DATASET_ID, "poll_interval_s": 0.001, **call}

    async def run_async():
        async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
            return await AsyncClient(**keys, http_client=http).evals.run(**call)

    if is_async:
        return asyncio.run(run_async())
    with httpx.Client(transport=httpx.MockTransport(api)) as http:
        return Client(**keys, http_client=http).evals.run(**call)


def _run_after(listed, table, is_async, rows=None, **call):
    existing = [{"id": USER_EVAL_1, "name": "is_json", "template_id": TEMPLATE_JSON_ID, "column_id": "col-json",
                 "config": {"mapping": {"output": "result-id"}}, "status": "Failed"}]
    api, _ = _mock_dataset_eval_api(existing_evals=existing, stats_sequence=[{"status": status} for status in listed],
                                    rows=rows or [{"row_id": "r", "col-json": {"cell_value": "0.8", "status": "pass"}}])
    states = list(table)

    def handler(request):
        if request.url.path.endswith("/get-dataset-table/") and "column_config_only" in request.url.params:
            state = states.pop(0) if len(states) > 1 else states[0]
            column = {"id": "col-json", "name": "is_json", "status": state}
            return httpx.Response(200, json={"status": True, "result": {"column_config": [column]}})
        return api(request)

    keys = {"api_key": "k", "secret_key": "s", "base_url": "https://api.example.com"}
    call = {"dataset": DATASET_ID, "eval_templates": "is_json", "poll_interval_s": 0.001, **call}

    async def run_async():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await AsyncClient(**keys, http_client=http).evals.run(**call)

    if is_async:
        return asyncio.run(run_async())
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        return Client(**keys, http_client=http).evals.run(**call)


@pytest.mark.parametrize("cell", [{"cell_value": 1, "status": "error"}, {"cell_value": "NaN"}, None])
def test_unscorable_cell_does_not_pass_even_with_zero_threshold(cell):
    handler, _ = _mock_dataset_eval_api(
        stats_sequence=[{"status": "Completed"}],
        rows=[{"row_id": "r", "col-json": cell}],
    )
    with Client(api_key="k", secret_key="s", base_url="https://api.example.com",
                http_client=httpx.Client(transport=httpx.MockTransport(handler))) as client:
        result = client.evals.run(dataset=DATASET_ID, eval_templates="is_json", pass_threshold=0)
    assert (result.rows[0].scores["is_json"], result.rows[0].passed["is_json"]) == (None, None)
    assert (result.status, result.summary.passed, result.summary.failed, result.summary.no_result) == ("failed", 0, 0, 1)


@pytest.mark.parametrize("value, text", [
    ("85", "The result is 85, but evals.run needs a score between 0 and 1"),
    (-1, "The result is -1, but evals.run needs a score between 0 and 1"),
    ("{'score': 7, 'choice': 'good'}", "The result is 7, but evals.run needs a score between 0 and 1"),
    ("excellent", "Unscorable evaluation result"),
])
def test_a_number_that_is_no_score_is_named_in_the_error(value, text):
    handler, _ = _mock_dataset_eval_api(
        stats_sequence=[{"status": "Completed"}], rows=[{"row_id": "r", "col-json": {"cell_value": value}}],
    )
    with Client(api_key="k", secret_key="s", base_url="https://api.example.com",
                http_client=httpx.Client(transport=httpx.MockTransport(handler))) as client:
        result = client.evals.run(dataset=DATASET_ID, eval_templates="is_json")
    assert result.rows[0].errors == {"is_json": text}
    assert result.summary.no_result == 1


def test_no_wait_does_not_fetch_old_scores():
    handler, _ = _mock_dataset_eval_api()
    with Client(api_key="k", secret_key="s", base_url="https://api.example.com",
                http_client=httpx.Client(transport=httpx.MockTransport(handler))) as client:
        result = client.evals.run(dataset=DATASET_ID, eval_templates=["is_json", "is_json"], wait=False)
    assert result.status == "pending"
    assert result.user_eval_ids == [USER_EVAL_1]
    assert result.rows == []


def test_evals_run_resolves_mapping_column_names_for_new_eval() -> None:
    handler, _ = _mock_dataset_eval_api()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        result = client.evals.run(
            dataset=DATASET_ID,
            eval_templates="is_json",
            mapping={"output": "output"},
            wait=False,
        )
    assert result.user_eval_ids == [USER_EVAL_1]


def test_evals_run_updates_existing_eval_when_mapping_changes() -> None:
    existing = [{
        "id": USER_EVAL_1,
        "name": "is_json",
        "template_id": TEMPLATE_JSON_ID,
        "column_id": "col-json",
        "config": {"mapping": {"output": "old-column-id"}},
    }]
    handler, calls = _mock_dataset_eval_api(existing_evals=existing, stats_sequence=[{"status": "Completed"}])
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        result = client.evals.run(
            dataset=DATASET_ID,
            eval_templates="is_json",
            mapping={"output": "output"},
            wait=False,
        )
    assert result.user_eval_ids == [USER_EVAL_1]
    assert ("POST", f"/model-hub/develops/{DATASET_ID}/edit_and_run_user_eval/{USER_EVAL_1}/") in calls
    assert ("POST", f"/model-hub/develops/{DATASET_ID}/add_user_eval/") not in calls


def test_evals_run_rejects_unknown_mapping_column_before_mutation() -> None:
    existing = [{
        "id": USER_EVAL_1,
        "name": "is_json",
        "template_id": TEMPLATE_JSON_ID,
        "column_id": "col-json",
        "config": {"mapping": {"output": "old-column-id"}},
    }]
    handler, calls = _mock_dataset_eval_api(existing_evals=existing)
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(api_key="k", secret_key="s", base_url="https://api.example.com", http_client=http)
        with pytest.raises(EvalRunError, match="was not found"):
            client.evals.run(dataset=DATASET_ID, eval_templates="is_json", mapping={"output": "missing"}, wait=False)
    assert not any("edit_and_run_user_eval" in path or path.endswith("add_user_eval/") for _, path in calls)
