"""The catalog is the source of truth: these tests show what it guarantees (no backend needed)."""

from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from sdkgen import generator as generate  # noqa: E402
from sdkgen.generator import python as pygen  # noqa: E402
from sdkgen.generator import typescript as tsgen  # noqa: E402

CONTRACT = json.loads((ROOT / "sdkgen" / "contracts" / "swagger.json").read_text())
CATALOG = yaml.safe_load((ROOT / "sdkgen" / "catalog" / "operations.yaml").read_text())
# The MCP server and its manifest live in the monorepo (futureagi/mcp_server/catalog); the
# catalog here only records which MCP tool each operation corresponds to. The monorepo's
# E2E CI compares the two.
MCP_IDS = {
    e["id"]
    for e in CATALOG["operations"]
    if e["surfaces"].get("mcp") not in (None, False)
}


def _with(op_id: str, **changes) -> dict:
    catalog = copy.deepcopy(CATALOG)
    next(e for e in catalog["operations"] if e["id"] == op_id).update(changes)
    return catalog


def _fresh_contract() -> dict:
    """The contract as committed. A load adds the definitions it synthesizes to the spec it is
    given, and other tests load CONTRACT itself, so a test that changes a synthesizing fix starts
    from this copy, whatever ran before it."""
    return json.loads((ROOT / "sdkgen" / "contracts" / "swagger.json").read_text())


def test_committed_outputs_are_up_to_date():
    stale = [
        str(p.relative_to(ROOT))
        for p, text in generate.build().items()
        if p.read_text() != text
    ]
    assert not stale, f"run python sdkgen/generate.py: {stale}"
    missing = [str(p.relative_to(ROOT)) for p in generate.scaffolds() if not p.exists()]
    assert not missing, f"run python sdkgen/generate.py to scaffold: {missing}"


def test_scaffolds_are_owned_by_hand():
    """A resource module is created once and never regenerated: spans.py has a hand-written method."""
    scaffolds = generate.scaffolds()
    spans_py = generate.PY_PLATFORM / "resources" / "spans.py"
    spans_ts = generate.TS_PLATFORM / "resources" / "spans.ts"
    assert spans_py in scaffolds and spans_py not in generate.build()
    assert (
        "def ingest" in spans_py.read_text() and "def ingest" not in scaffolds[spans_py]
    )
    assert "ingest(" in spans_ts.read_text() and "ingest(" not in scaffolds[spans_ts]


def test_resources_can_be_swapped_and_extended():
    from fi.platform import Client
    from fi.platform.resources import Datasets
    from fi.platform.resources.base import (
        DatasetsColumnsResource,
        DatasetsResource,
    )

    class Columns(DatasetsColumnsResource):
        def mine(self) -> str:
            return "custom columns"

    class MyDatasets(Datasets):
        _children = {**DatasetsResource._children, "columns": Columns}

        def mine(self) -> str:
            return "custom datasets"

    class Billing:
        def __init__(self, transport) -> None:
            self._t = transport

    class MyClient(Client):
        _resources = {**Client._resources, "datasets": MyDatasets, "billing": Billing}

    client = MyClient(api_key="k", secret_key="s", base_url="http://unused")
    assert (
        client.datasets.mine() == "custom datasets"
        and client.datasets.columns.mine() == "custom columns"
    )
    assert callable(client.datasets.columns.add) and callable(
        client.datasets.rows.add
    )  # generated methods still there
    assert client.billing._t is client._transport
    assert callable(
        client.spans.ingest
    )  # hand-written in fi/platform/resources/spans.py
    assert callable(client.request)


def test_generated_methods_cannot_shadow_the_hand_written_client():
    catalog = copy.deepcopy(CATALOG)
    next(e for e in catalog["operations"] if e["id"] == "datasets.list_names")["id"] = (
        "datasets.request"
    )
    with pytest.raises(generate.CatalogError, match="reserved"):
        pygen.emit_resources(generate.load(CONTRACT, catalog))


def test_typescript_mirrors_the_python_client():
    ops = generate.load(CONTRACT, CATALOG)
    ts = tsgen.emit_resources(ops)
    by_id = {op.id: op for op in ops}
    assert tsgen.ts_method(by_id["datasets.create_from_file"]) == "createFromFile"
    assert tsgen.ts_attr("knowledge_bases") == "knowledgeBases"
    # Same operations, same wire fields, same path params; only the casing differs.
    assert "export class KnowledgeBasesResource extends Resource" in ts
    assert (
        "createFromFile(params: DatasetsCreateFromFileParams, options?: RequestOptions): Promise<models.LocalFileDatasetCreateStartedResult>"
        in ts
    )
    assert (
        "get(datasetId: string, params: DatasetsGetParams = {}, options?: RequestOptions): Promise<models.DatasetTableResult>"
        in ts
    )
    assert (
        "list(params: DatasetsListParams = {}, options?: RequestOptions): Pager<models.DatasetListItem>"
        in ts
    )
    assert (
        "whoami(options?: RequestOptions): Promise<models.UserInfoResponse>" in ts
    )  # no params at all
    assert "files: { file: params.file }" in ts
    index = tsgen.emit_resource_index(ops)
    assert (
        "knowledgeBases: KnowledgeBases" in index
        and "annotationQueues: AnnotationQueues" in index
    )


