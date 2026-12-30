"""Unit tests for Python client.evals.run (sync & async) and CLI `futureagi evals run`."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List

import httpx
import pytest
from fi._cli import build_parser
from fi.platform import AsyncClient, Client, EvalRunError, EvalRunResult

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
            tid = TEMPLATE_JSON_ID if search == "is_json" else TEMPLATE_REL_ID
            return ok({"items": [{"name": search, "id": tid, "owner": "system"}]})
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
            assert request.url.params.get("cursor") == ("page2" if index else None)
            pages = rows if rows is not None else [
                {"row_id": "row-1", "col-json": {"cell_value": "Passed", "status": "pass"},
                 "col-rel": {"cell_value": "0.9", "status": "pass"}},
                {"row_id": "row-2", "col-json": {"cell_value": "Failed", "status": "pass"},
                 "col-rel": {"cell_value": "{'score': 0.85, 'choice': 'ok'}", "status": "pass"}},
            ]
            return ok({"metadata": {"is_exact": True, "total_rows": len(pages),
                                    "has_more": index + 1 < len(pages), "next_cursor": "page2", "next_page_index": 1},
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
    (("output", "reference"), {}, {"mapping": {"output": "output-id"}, "params": {"reference": "x"}}, None),
    (("output", "reference"), {}, {"mapping": WITH_REFERENCE}, None),
])
def test_a_default_counts_without_a_word_when_it_was_chosen_or_no_column_has_its_name(recwarn, columns, call, attached, sent) -> None:
    assert _CodeEvalServer(TEXT_DEFAULT, columns=columns, attached=attached).run(**call) == sent
    assert not recwarn.list


def test_a_default_that_an_attached_evaluation_uses_is_named_and_not_changed() -> None:
    server = _CodeEvalServer(TEXT_DEFAULT, columns=("output", "reference"), attached={"mapping": {"output": "output-id"}})
    with pytest.warns(UserWarning, match="so the default is used. Add it to mapping"):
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
    assert not recwarn.list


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
    assert _CodeEvalServer(POSITIONAL, attached=attached).run(is_async, config={"config": {"code": BOTH}}) == attached
    # Its inputs are the ones that need a value.
    code = "def evaluate(output, gold):\n    return output == gold\n"
    server = _CodeEvalServer(POSITIONAL, attached=attached)
    with pytest.raises(EvalRunError, match="'gold'"):
        server.run(is_async, config={"config": {"code": code}})
    assert server.changes == []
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

    assert run(code) == {"mapping": {"output": "output-id", "gold": "gold-id"}, "params": {"limit": 3}}
    # A value of this call is sent as it is.
    assert run(code, params={"strict": False}) == {
        "mapping": {"output": "output-id", "gold": "gold-id"}, "params": {"limit": 3, "strict": False}}
    # These take every name, or may do so: nothing is left out.
    for other in (BOTH, "def evaluate(*args, **kwargs):\n    return 1.0\n", "evaluate = lambda output, expected: 1.0\n"):
        assert run(other) in (attached, None)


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
    with pytest.warns(UserWarning, match="runs without the row. The code reads row_context.*full_row") as caught:
        assert _CodeEvalServer(code, columns=("q", "a")).run() == {"mapping": {}}
    assert len(caught) == 1
    with pytest.raises(EvalRunError, match="pass config=.*full_row"):
        _CodeEvalServer(code.replace("bool(", "output or bool("), columns=("q", "a")).run()
    assert _CodeEvalServer(code, columns=("q", "a")).run(config=WHOLE_ROW) == {**WHOLE_ROW, "mapping": {}}


def test_the_inputs_are_those_of_the_version_that_runs() -> None:
    versions = [
        {"id": "v1", "version_number": 1, "is_default": True, "config_snapshot": {"code": OPTIONAL, "language": "python"}},
        {"id": "v2", "version_number": 2, "is_default": False, "config_snapshot": {"code": POSITIONAL}},
    ]
    server = _CodeEvalServer(POSITIONAL, template={"version_count": 2}, versions=versions)
    assert server.run(mapping={"output": "output"}) == {"mapping": {"output": "output-id"}}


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
    assert len([p for _, p in calls if p.endswith("get-dataset-table/")]) == 1


@pytest.mark.parametrize("cell", [{"cell_value": 1, "status": "error"}, {"cell_value": "NaN"}, None])
def test_unscorable_cell_fails_even_with_zero_threshold(cell):
    handler, _ = _mock_dataset_eval_api(
        stats_sequence=[{"status": "Completed"}],
        rows=[{"row_id": "r", "col-json": cell}],
    )
    with Client(api_key="k", secret_key="s", base_url="https://api.example.com",
                http_client=httpx.Client(transport=httpx.MockTransport(handler))) as client:
        result = client.evals.run(dataset=DATASET_ID, eval_templates="is_json", pass_threshold=0)
    assert result.rows[0].scores["is_json"] is None
    assert result.summary.failed == 1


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