def test_surfaces_ship_independently():
    from fi.platform import Client

    sdk_ids = {
        e["id"] for e in CATALOG["operations"] if e["surfaces"].get("sdk") is not False
    }
    assert "datasets.columns.add" in sdk_ids - MCP_IDS  # SDK-only
    client = Client(api_key="k", secret_key="s", base_url="http://unused")
    assert callable(client.datasets.columns.add)


def test_mcp_names_keep_existing_tools_or_follow_the_id():
    # The 111 tools of the v1.59.0 release, four of them SQL, plus the 26 tools of the product's
    # `epoch` group and the 13 of its `skills` group from the scoped product sources
    # (x-contract-sources.epoch and .skills), plus 33 simulation environment tools that product
    # dev 1f6d3c3c10b4f54344f0fb4b0e11c41e178b454b exposes over MCP: 183. Product dev
    # 9e6e5a023d9bced461055b846ed15acd15d213a4 added the 26th epoch tool, submit_epoch_attempt.
    # The versioned agent and environment tools then retire 11 legacy simulation tools and
    # name 21 operations the SDK already had: 193. Product 2a48ae5756 adds the 25 remaining
    # versioned agent and environment tools: 218. Product e41b1a417a adds 25 more (environment
    # and scratch design review, build retry, scenario tags, agent connect lookups and agent
    # version code and compatibility reads): 243. Product c919f428c0 adds archive_agent and the
    # three integration source reads (list_integration_connections, list_source_repositories,
    # list_source_branches): 247. Plus 2 RL run tools: 249. Product 4c79cf8240 adds
    # replace_skill_version_labels: 250. The skill release request preview and submit
    # tools: 252. The 27th epoch tool, get_evidence_import_case, makes 253; the other 25 that came
    # with it are in the catalog's mcp_tools_without_entry.
    ops = {o.id: o for o in generate.load(CONTRACT, CATALOG)}
    names = {op_id: ops[op_id].surfaces["mcp"]["name"] for op_id in MCP_IDS}
    assert len(set(names.values())) == len(MCP_IDS)
    sql_names = {name for key, name in names.items() if key.startswith("sql.")}
    assert sql_names == {"run_sql", "get_sql_result", "cancel_sql", "get_sql_catalog"}
    epoch_names = {name for key, name in names.items() if ops[key].surfaces["mcp"]["group"] == "epoch"}
    assert epoch_names == set(CONTRACT["x-contract-sources"]["epoch"]["tools"]) and len(epoch_names) == 27
    assert names["simulation.executions.insights.get"] == "get_debug_failures"
    skill_names = {name for key, name in names.items() if ops[key].surfaces["mcp"]["group"] == "skills"}
    assert skill_names == set(CONTRACT["x-contract-sources"]["skills"]["tools"]) and len(skill_names) == 16
    assert len(names) == 253
    assert names["simulation.jobs.create"] == "create_environment_build"
    assert names["datasets.list"] == "list_datasets"
    assert names["traces.list"] == "search_traces"
    # Without an override the name follows the id.
    catalog = _with(
        "datasets.columns.add",
        surfaces={"sdk": {}, "mcp": {"group": "datasets", "access": "write"}},
    )
    op = next(
        o for o in generate.load(CONTRACT, catalog) if o.id == "datasets.columns.add"
    )
    assert op.surfaces["mcp"]["name"] == "datasets_columns_add"


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"surfaces": {"sdk": {}, "web": {}}}, "unknown surface"),
        ({"surfaces": {"mcp": {"access": "read"}}}, "mcp.group is required"),
        ({"surfaces": {"sdk": {"stability": "alpha"}}}, "stability"),
        ({"surfaces": {"sdk": False, "mcp": False}}, "ships to no surface"),
        ({"surfaces": {"sdk": {}, "mcp": {"group": "d", "access": "read", "not_offered": ["nope"]}}}, "not an optional query or body param"),
        ({"operation": {"method": "GET", "path": "/nope/"}}, "not in the contract"),
        (
            {
                "pagination": {
                    "page_param": "cursor",
                    "size_param": "page_size",
                    "first_page": 1,
                    "items": "datasets",
                    "total_pages": "total_pages",
                }
            },
            "not a query param",
        ),
        (
            {
                "surfaces": {
                    "mcp": {"name": "create_dataset", "group": "d", "access": "read"}
                }
            },
            "already used",
        ),
    ],
)
def test_catalog_mistakes_fail_the_build(changes, message):
    with pytest.raises(generate.CatalogError, match=message):
        generate.load(CONTRACT, _with("datasets.list", **changes))


def test_pagination_needs_first_page_and_items():
    with pytest.raises(generate.CatalogError, match="first_page is required"):
        generate.load(
            CONTRACT,
            _with(
                "datasets.list",
                pagination={
                    "page_param": "page",
                    "size_param": "page_size",
                    "items": "datasets",
                    "total_pages": "total_pages",
                },
            ),
        )


def test_body_params_on_a_paginated_op_fail_the_build():
    # evals.templates.list is a POST with body params; paginating it would drop them silently.
    catalog = _with(
        "evals.templates.list",
        pagination={
            "page_param": "page",
            "size_param": "page_size",
            "first_page": 1,
            "items": "items",
            "total_items": "total",
        },
    )
    with pytest.raises(generate.CatalogError, match="sends no body"):
        generate.load(CONTRACT, catalog)


def test_sdk_only_parity_ops_do_not_reach_mcp():
    """The hand-written modules' operations ship to the SDK only; none of them is an MCP tool."""
    for op_id in (
        "prompts.commit",
        "file_knowledge_bases.create",
        "knowledge_bases.create",
        "annotation_queues.create",
        "scores.create",
        "datasets.create_from_file",
    ):
        assert op_id not in MCP_IDS
    from fi.platform import Client

    client = Client(api_key="k", secret_key="s", base_url="http://unused")
    assert callable(client.prompts.labels.assign) and callable(
        client.file_knowledge_bases.files.delete
    )


def test_request_fixes_replace_what_the_contract_gets_wrong():
    ops = {o.id: o for o in generate.load(CONTRACT, CATALOG)}
    # body: drf-yasg documented the response serializer as the request; the fix names the real fields.
    commit = ops["prompts.commit"]
    assert [(p.name, p.required) for p in commit.params if p.location == "body"][
        :2
    ] == [("version_name", True), ("message", False)]
    assert commit.returns is None  # untyped: the server answers with a message string
    # body_required: a view that needs fields on a PATCH (the generator makes PATCH bodies partial).
    assert {
        p.name
        for p in ops["evals.tasks.update"].params
        if p.location == "body" and p.required
    } == {"eval_task_id", "edit_type"}
    # query: a filter the contract leaves out.
    assert "template_id" in {
        p.name for p in ops["prompts.history"].params if p.location == "query"
    }
    # query `as`: a query `id` beside the path `id` keeps its wire name and contract schema
    # under another argument name.
    impact = {
        p.name: p
        for p in ops["simulation.environments.design_review.impact"].params
        if p.location == "query"
    }
    assert impact["id"].arg_name == "item_id" and impact["id"].required
    assert impact["id"].schema.get("maxLength") == 255
    # `as`: the wire field is `file`, the Python argument is `files`.
    upload = next(
        p for p in ops["file_knowledge_bases.create"].params if p.name == "file"
    )
    assert upload.arg_name == "files" and ops["file_knowledge_bases.create"].multipart
    # body_fields: one field patched, the rest of the contract's body kept.
    score = {p.name: p for p in ops["scores.create"].params if p.location == "body"}
    assert (
        score["value"].schema.get("x-json-value")
        and score["value"].required
        and {"source_type", "label_id", "notes"} <= set(score)
    )
    # returns: a definition of the contract, or an object synthesized from the catalog's fields.
    assert ops["dashboards.create"].returns == {"$ref": "#/definitions/DashboardDetail"}
    assert ops["prompts.run"].returns == {"$ref": "#/definitions/PromptsRunResult"}
    assert set(CONTRACT["definitions"]["PromptsRunResult"]["properties"]) == {
        "template_id",
        "prompt_config",
        "variable_names",
        "evaluation_configs",
        "placeholders",
    }
    # returns {field: Definition}: the synthesized response nests the contract's own model, and
    # `definitions` declares the member object the contract has no definition for.
    assert ops["evals.groups.get"].returns == {"$ref": "#/definitions/EvalsGroupsGetResult"}
    detail = CONTRACT["definitions"]["EvalsGroupsGetResult"]["properties"]
    assert detail["eval_group"] == {"$ref": "#/definitions/EvalGroup"}
    assert detail["members"] == {"type": "array", "items": {"$ref": "#/definitions/EvalGroupMember"}}
    assert set(detail) == {"eval_group", "members", "required_keys", "models", "function_params_requirements"}
    member = CONTRACT["definitions"]["EvalGroupMember"]
    assert member["x-contract-fix"] == "evals.groups.get"
    assert member["properties"]["name"] == {"type": "string"}
    assert set(member["properties"]) == {
        "eval_template_id",
        "name",
        "description",
        "added_on",
        "added_by",
        "tags",
        "required_keys",
        "optional_keys",
        "models",
    }


def test_a_synthesized_response_can_nest_contract_and_declared_definitions():
    fix = {
        "returns": {"group": "EvalGroup", "groups": "EvalGroup[]", "n": "integer", "rows": "CatalogOnlyMember[]"},
        "definitions": {"CatalogOnlyMember": {"label": "string", "group": "EvalGroup"}},
        "note": "n",
    }
    contract = _fresh_contract()
    ops = {o.id: o for o in generate.load(contract, _with("evals.groups.get", contract_fix=fix))}
    assert ops["evals.groups.get"].returns == {"$ref": "#/definitions/EvalsGroupsGetResult"}
    props = contract["definitions"]["EvalsGroupsGetResult"]["properties"]
    assert props["group"] == {"$ref": "#/definitions/EvalGroup"}
    assert props["groups"] == {"type": "array", "items": {"$ref": "#/definitions/EvalGroup"}}
    assert props["n"] == {"type": "integer"}
    assert props["rows"] == {"type": "array", "items": {"$ref": "#/definitions/CatalogOnlyMember"}}
    assert contract["definitions"]["CatalogOnlyMember"]["properties"] == {
        "label": {"type": "string"},
        "group": {"$ref": "#/definitions/EvalGroup"},
    }
    # Loading the same catalog into the same contract again finds identical definitions.
    generate.load(contract, _with("evals.groups.get", contract_fix=fix))


@pytest.mark.parametrize(
    "fix, message",
    [
        ({"returns": {"x": "NopeDefinition"}, "note": "n"}, "not one of"),
        # Another operation's synthesized result is not a contract definition: prompts.run comes
        # earlier in the catalog, so PromptsRunResult is in the spec when evals.groups.get loads.
        ({"returns": {"x": "PromptsRunResult"}, "note": "n"}, "not one of"),
        ({"returns": {"x": "PromptsRunResult[]"}, "note": "n"}, "not one of"),
        (
            {"returns": {"x": "PromptsRunResult"}, "definitions": {"PromptsRunResult": {"a": "string"}}, "note": "n"},
            "definitions would generate PromptsRunResult, which the contract already defines differently",
        ),
        (
            {"returns": {"x": "EvalGroup"}, "definitions": {"EvalGroup": {"name": "string"}}, "note": "n"},
            "definitions.EvalGroup is stale",
        ),
        (
            {"returns": {"x": "string"}, "definitions": {"CatalogOnlyMember": {"name": "string"}}, "note": "n"},
            "not used by contract_fix.returns",
        ),
        (
            {"returns": "DashboardDetail", "definitions": {"CatalogOnlyMember": {"name": "string"}}, "note": "n"},
            "definitions needs",
        ),
        (
            {"returns": {"x": "CatalogOnlyMember"}, "definitions": {"CatalogOnlyMember": {"x": "NopeDefinition"}}, "note": "n"},
            "not one of",
        ),
        # A declared name may not shadow a primitive type or be an invalid identifier.
        (
            {"returns": {"x": "string"}, "definitions": {"string": {"name": "string"}}, "note": "n"},
            "must be a CamelCase identifier",
        ),
        (
            {"returns": {"x": "Eval-Member"}, "definitions": {"Eval-Member": {"name": "string"}}, "note": "n"},
            "must be a CamelCase identifier",
        ),
    ],
)
def test_a_synthesized_response_rejects_names_it_may_not_use(fix, message):
    with pytest.raises(generate.CatalogError, match=message):
        generate.load(_fresh_contract(), _with("evals.groups.get", contract_fix=fix))


def test_patch_bodies_are_partial_unless_the_catalog_says_otherwise():
    """[P2, review 2] The contract marks the create serializer's fields required on PATCH too;
    the backend accepts any subset. A description-only dashboard update must type-check."""
    ops = {o.id: o for o in generate.load(CONTRACT, CATALOG)}
    assert CONTRACT["definitions"]["DashboardCreateUpdate"]["required"] == ["name"]
    assert not any(
        p.required for p in ops["dashboards.update"].params if p.location == "body"
    )
    assert not any(
        p.required
        for p in ops["annotation_queues.update"].params
        if p.location == "body"
    )
    assert any(
        p.required for p in ops["dashboards.create"].params if p.location == "body"
    )  # a POST keeps them
    import inspect

    from fi.platform.resources.base import DashboardsResource

    assert (
        inspect.signature(DashboardsResource.update).parameters["name"].default
        is not inspect.Parameter.empty
    )


def test_json_value_inputs_accept_any_json_in_both_languages():
    """[P2, review 2] `x-json-value` fields (and the patched score value) take a string or a
    number as much as an object: `Any` in Python, the recursive `JsonValue` in TypeScript."""
    text = pygen.emit_resources(generate.load(CONTRACT, CATALOG))
    assert "is_run: Any | None | NotGiven = NOT_GIVEN" in text
    assert "value: Any," in text  # scores.create: required, any JSON
    ts = tsgen.emit_resources(generate.load(CONTRACT, CATALOG))
    assert "is_run?: JsonValue | null;" in ts and "  value: JsonValue;" in ts
    assert "import type { FileInput, JsonValue, RequestOptions, Transport }" in ts


def test_a_field_added_to_a_selected_request_schema_reaches_the_generated_signature():
    """The generation objective: the selected surface follows the contract. A field the backend
    adds to a selected operation's request appears in the SDK without a catalog change."""
    contract = copy.deepcopy(CONTRACT)
    contract["definitions"]["DashboardCreateUpdate"]["properties"]["color"] = {
        "type": "string"
    }
    ops = {o.id: o for o in generate.load(contract, CATALOG)}
    assert "color" in {p.name for p in ops["dashboards.create"].params} and "color" in {
        p.name for p in ops["dashboards.update"].params
    }
    assert "color: str | None | NotGiven = NOT_GIVEN" in pygen.emit_resources(
        list(ops.values())
    )
    assert "color?: string | null;" in tsgen.emit_resources(list(ops.values()))
    # The same for a response: a new field appears on the model.
    contract["definitions"]["DashboardDetail"]["properties"]["color"] = {
        "type": "string"
    }
    assert "    color: Optional[str] = Field(default=None)" in pygen.emit_models(
        contract, list(generate.load(contract, CATALOG).__iter__())
    )


def test_an_operation_the_catalog_does_not_select_stays_out_of_the_sdk():
    """The allowlist is deliberate: a backend route without a catalog entry gets no method, and
    nothing counts that as missing coverage."""
    assert (
        "/model-hub/kb/supported_embedding_models/" not in CONTRACT["paths"]
    )  # not even in the slice
    ops = generate.load(CONTRACT, CATALOG)
    assert not any("supported_embedding_models" in op.path for op in ops)
    from fi.platform.resources.base import KnowledgeBasesResource

    assert not hasattr(KnowledgeBasesResource, "supported_embedding_models")
    assert {"create", "get", "list", "update", "delete"} <= {
        name for name in dir(KnowledgeBasesResource) if not name.startswith("_")
    }


@pytest.mark.parametrize(
    "op_id, fix, message",
    [
        (
            "annotation_queues.update",
            {"body_required": [], "note": "n"},
            "body_required is stale",
        ),
        (
            "prompts.history",
            {"query": {"template_id": "string", "page": "integer"}, "note": "n"},
            "query.page is stale",
        ),
        (
            "dashboards.get",
            {"returns": "DashboardDetail", "note": "n"},
            "returns is stale",
        ),
        (
            "dashboards.create",
            {"body": {"name": "string", "description": "string"}, "note": "n"},
            "body is stale",
        ),
        (
            "dashboards.create",
            {
                "body": {"name": "string"},
                "body_fields": {"name": "string"},
                "note": "n",
            },
            "use body_fields alone",
        ),
        ("dashboards.create", {"returns": "Nope", "note": "n"}, "not a definition"),
        (
            "dashboards.create",
            {"returns": "DashboardDetail", "untyped": True, "note": "n"},
            "contradict",
        ),
        (
            "annotation_queues.get",
            {"optional_in_response": ["label_ids"], "note": "n"},
            "annotation_queues.create: .* already made optional by annotation_queues.get",
        ),
        (
            "annotation_queues.get",
            {"optional_in_response": ["description"], "note": "n"},
            "optional_in_response.description is stale",
        ),
    ],
)
def test_a_contract_fix_the_contract_no_longer_needs_fails_the_build(
    op_id, fix, message
):
    """Each fix is a backend bug with a note; once the backend fixes it, the fix must go."""
    with pytest.raises(generate.CatalogError, match=message):
        generate.load(_fresh_contract(), _with(op_id, contract_fix=fix))
    # `body_fields` too: the score value patch is stale once the contract marks the field itself.
    contract = _fresh_contract()
    contract["definitions"]["CreateScore"]["properties"]["value"]["x-json-value"] = True
    with pytest.raises(generate.CatalogError, match="body_fields.value is stale"):
        generate.load(contract, CATALOG)


def test_models_list_their_required_fields_for_strict_mode():
    from fi.platform import models

    assert "organization" in models.KnowledgeBaseItem.__required__
    assert (
        "label_ids" not in models.AnnotationQueue.__required__
        and "name" in models.AnnotationQueue.__required__
    )  # optional_in_response
    assert (
        models.PromptsRunResult.__required__ == frozenset()
    )  # synthesized from the catalog: nothing is promised
    assert models.DashboardDetail.__required__ == frozenset({"name"})


@pytest.mark.parametrize(
    "fix, message",
    [
        ({"body": {"x": "blob"}, "note": "n"}, "not one of"),
        ({"body_required": ["nope"], "note": "n"}, "unknown body fields"),
        ({"body": {"upload": "file"}, "note": "n"}, "need `operation.multipart: true`"),
    ],
)
def test_request_fix_mistakes_fail_the_build(fix, message):
    with pytest.raises(generate.CatalogError, match=message):
        generate.load(CONTRACT, _with("datasets.create", contract_fix=fix))


def test_multipart_needs_a_method_that_sends_a_body():
    catalog = _with(
        "datasets.list_names",
        operation={
            "method": "GET",
            "path": "/model-hub/develops/get-datasets-names/",
            "multipart": True,
        },
    )
    with pytest.raises(generate.CatalogError, match="multipart is only meaningful"):
        generate.load(CONTRACT, catalog)


def test_a_form_data_contract_becomes_multipart_body_params():
    """drf-yasg writes a real multipart view as formData params: form fields and files are
    body params, and the file field still needs `operation.multipart: true`."""
    ops = {o.id: o for o in generate.load(CONTRACT, CATALOG)}
    secret = {p.name: p for p in ops["simulation.jobs.upload_secret_file"].params}
    assert secret["file"].location == "body" and secret["file"].schema["type"] == "file"
    assert secret["environment_name"].location == "body" and secret["environment_name"].required
    # body_fields: the contract declares one file and one path; the server reads lists.
    sources = {p.name: p for p in ops["simulation.jobs.upload_sources"].params}
    assert sources["files"].schema == {"type": "array", "items": {"type": "file"}}
    assert sources["paths"].schema == {"type": "array", "items": {"type": "string"}}
    catalog = _with(
        "simulation.jobs.upload_secret_file",
        operation={"method": "POST", "path": "/simulate/api/harness-jobs/secret-files/"},
    )
    with pytest.raises(generate.CatalogError, match="need `operation.multipart: true`"):
        generate.load(CONTRACT, catalog)


def test_a_required_nullable_input_must_be_passed_and_may_be_null():
    ops = {o.id: o for o in generate.load(CONTRACT, CATALOG)}
    op = ops["simulation.environments.versions.set_default"]
    args, _ = pygen._signature(op)
    assert "expected_default_id: str | None" in args  # required: no default
    iface, _ = tsgen._params_interface(op)
    assert "  expected_default_id: string | null;\n" in iface


def test_a_repeated_key_query_array_takes_one_item_or_a_list():
    """A query array with collectionFormat multi (?agent_type=voice&agent_type=text) takes one item
    or a list in both SDKs; a query array without it keeps its list type."""
    ops = {o.id: o for o in generate.load(CONTRACT, CATALOG)}
    args, _ = pygen._signature(ops["agents.list"])
    assert "agent_type: Literal['voice', 'text'] | list[Literal['voice', 'text']] | None | NotGiven = NOT_GIVEN" in args
    iface, _ = tsgen._params_interface(ops["agents.list"])
    assert '  agent_type?: "voice" | "text" | Array<"voice" | "text"> | null;\n' in iface
    readiness = ops["simulation.environments.readiness.get"]
    assert "collectionFormat" not in next(p for p in readiness.params if p.name == "keys").schema
    args, _ = pygen._signature(readiness)
    assert "keys: list[str] | None | NotGiven = NOT_GIVEN" in args
    iface, _ = tsgen._params_interface(readiness)
    assert "  keys?: Array<string> | null;\n" in iface


def test_a_202_response_is_typed_and_released_untyped_methods_stay_untyped():
    """202 Accepted carries a schema like 200/201 (Jaya, #104); scenarios.create shipped in 0.7.0
    as a dict, so it stays untyped until a release may break."""
    ops = {o.id: o for o in generate.load(CONTRACT, CATALOG)}
    assert pygen._return_annotation(ops["simulation.environments.run"], is_async=False)[0] == "models.HarnessRunCreateResponse"
    assert pygen._return_annotation(ops["simulation.executions.insights.start"], is_async=False)[0] == "models.TestExecutionDebugAnalysisResponse"
    assert ops["simulation.scenarios.create"].returns is None


def test_a_declared_idempotency_header_stays_one_optional_argument():
    contract = copy.deepcopy(CONTRACT)
    header = {"name": "Idempotency-Key", "in": "header", "type": "string", "required": True}
    for path in ("/simulate/api/harness-environments/{id}/run/", "/simulate/api/harness-jobs/"):
        parameters = contract["paths"][path]["post"].setdefault("parameters", [])
        parameters[:] = [p for p in parameters if p.get("in") != "header"] + [dict(header)]
    ops = {o.id: o for o in generate.load(contract, CATALOG)}
    selected = [ops["simulation.environments.run"], ops["simulation.jobs.create"]]
    for op in selected:
        assert not op.params_in("header"), op.id
    python = pygen.emit_resources(selected)
    typescript = tsgen.emit_resources(selected)
    for name in ("run", "create"):
        signature = re.search(rf"    def {name}\(self, [^\n]*", python).group(0)
        assert signature.count("idempotency_key") == 1
        assert "idempotency_key: str | None = None" in signature
    assert "required=('Idempotency-Key',)" not in python
    assert python.count("options = with_idempotency_key(options, idempotency_key)") == 4
    assert "idempotency_key:" not in typescript and "idempotency_key?:" not in typescript
    assert typescript.count("idempotencyKey?: string;") == 2
    assert typescript.count("withIdempotencyKey(") == 2
    catalog = _with("simulation.jobs.create", surfaces={"sdk": {}, "mcp": False})
    without_flag = {o.id: o for o in generate.load(contract, catalog)}
    assert [p.name for p in without_flag["simulation.jobs.create"].params_in("header")] == ["Idempotency-Key"]


def test_persona_update_takes_lists_like_persona_create():
    ops = {o.id: o for o in generate.load(CONTRACT, CATALOG)}
    update = {p.name: p.schema for p in ops["simulation.personas.update"].params if p.location == "body"}
    create = {p.name: p.schema for p in ops["simulation.personas.create"].params if p.location == "body"}
    for name in ("gender", "age_group", "location", "personality", "accent", "keywords"):
        assert update[name] == {"type": "array", "items": {"type": "string"}}, name
        assert create[name]["type"] == "array", name


def test_strict_mode_does_not_require_nested_objects():
    from fi.platform import models

    required = models.TestExecutionDebugAnalysisResponse.__required__
    assert "status" in required and not {"report", "summary"} & required
    assert "created_by" not in models.HarnessVersion.__required__


def test_docs_reference_covers_every_sdk_operation_once():
    """The docs site's SDK reference (docs/sdk-reference) is generated from the same catalog."""
    from sdkgen.generator import docs as docsgen

    spec, ops, _ = generate.load_ops()
    pages = docsgen.emit_pages(spec, ops)
    headings = [
        line
        for text in pages.values()
        for line in text.splitlines()
        if line.startswith("### ")
    ]
    for op in ops:
        if "sdk" in op.surfaces:
            assert headings.count(f"### {op.id}") == 1, op.id

    def hrefs(items):
        for item in items:
            if "href" in item:
                yield item["href"]
            yield from hrefs(item.get("items", []))

    nav = set(hrefs(json.loads(pages["navigation.json"])["items"]))
    for name in pages:
        if name.endswith(".mdx"):
            href = (
                docsgen.SITE_PATH
                if name == "index.mdx"
                else f"{docsgen.SITE_PATH}/{name[:-4]}"
            )
            assert href in nav, name
            nav.discard(href)
    assert not nav, f"navigation lists pages that do not exist: {nav}"
    for name, text in pages.items():
        if name.endswith(".mdx"):
            assert text.startswith("---\ntitle: ") and "\ndescription: " in text, name
            # Every model link points at a heading or a row anchor on one of the pages.
            for page, anchor in set(
                re.findall(
                    r"\]\((?:"
                    + re.escape(docsgen.SITE_PATH)
                    + r"/([a-z-]+))?#([a-z0-9_-]+)\)",
                    text,
                )
            ):
                page_text = pages[f"{page}.mdx"] if page else text
                anchors = {
                    docsgen.slug(line.lstrip("#").strip())
                    for line in page_text.splitlines()
                    if line.startswith("#")
                } | set(re.findall(r'<span id="([a-z0-9_-]+)">', page_text))
                assert anchor in anchors, (name, page, anchor)


def test_docs_reference_uses_the_curated_examples_that_work_as_written():
    """The queue and experiment examples must not be the empty lists the server rejects."""
    from sdkgen.generator import docs as docsgen

    spec, ops, _ = generate.load_ops()
    pages = docsgen.emit_pages(spec, ops)
    queues, experiments = pages["annotation-queues.mdx"], pages["experiments.mdx"]
    assert "label_ids=[]" not in queues and "label_ids: []" not in queues
    assert "client.annotations.labels.create(" in queues
    assert 'settings={"no_of_stars": 5}' in queues
    assert '"source_type": "trace", "source_id": "your-trace-id"' in queues
    assert "prompt_config=[]" not in experiments and "user_eval_metrics=[]" not in experiments
    for field in ('"prompt_version"', '"template_id"', '"config": {"mapping"'):
        assert field in experiments
    assert "Both `prompt_config` and `user_eval_metrics` must be non-empty." in experiments
    for op_id, curated in docsgen.CURATED_EXAMPLES.items():
        page = next(text for text in pages.values() if f"### {op_id}\n" in text)
        assert curated["python"] in page and curated["typescript"] in page, op_id


def test_docs_curated_example_for_an_unknown_operation_is_refused(monkeypatch):
    from sdkgen.generator import docs as docsgen

    spec, ops, _ = generate.load_ops()
    monkeypatch.setitem(
        docsgen.CURATED_EXAMPLES, "datasets.frobnicate", {"python": "x", "typescript": "x"}
    )
    with pytest.raises(ValueError, match="datasets.frobnicate"):
        docsgen.emit_pages(spec, ops)


def test_additional_properties_only_models_emit_typed_maps():
    """An additionalProperties-only definition emits a typed RootModel/Record instead of an empty model."""
    from fi.platform.models import HarnessSecretCompareResponse

    from sdkgen.generator import catalog
    from sdkgen.generator import python as pygen
    from sdkgen.generator import typescript as tsgen

    spec, ops, _ = generate.load_ops()
    py_models = pygen.emit_models(spec, ops)
    ts_models = tsgen.emit_models(spec, ops)

    assert "class HarnessSecretCompareResponse(RootModel[Dict[str, str]]):\n" in py_models
    assert "HarnessSecretCompareResponse.model_rebuild()" in py_models
    assert "'HarnessSecretCompareResponse'," in py_models

    parsed = HarnessSecretCompareResponse.model_validate({"API_KEY": "new"})
    assert parsed.model_dump() == {"API_KEY": "new"}
    assert parsed["API_KEY"] == "new"
    assert parsed.get("API_KEY") == "new"
    assert "API_KEY" in parsed
    assert len(parsed) == 1

    assert "export type HarnessSecretCompareResponse = Record<string, string>;\n" in ts_models
    assert "export interface HarnessSecretCompareResponse" not in ts_models

    synthetic_spec = {
        "definitions": {
            "Item": {"type": "object", "properties": {"id": {"type": "string"}}},
            "ItemMap": {"type": "object", "additionalProperties": {"$ref": "#/definitions/Item"}},
            "CountMap": {"type": "object", "additionalProperties": {"type": "integer"}},
        }
    }
    synthetic_ops = [
        catalog.Op(
            id="demo.items",
            method="GET",
            path="/demo/items/",
            operation_id="demo_items",
            description="Items map",
            params=[],
            returns={"$ref": "#/definitions/ItemMap"},
            unwrap=None,
            pagination=None,
            surfaces={"sdk": {"stability": "stable"}},
        ),
        catalog.Op(
            id="demo.counts",
            method="GET",
            path="/demo/counts/",
            operation_id="demo_counts",
            description="Counts map",
            params=[],
            returns={"$ref": "#/definitions/CountMap"},
            unwrap=None,
            pagination=None,
            surfaces={"sdk": {"stability": "stable"}},
        ),
    ]
    syn_py = pygen.emit_models(synthetic_spec, synthetic_ops)
    syn_ts = tsgen.emit_models(synthetic_spec, synthetic_ops)

    assert "class ItemMap(RootModel[Dict[str, Item]]):\n" in syn_py
    assert "class CountMap(RootModel[Dict[str, int]]):\n" in syn_py
    assert "ItemMap.model_rebuild()" in syn_py
    assert "CountMap.model_rebuild()" in syn_py

    assert "export type ItemMap = Record<string, Item>;\n" in syn_ts
    assert "export type CountMap = Record<string, number>;\n" in syn_ts
