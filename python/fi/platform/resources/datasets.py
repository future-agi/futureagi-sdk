"""Hand-written additions to `client.datasets`.

Exposes typed column-run sources and native methods for every dataset run option:
experiments, prompt columns, selected-row prompt/eval runs, evaluation runs,
API/webhook columns, vector DB retrieval columns, classification, conditional,
JSON extraction, entity extraction, custom code execution, expression columns,
column reruns, optimization, and column/execution polling.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
    cast,
)
from urllib.parse import quote

from ...utils._lists import as_list, one_list
from ...utils._result_cells import is_result_column, stored_result
from .. import _operations as _ops
from .. import models
from .._errors import ResponseValidationError
from .._transport import RequestOptions, _parse
from .base import (
    AsyncDatasetsPromptsResource,
    AsyncDatasetsResource,
    DatasetsPromptsResource,
    DatasetsResource,
)
from .experiments import (
    AsyncExperimentRun,
    AsyncExperiments,
    ExperimentEvalInput,
    ExperimentRun,
    Experiments,
    ExperimentSource,
    ExperimentType,
)

COLUMN_TERMINAL = frozenset(
    {
        "completed",
        "complete",
        "success",
        "succeeded",
        "failed",
        "error",
        "stopped",
        "cancelled",
        "canceled",
        "partial",
    }
)

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

_VALID_RERUN_OPERATIONS = frozenset(
    {
        "classify",
        "extract_entities",
        "extract_json",
        "execute_code",
        "conditional",
        "vector_db",
        "api_call",
    }
)

_VALID_RERUN_SCOPES = frozenset({"all", "changed", "failed"})

_SOURCE_TO_RERUN_OP = {
    "classify": "classify",
    "classification": "classify",
    "extract_entities": "extract_entities",
    "extracted_entities": "extract_entities",
    "entity_extraction": "extract_entities",
    "extract_json": "extract_json",
    "extracted_json": "extract_json",
    "json_extraction": "extract_json",
    "execute_code": "execute_code",
    "python_code": "execute_code",
    "code": "execute_code",
    "conditional": "conditional",
    "vector_db": "vector_db",
    "vectordb": "vector_db",
    "retrieval": "vector_db",
    "api_call": "api_call",
    "api": "api_call",
}


def _normalize_api_kv(raw: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if not isinstance(raw, Mapping):
        return out
    for key, val in raw.items():
        if isinstance(val, Mapping) and "type" in val and "value" in val:
            out[str(key)] = dict(val)
        else:
            out[str(key)] = {
                "type": "PlainText",
                "value": val if isinstance(val, str) else ("" if val is None else str(val)),
            }
    return out


def _coerce_optional_str(primary: Optional[str], fallback: Optional[str]) -> Optional[str]:
    for cand in (primary, fallback):
        if cand is not None and str(cand) != "":
            return str(cand)
    return None


@dataclass(frozen=True)
class ApiSource:
    """Typed source for adding an API / webhook column run to a dataset."""

    column_name: str
    url: str
    method: str = "POST"
    headers: Mapping[str, Any] = field(default_factory=dict)
    body: Optional[Union[Dict[str, Any], str]] = None
    output_path: Optional[str] = None
    timeout_seconds: Optional[float] = None
    output_type: str = "string"
    params: Mapping[str, Any] = field(default_factory=dict)
    concurrency: int = 5
    secret_id: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        config: Dict[str, Any] = {
            "url": self.url,
            "method": self.method.upper(),
            "output_type": self.output_type,
            "params": _normalize_api_kv(self.params),
            "headers": _normalize_api_kv(self.headers),
            "body": (
                dict(self.body)
                if isinstance(self.body, Mapping)
                else (self.body if self.body is not None else {})
            ),
        }
        if self.output_path is not None:
            config["output_path"] = self.output_path
        if self.timeout_seconds is not None:
            config["timeout_seconds"] = self.timeout_seconds
        if self.secret_id is not None:
            config["secret_id"] = self.secret_id
        return {
            "column_name": self.column_name,
            "config": config,
            "concurrency": int(self.concurrency),
        }


@dataclass(frozen=True)
class VectorDBSource:
    """Typed source for adding a Vector DB retrieval column run to a dataset."""

    column_name: Optional[str] = None
    vector_db_id: Optional[str] = None
    query_column: Optional[str] = None
    top_k: int = 5
    filters: Optional[Dict[str, Any]] = None
    column_id: Optional[str] = None
    sub_type: Optional[str] = None
    api_key: str = ""
    new_column_name: Optional[str] = None
    collection_name: Optional[str] = None
    url: Optional[str] = None
    search_type: Optional[str] = None
    key: Optional[str] = None
    limit: Optional[int] = None
    index_name: Optional[str] = None
    namespace: Optional[str] = None
    embedding_config: Optional[Dict[str, Any]] = None
    concurrency: int = 5
    query_key: Optional[str] = None
    vector_length: Optional[int] = None

    def to_payload(self) -> Dict[str, Any]:
        resolved_col = _coerce_optional_str(self.column_id, self.query_column)
        resolved_sub_type = _coerce_optional_str(self.sub_type, self.vector_db_id)
        if not resolved_col:
            raise ValueError("VectorDBSource requires column_id (or query_column)")
        if not resolved_sub_type:
            raise ValueError("VectorDBSource requires sub_type (or vector_db_id)")
        payload: Dict[str, Any] = {
            "column_id": resolved_col,
            "sub_type": resolved_sub_type,
            "api_key": self.api_key,
            "concurrency": int(self.concurrency),
        }
        resolved_name = _coerce_optional_str(self.new_column_name, self.column_name)
        if resolved_name is not None:
            payload["new_column_name"] = resolved_name
        if self.top_k is not None:
            payload["top_k"] = int(self.top_k)
        for attr in (
            "collection_name",
            "url",
            "search_type",
            "key",
            "limit",
            "index_name",
            "namespace",
            "query_key",
            "vector_length",
        ):
            val = getattr(self, attr)
            if val is not None:
                payload[attr] = val
        if self.embedding_config is not None:
            payload["embedding_config"] = dict(self.embedding_config)
        return payload


@dataclass(frozen=True)
class ClassifySource:
    """Typed source for adding a classification column run to a dataset."""

    column_name: Optional[str] = None
    input_column: Optional[str] = None
    labels: Sequence[str] = ()
    model: Optional[str] = None
    instructions: Optional[str] = None
    column_id: Optional[str] = None
    new_column_name: Optional[str] = None
    language_model_id: Optional[str] = None
    concurrency: int = 5

    def to_payload(self) -> Dict[str, Any]:
        resolved_col = _coerce_optional_str(self.column_id, self.input_column)
        if not resolved_col:
            raise ValueError("ClassifySource requires column_id (or input_column)")
        payload: Dict[str, Any] = {
            "column_id": resolved_col,
            "labels": as_list(self.labels),
            "language_model_id": _coerce_optional_str(self.language_model_id, self.model) or "gpt-4o",
            "concurrency": int(self.concurrency),
        }
        resolved_name = _coerce_optional_str(self.new_column_name, self.column_name)
        if resolved_name is not None:
            payload["new_column_name"] = resolved_name
        return payload


@dataclass(frozen=True)
class ConditionalSource:
    """Typed source for adding a conditional column run to a dataset."""

    column_name: Optional[str] = None
    conditions: Sequence[Dict[str, Any]] = ()
    default_value: Any = None
    new_column_name: Optional[str] = None
    config: Optional[Sequence[Dict[str, Any]]] = None
    concurrency: int = 5

    def to_payload(self) -> Dict[str, Any]:
        resolved_name = _coerce_optional_str(self.new_column_name, self.column_name)
        if not resolved_name:
            raise ValueError("ConditionalSource requires new_column_name (or column_name)")
        raw_cfg = one_list(config=self.config, conditions=self.conditions or None) or []
        return {
            "new_column_name": resolved_name,
            "config": [dict(c) for c in raw_cfg],
            "concurrency": int(self.concurrency),
        }


@dataclass(frozen=True)
class ExtractJsonSource:
    """Typed source for extracting JSON fields from a dataset column."""

    column_name: Optional[str] = None
    input_column: Optional[str] = None
    json_path: Optional[str] = None
    schema: Optional[Dict[str, Any]] = None
    column_id: Optional[str] = None
    json_key: Optional[str] = None
    new_column_name: Optional[str] = None
    concurrency: int = 5

    def to_payload(self) -> Dict[str, Any]:
        resolved_col = _coerce_optional_str(self.column_id, self.input_column)
        resolved_key = _coerce_optional_str(self.json_key, self.json_path)
        if not resolved_col:
            raise ValueError("ExtractJsonSource requires column_id (or input_column)")
        if not resolved_key:
            raise ValueError("ExtractJsonSource requires json_key (or json_path)")
        payload: Dict[str, Any] = {
            "column_id": resolved_col,
            "json_key": resolved_key,
            "concurrency": int(self.concurrency),
        }
        resolved_name = _coerce_optional_str(self.new_column_name, self.column_name)
        if resolved_name is not None:
            payload["new_column_name"] = resolved_name
        return payload


@dataclass(frozen=True)
class ExtractEntitiesSource:
    """Typed source for extracting named entities from a dataset column."""

    column_name: Optional[str] = None
    input_column: Optional[str] = None
    entities: Sequence[str] = ()
    model: Optional[str] = None
    column_id: Optional[str] = None
    instruction: Optional[str] = None
    language_model_id: Optional[str] = None
    new_column_name: Optional[str] = None
    concurrency: int = 5

    def to_payload(self) -> Dict[str, Any]:
        resolved_col = _coerce_optional_str(self.column_id, self.input_column)
        resolved_instruction = self.instruction
        if resolved_instruction and self.entities:
            raise ValueError("Give ExtractEntitiesSource either instruction or entities, not both.")
        if self.entities:
            resolved_instruction = f"Extract entities: {', '.join(str(e) for e in as_list(self.entities))}"
        if not resolved_col:
            raise ValueError("ExtractEntitiesSource requires column_id (or input_column)")
        if not resolved_instruction:
            raise ValueError("ExtractEntitiesSource requires instruction (or entities)")
        payload: Dict[str, Any] = {
            "column_id": resolved_col,
            "instruction": resolved_instruction,
            "language_model_id": _coerce_optional_str(self.language_model_id, self.model) or "gpt-4o",
            "concurrency": int(self.concurrency),
        }
        resolved_name = _coerce_optional_str(self.new_column_name, self.column_name)
        if resolved_name is not None:
            payload["new_column_name"] = resolved_name
        return payload


@dataclass(frozen=True)
class CodeSource:
    """Typed source for executing custom Python code to populate a dataset column."""

    code: str
    new_column_name: Optional[str] = None
    column_name: Optional[str] = None
    concurrency: int = 5
    timeout_s: Optional[int] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "code": self.code,
            "concurrency": int(self.concurrency),
        }
        resolved_name = _coerce_optional_str(self.new_column_name, self.column_name)
        if resolved_name is not None:
            payload["new_column_name"] = resolved_name
        if self.timeout_s is not None:
            payload["timeout_s"] = int(self.timeout_s)
        return payload


def _normalize_dynamic_payload(source: Any, kind: str) -> Dict[str, Any]:
    if hasattr(source, "to_payload"):
        return source.to_payload()
    if not isinstance(source, Mapping):
        raise TypeError(f"Unsupported dataset column source: {type(source).__name__}")
    raw = dict(source)
    if kind == "api":
        if "column_name" in raw and isinstance(raw.get("config"), Mapping):
            cfg = dict(raw["config"])
            if "headers" in cfg:
                cfg["headers"] = _normalize_api_kv(cfg["headers"])
            if "params" in cfg:
                cfg["params"] = _normalize_api_kv(cfg["params"])
            out: Dict[str, Any] = {"column_name": raw["column_name"], "config": cfg}
            if raw.get("concurrency") is not None:
                out["concurrency"] = int(raw["concurrency"])
            return out
        return ApiSource(
            column_name=str(raw.get("column_name") or raw.get("name") or ""),
            url=str(raw.get("url") or ""),
            method=str(raw.get("method") or "POST"),
            headers=raw.get("headers") or {},
            body=raw.get("body"),
            output_path=raw.get("output_path"),
            timeout_seconds=raw.get("timeout_seconds"),
            output_type=str(raw.get("output_type") or "string"),
            params=raw.get("params") or {},
            concurrency=int(raw.get("concurrency", 5)),
            secret_id=raw.get("secret_id"),
        ).to_payload()
    if kind == "vector_db":
        return VectorDBSource(
            column_name=raw.get("column_name") or raw.get("name"),
            vector_db_id=raw.get("vector_db_id"),
            query_column=raw.get("query_column"),
            top_k=raw.get("top_k", 5),
            filters=raw.get("filters"),
            column_id=raw.get("column_id"),
            sub_type=raw.get("sub_type"),
            api_key=str(raw.get("api_key") or ""),
            new_column_name=raw.get("new_column_name"),
            collection_name=raw.get("collection_name"),
            url=raw.get("url"),
            search_type=raw.get("search_type"),
            key=raw.get("key"),
            limit=raw.get("limit"),
            index_name=raw.get("index_name"),
            namespace=raw.get("namespace"),
            embedding_config=raw.get("embedding_config"),
            concurrency=int(raw.get("concurrency", 5)),
            query_key=raw.get("query_key"),
            vector_length=raw.get("vector_length"),
        ).to_payload()
    if kind == "classify":
        return ClassifySource(
            column_name=raw.get("column_name") or raw.get("name"),
            input_column=raw.get("input_column"),
            labels=raw.get("labels") or (),
            model=raw.get("model"),
            column_id=raw.get("column_id"),
            new_column_name=raw.get("new_column_name"),
            language_model_id=raw.get("language_model_id"),
            concurrency=int(raw.get("concurrency", 5)),
        ).to_payload()
    if kind == "conditional":
        return ConditionalSource(
            column_name=raw.get("column_name") or raw.get("name"),
            conditions=raw.get("conditions") or (),
            default_value=raw.get("default_value"),
            new_column_name=raw.get("new_column_name"),
            config=raw.get("config"),
            concurrency=int(raw.get("concurrency", 5)),
        ).to_payload()
    if kind == "extract_json":
        return ExtractJsonSource(
            column_name=raw.get("column_name") or raw.get("name"),
            input_column=raw.get("input_column"),
            json_path=raw.get("json_path"),
            schema=raw.get("schema"),
            column_id=raw.get("column_id"),
            json_key=raw.get("json_key"),
            new_column_name=raw.get("new_column_name"),
            concurrency=int(raw.get("concurrency", 5)),
        ).to_payload()
    if kind == "extract_entities":
        return ExtractEntitiesSource(
            column_name=raw.get("column_name") or raw.get("name"),
            input_column=raw.get("input_column"),
            entities=raw.get("entities") or (),
            model=raw.get("model"),
            column_id=raw.get("column_id"),
            instruction=raw.get("instruction"),
            language_model_id=raw.get("language_model_id"),
            new_column_name=raw.get("new_column_name"),
            concurrency=int(raw.get("concurrency", 5)),
        ).to_payload()
    if kind == "code":
        return CodeSource(
            code=str(raw.get("code") or ""),
            new_column_name=raw.get("new_column_name"),
            column_name=raw.get("column_name") or raw.get("name"),
            concurrency=int(raw.get("concurrency", 5)),
            timeout_s=raw.get("timeout_s"),
        ).to_payload()
    return raw


def _unwrap_result(res: Any) -> Dict[str, Any]:
    if isinstance(res, Mapping) and "result" in res:
        inner = res["result"]
        return dict(inner) if isinstance(inner, Mapping) else {"result": inner}
    return dict(res) if isinstance(res, Mapping) else {"result": res}


_as_dict = _unwrap_result


def _find_column(table_payload: Any, column_name_or_id: str) -> Optional[Dict[str, Any]]:
    data = _unwrap_result(table_payload)
    cols = data.get("column_config") or data.get("columns") or []
    for col in cols:
        if isinstance(col, Mapping):
            if str(col.get("id") or "") == column_name_or_id or str(col.get("name") or "") == column_name_or_id:
                return dict(col)
    return None


def _needs_column_uuid_lookup(col_ref: Any) -> bool:
    return isinstance(col_ref, str) and bool(col_ref) and not _UUID_RE.match(col_ref)


# ``order_by`` values that name the row itself, in a dataset without a column of that name.
_ROW_ORDER_KEYS = ("order", "row_id", "id")


def _order_column_id(table_payload: Any, order_by: str) -> Optional[str]:
    """The id of the column to order by, or None for a word that names the row itself.

    A column with that name comes first, also when it is called ``id`` or ``order``.
    """
    found = _find_column(table_payload, order_by.lower() if _UUID_RE.match(order_by) else order_by)
    if found and found.get("id"):
        return str(found["id"])
    if order_by in _ROW_ORDER_KEYS:
        return None
    raise ValueError(f"order_by column {order_by!r} is not in the dataset")


def _infer_rerun_op_from_column(col: Optional[Mapping[str, Any]]) -> Optional[str]:
    if not isinstance(col, Mapping):
        return None
    for key in ("operation_type", "source", "origin_type"):
        raw = col.get(key)
        if isinstance(raw, str) and raw.strip():
            norm = raw.strip().lower().replace("-", "_").replace(" ", "_")
            if norm in _VALID_RERUN_OPERATIONS:
                return norm
            if norm in _SOURCE_TO_RERUN_OP:
                return _SOURCE_TO_RERUN_OP[norm]
    return None


def _extract_table_rows(data: Mapping[str, Any]) -> List[Any]:
    for key in ("table", "rows", "data", "items"):
        val = data.get(key)
        if isinstance(val, list):
            return val
    return []


def _table_next_page_index(data: Mapping[str, Any], current_page: int, page_row_count: int) -> Optional[int]:
    if page_row_count <= 0:
        return None
    raw_meta = data.get("metadata")
    meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
    has_more = meta.get("has_more")
    if isinstance(has_more, bool):
        if not has_more:
            return None
        nxt = meta.get("next_page_index")
        if isinstance(nxt, int) and nxt > current_page:
            return nxt
        return current_page + 1
    total_pages = meta.get("total_pages")
    if total_pages is None:
        total_pages = data.get("total_pages")
    if isinstance(total_pages, int) and current_page + 1 < total_pages:
        return current_page + 1
    return None


def _extract_column_rows(
    table_payload: Any, col: Optional[Mapping[str, Any]], fallback_ref: str
) -> List[Dict[str, Any]]:
    """Extract per-row outputs and scores for a dataset column from a table payload."""
    data = _unwrap_result(table_payload)
    raw_rows = _extract_table_rows(data)
    col_id = str((col or {}).get("id") or "")
    col_name = str((col or {}).get("name") or fallback_ref or "")
    extracted: List[Dict[str, Any]] = []
    if not isinstance(raw_rows, list):
        return extracted
    for row in raw_rows:
        if not isinstance(row, Mapping):
            continue
        row_id = str(row.get("id") or row.get("row_id") or "")
        cells = row.get("cells")
        output = None
        score = None
        cell_detail: Optional[Dict[str, Any]] = None
        if isinstance(cells, list):
            for cell in cells:
                if not isinstance(cell, Mapping):
                    continue
                cid = str(cell.get("column_id") or cell.get("id") or "")
                cname = str(cell.get("column_name") or cell.get("name") or "")
                if (col_id and cid == col_id) or (col_name and cname == col_name):
                    cell_detail = dict(cell)
                    output = cell.get("value", cell.get("output", cell.get("response")))
                    score = cell.get("score", cell.get("eval_score"))
                    break
        elif isinstance(cells, Mapping):
            match = cells.get(col_id) if col_id in cells else cells.get(col_name)
            if isinstance(match, Mapping):
                cell_detail = dict(match)
                output = match.get("value", match.get("output", match.get("response")))
                score = match.get("score", match.get("eval_score"))
            elif match is not None:
                output = match
        elif col_id and isinstance(row.get(col_id), Mapping):
            cell_detail = dict(row[col_id])
            output = cell_detail.get("cell_value")
        elif col_name and col_name in row:
            output = row.get(col_name)
        elif col_id and col_id in row:
            output = row.get(col_id)
        entry: Dict[str, Any] = {
            "row_id": row_id,
            "output": output,
            "score": score,
            "row": dict(row),
        }
        if cell_detail is not None:
            entry["cell"] = cell_detail
        extracted.append(entry)
    return extracted


def _column_ref_from_result(result: Mapping[str, Any], fallback_name: Optional[str] = None) -> str:
    for key in ("new_column_id", "column_id", "eval_id", "id", "new_column_name", "name", "column_name"):
        val = result.get(key)
        if val not in (None, ""):
            return str(val)
    return str(fallback_name or "")


def _payload_fallback_name(payload: Mapping[str, Any]) -> str:
    return str(payload.get("new_column_name") or payload.get("column_name") or payload.get("name") or "")


def _build_run_prompt_body(
    dataset_id: str,
    *,
    name: str,
    model: str,
    messages: Sequence[Mapping[str, Any]],
    output_format: str = "string",
    model_params: Optional[Mapping[str, Any]] = None,
    configuration: Optional[Mapping[str, Any]] = None,
    extra: Mapping[str, Any],
) -> Dict[str, Any]:
    prompt_config: Dict[str, Any] = {
        "model": model,
        "messages": [dict(m) for m in as_list(messages)],
        "output_format": output_format,
    }
    rpc: Dict[str, Any] = {}
    if model_params:
        rpc.update(dict(model_params))
    if configuration:
        rpc.update(dict(configuration))
    if rpc:
        prompt_config["run_prompt_config"] = rpc
    extra_copy = dict(extra)
    if isinstance(extra_copy.get("config"), Mapping):
        prompt_config.update(dict(extra_copy.pop("config")))
    prompt_config.update(extra_copy)
    return {
        "dataset_id": dataset_id,
        "name": name,
        "config": prompt_config,
    }


def _build_run_prompt_for_rows_body(
    *,
    run_prompt_ids: Optional[Sequence[str]] = None,
    column_id: Optional[str] = None,
    row_ids: Sequence[str] = (),
    selected_all_rows: bool = False,
    extra: Mapping[str, Any],
) -> Dict[str, Any]:
    ids = one_list(run_prompt_ids=run_prompt_ids, column_id=column_id or None)
    if not ids:
        raise ValueError("run_prompt_ids (or column_id) is required")
    return {
        "run_prompt_ids": ids,
        "row_ids": as_list(row_ids),
        "selected_all_rows": bool(selected_all_rows),
        **extra,
    }


def _build_run_evaluation_body(
    *,
    name: str,
    template_id: Optional[str] = None,
    eval_template_id: Optional[str] = None,
    eval_template: Optional[str] = None,
    config: Optional[Mapping[str, Any]] = None,
    model: str = "",
    error_localizer: bool = False,
    run: bool = True,
    kb_id: Optional[str] = None,
    eval_type: Optional[str] = None,
    save_as_template: Optional[bool] = None,
    experiment_id: Optional[str] = None,
    composite_weight_overrides: Optional[Mapping[str, Any]] = None,
    pinned_version_id: Optional[str] = None,
    extra: Mapping[str, Any],
) -> Dict[str, Any]:
    resolved_template_id = template_id or eval_template_id or eval_template
    body: Dict[str, Any] = {
        "name": name,
        "config": dict(config or {}),
        "model": model,
        "error_localizer": bool(error_localizer),
        "run": bool(run),
        **extra,
    }
    if resolved_template_id is not None:
        body["template_id"] = resolved_template_id
    if kb_id is not None:
        body["kb_id"] = kb_id
    if eval_type is not None:
        body["eval_type"] = eval_type
    if save_as_template is not None:
        body["save_as_template"] = bool(save_as_template)
    if experiment_id is not None:
        body["experiment_id"] = experiment_id
    if composite_weight_overrides is not None:
        body["composite_weight_overrides"] = dict(composite_weight_overrides)
    if pinned_version_id is not None:
        body["pinned_version_id"] = pinned_version_id
    return body


def _build_evaluate_rows_body(
    *,
    user_eval_metric_ids: Optional[Sequence[str]] = None,
    eval_ids: Optional[Sequence[str]] = None,
    eval_id: Optional[str] = None,
    row_ids: Sequence[str] = (),
    selected_all_rows: bool = False,
    extra: Mapping[str, Any],
) -> Dict[str, Any]:
    resolved_ids = one_list(user_eval_metric_ids=user_eval_metric_ids, eval_ids=eval_ids, eval_id=eval_id)
    if not resolved_ids:
        raise ValueError("user_eval_metric_ids (or eval_id) is required")
    return {
        "user_eval_metric_ids": resolved_ids,
        "row_ids": as_list(row_ids),
        "selected_all_rows": bool(selected_all_rows),
        **extra,
    }


def _build_start_evals_body(
    *,
    user_eval_ids: Optional[Sequence[str]] = None,
    eval_ids: Optional[Sequence[str]] = None,
    experiment_id: Optional[str] = None,
    failed_only: Optional[bool] = None,
    extra: Mapping[str, Any],
) -> Dict[str, Any]:
    body: Dict[str, Any] = {**extra}
    resolved_ids = one_list(user_eval_ids=user_eval_ids, eval_ids=eval_ids)
    if resolved_ids is not None:
        body["user_eval_ids"] = resolved_ids
    if experiment_id is not None:
        body["experiment_id"] = experiment_id
    if failed_only is not None:
        body["failed_only"] = bool(failed_only)
    return body


def _build_expression_body(
    *,
    name: Optional[str] = None,
    new_column_name: Optional[str] = None,
    expression: Optional[str] = None,
    expr: Optional[str] = None,
    reads: Optional[Sequence[str]] = None,
    dry_run: Optional[bool] = None,
    first_n_rows: Optional[int] = None,
    column_id: Optional[str] = None,
    scope: Optional[str] = None,
    extra: Mapping[str, Any],
) -> Tuple[Dict[str, Any], str]:
    resolved_expr = expr if expr is not None else expression
    if resolved_expr is None:
        raise ValueError("expr (or expression) is required")
    resolved_name = _coerce_optional_str(new_column_name, name) or ""
    body: Dict[str, Any] = {"expr": resolved_expr, **extra}
    if resolved_name:
        body["new_column_name"] = resolved_name
    if reads is not None:
        body["reads"] = as_list(reads)
    if dry_run is not None:
        body["dry_run"] = bool(dry_run)
    if first_n_rows is not None:
        body["first_n_rows"] = int(first_n_rows)
    if column_id is not None:
        body["column_id"] = column_id
    if scope is not None:
        if scope not in _VALID_RERUN_SCOPES:
            raise ValueError(f"scope must be one of {sorted(_VALID_RERUN_SCOPES)}")
        body["scope"] = scope
    return body, resolved_name


def _build_compare_body(
    *,
    dataset_ids: Optional[Sequence[str]] = None,
    compare_dataset_ids: Optional[Sequence[str]] = None,
    base_column_name: str,
    compare_id: Optional[str] = None,
    page_size: Optional[int] = None,
    current_page_index: Optional[int] = None,
    dataset_info: Optional[Mapping[str, Any]] = None,
    common_column_names: Optional[Sequence[str]] = None,
    extra: Mapping[str, Any],
) -> Dict[str, Any]:
    resolved_ds = one_list(dataset_ids=dataset_ids, compare_dataset_ids=compare_dataset_ids)
    if not resolved_ds:
        raise ValueError("dataset_ids is required")
    if not base_column_name or not base_column_name.strip():
        raise ValueError("base_column_name is required")
    body: Dict[str, Any] = {
        "dataset_ids": resolved_ds,
        "base_column_name": base_column_name,
        **extra,
    }
    if compare_id is not None:
        body["compare_id"] = compare_id
    if page_size is not None:
        body["page_size"] = int(page_size)
    if current_page_index is not None:
        body["current_page_index"] = int(current_page_index)
    if dataset_info is not None:
        body["dataset_info"] = dict(dataset_info)
    if common_column_names is not None:
        body["common_column_names"] = as_list(common_column_names)
    return body


def _build_optimization_request(
    dataset_id: str,
    *,
    name: Optional[str] = None,
    optimize_type: str = "PROMPT_TEMPLATE",
    model_config: Optional[Mapping[str, Any]] = None,
    column_id: Optional[str] = None,
    messages: Optional[Sequence[Mapping[str, Any]]] = None,
    user_eval_template_ids: Optional[Sequence[str]] = None,
    eval_ids: Optional[Sequence[str]] = None,
    user_eval_template_mapping: Optional[Mapping[str, Any]] = None,
    prompt_name: Optional[str] = None,
    prompt_template_id: Optional[str] = None,
    optimizer_algorithm: Optional[str] = None,
    optimizer_model_id: Optional[str] = None,
    optimizer_config: Optional[Mapping[str, Any]] = None,
    config: Optional[Mapping[str, Any]] = None,
    extra: Mapping[str, Any],
) -> Tuple[str, Dict[str, Any]]:
    resolved_evals = one_list(user_eval_template_ids=user_eval_template_ids, eval_ids=eval_ids) or []
    resolved_col = column_id or prompt_template_id
    resolved_name = name or str(extra.get("optimization_name") or f"optimization-{dataset_id[:8]}")
    if optimizer_algorithm is not None:
        if not resolved_col:
            raise ValueError("column_id is required when optimizer_algorithm is specified")
        if messages is not None:
            raise ValueError("messages cannot be sent with optimizer_algorithm: it optimizes the prompt of column_id")
        body: Dict[str, Any] = {
            "name": resolved_name,
            "column_id": resolved_col,
            "optimizer_algorithm": optimizer_algorithm,
            "optimizer_config": dict(optimizer_config if optimizer_config is not None else (config or {})),
            "user_eval_template_ids": resolved_evals,
        }
        if optimizer_model_id is not None:
            body["optimizer_model_id"] = optimizer_model_id
        for k, v in extra.items():
            if k not in ("optimization_name", "prompt_template_id"):
                body[k] = v
        return "/model-hub/dataset-optimization/", body

    extra_clean = {k: v for k, v in extra.items() if k not in ("optimization_name",)}
    resolved_model_cfg = dict(model_config) if model_config is not None else {}
    if not resolved_model_cfg and optimizer_model_id:
        resolved_model_cfg = {"model_name": optimizer_model_id}
    body = {
        "name": resolved_name,
        "dataset_id": dataset_id,
        "optimize_type": optimize_type,
        "model_config": resolved_model_cfg,
        **extra_clean,
    }
    if resolved_col is not None:
        body["column_id"] = resolved_col
    if messages is not None:
        body["messages"] = [dict(m) for m in as_list(messages)]
    if resolved_evals:
        body["user_eval_template_ids"] = resolved_evals
    mapping = user_eval_template_mapping if user_eval_template_mapping is not None else config
    if mapping is not None and isinstance(mapping, Mapping):
        body["user_eval_template_mapping"] = dict(mapping)
    if prompt_name is not None:
        body["prompt_name"] = prompt_name
    return "/model-hub/optimisation/create/", body


def _resolve_remote_job_id(template_id_or_job_id: str, job_id: Optional[str]) -> str:
    return job_id if job_id is not None else template_id_or_job_id


def _parse_prompt_stats(data: Any, strict: bool) -> models.DatasetRunPromptStatsResult:
    """Validate dataset prompt stats while accepting nullable `avg_time` when no prompt runs completed."""
    if strict and isinstance(data, Mapping) and "avg_time" not in data:
        raise ResponseValidationError(
            _ops.OP_DATASETS_PROMPTS_STATS.id,
            ValueError("missing required field(s): avg_time"),
            data,
        )
    if isinstance(data, Mapping) and "avg_time" in data and data.get("avg_time") is None:
        validated = _parse(
            _ops.OP_DATASETS_PROMPTS_STATS,
            models.DatasetRunPromptStatsResult,
            {**data, "avg_time": 0},
            strict,
        )
        if isinstance(validated, models.DatasetRunPromptStatsResult):
            return validated.model_copy(update={"avg_time": None})
        return cast(models.DatasetRunPromptStatsResult, data)
    return cast(
        models.DatasetRunPromptStatsResult,
        _parse(
            _ops.OP_DATASETS_PROMPTS_STATS,
            models.DatasetRunPromptStatsResult,
            data,
            strict,
        ),
    )



MAX_DATASET_EXAMPLES_LIMIT = 200
MAX_DATASET_EXAMPLE_PAGES = 10_000


def _validate_table_page_scope(dataset_id: str, page_data: Mapping[str, Any]) -> None:
    raw_ds_cfg = page_data.get("dataset_config")
    resp_ds_cfg: Mapping[str, Any] = raw_ds_cfg if isinstance(raw_ds_cfg, Mapping) else {}
    resp_ds_id = str(page_data.get("dataset_id") or resp_ds_cfg.get("id") or "").strip()
    if resp_ds_id and resp_ds_id != dataset_id:
        raise ValueError(
            f"Dataset scope mismatch: requested dataset {dataset_id!r} but received {resp_ds_id!r}."
        )


def _build_examples_base_query(
    *,
    limit: int,
    offset: int,
    row_ids: Optional[Sequence[str]],
    order_column_id: Optional[str],
    norm_order: str,
    search: Optional[Union[str, Mapping[str, Any]]],
    filters: Optional[str],
    exact_snapshot: Optional[bool],
    all_rows: bool,
) -> Dict[str, Any]:
    page_size = (
        min(MAX_DATASET_EXAMPLES_LIMIT, max(limit, limit + offset))
        if row_ids is None and not all_rows
        else MAX_DATASET_EXAMPLES_LIMIT
    )
    query: Dict[str, Any] = {"page_size": page_size}
    if search is not None:
        # The table endpoint parses `search` as a JSON object (`{"key": ..., "type": [...]}`).
        # Wrap plain string queries cleanly and pass structured mappings through verbatim.
        search_payload = (
            dict(search)
            if isinstance(search, Mapping)
            else {"key": str(search), "type": ["text"]}
        )
        query["search"] = json.dumps(search_payload)
    if filters is not None:
        query["filters"] = filters
    if order_column_id is not None:
        direction = "descending" if norm_order == "desc" else "ascending"
        query["sort"] = json.dumps([{"column_id": order_column_id, "type": direction}])
    if exact_snapshot is not None:
        query["exact_snapshot"] = "true" if exact_snapshot else "false"
    return query


class _ExamplesPageAccumulator:
    """Accumulate workspace-scoped server pages until offset+limit or row_ids are satisfied."""

    def __init__(
        self,
        dataset_id: str,
        *,
        limit: int,
        offset: int,
        row_ids: Optional[Sequence[str]],
        all_rows: bool,
    ) -> None:
        self.dataset_id = dataset_id
        self.limit = limit
        self.offset = offset
        self.all_rows = all_rows
        self.requested_row_set: Optional[set[str]] = (
            {str(r).strip() for r in as_list(row_ids) if str(r).strip()}
            if row_ids is not None
            else None
        )
        self.dataset_config: Dict[str, Any] = {}
        self.column_config: List[Dict[str, Any]] = []
        self._seen_col_keys: set[str] = set()
        self.combined_rows: List[Any] = []
        self.in_scope_count = 0
        self.found_row_ids: set[str] = set()
        self.server_has_more = False
        self._seen_pages: set[int] = {0}

    def add_page(self, page_index: int, raw_payload: Any) -> Optional[int]:
        page_data = _unwrap_result(raw_payload)
        _validate_table_page_scope(self.dataset_id, page_data)

        resp_ds_cfg = page_data.get("dataset_config")
        if not self.dataset_config and isinstance(resp_ds_cfg, Mapping):
            self.dataset_config = dict(resp_ds_cfg)

        for col in page_data.get("column_config") or page_data.get("columns") or []:
            if not isinstance(col, Mapping):
                continue
            key = str(col.get("id") or col.get("name") or "").strip()
            if key and key not in self._seen_col_keys:
                self._seen_col_keys.add(key)
                self.column_config.append(dict(col))

        page_rows = _extract_table_rows(page_data)
        self.combined_rows.extend(page_rows)
        for row in page_rows:
            if not isinstance(row, Mapping):
                continue
            row_ds_id = str(row.get("dataset_id") or "").strip()
            if row_ds_id and row_ds_id != self.dataset_id:
                continue
            if self.requested_row_set is not None:
                rid = str(row.get("row_id") or row.get("rowId") or row.get("id") or "").strip()
                if rid not in self.requested_row_set:
                    continue
                self.found_row_ids.add(rid)
            self.in_scope_count += 1

        next_idx = _table_next_page_index(page_data, page_index, len(page_rows))
        if next_idx is None or next_idx in self._seen_pages:
            self.server_has_more = False
            return None

        if self.requested_row_set is not None:
            if self.requested_row_set.issubset(self.found_row_ids):
                self.server_has_more = False
                return None
        elif not self.all_rows and self.in_scope_count >= self.offset + self.limit:
            self.server_has_more = True
            return None

        self._seen_pages.add(next_idx)
        self.server_has_more = True
        return next_idx

    def to_merged_payload(self) -> Dict[str, Any]:
        return {
            "result": {
                "dataset_id": self.dataset_id,
                "dataset_config": self.dataset_config or {"id": self.dataset_id},
                "column_config": self.column_config,
                "table": self.combined_rows,
                "metadata": {"has_more": self.server_has_more},
            }
        }


def _validate_examples_params(
    dataset_id: str,
    *,
    limit: int,
    offset: int,
    order: str,
    max_field_chars: Optional[int],
) -> Tuple[str, str]:
    ds_id = str(dataset_id).strip()
    if not ds_id:
        raise ValueError("dataset_id must be a non-empty string.")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_DATASET_EXAMPLES_LIMIT:
        raise ValueError(
            f"limit must be an integer between 1 and {MAX_DATASET_EXAMPLES_LIMIT} (got {limit!r})."
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError(f"offset must be a non-negative integer (got {offset!r}).")
    norm_order = str(order or "asc").strip().lower()
    if norm_order not in ("asc", "desc"):
        raise ValueError(f"order must be 'asc' or 'desc' (got {order!r}).")
    if max_field_chars is not None and (
        isinstance(max_field_chars, bool) or not isinstance(max_field_chars, int) or max_field_chars < 1
    ):
        raise ValueError(f"max_field_chars must be a positive integer (got {max_field_chars!r}).")
    return ds_id, norm_order


def _extract_examples_from_table_payload(
    dataset_id: str,
    table_payload: Any,
    *,
    limit: int,
    offset: int,
    fields: Optional[Sequence[str]] = None,
    row_ids: Optional[Sequence[str]] = None,
    order_by: Optional[str] = None,
    order: str = "asc",
    max_field_chars: Optional[int] = None,
    server_sorted: bool = False,
) -> Dict[str, Any]:
    """Extract bounded, workspace-scoped dataset examples suitable for application prompts.

    With ``server_sorted`` the rows are in the order of a column already, with regard to its type.
    """
    data = _unwrap_result(table_payload)

    _validate_table_page_scope(dataset_id, data)

    col_entries = data.get("column_config") or data.get("columns") or []
    id_to_name: Dict[str, str] = {}
    ordered_col_names: List[str] = []
    result_columns: Dict[str, Tuple[Any, Any]] = {}  # source and type by name
    for col in col_entries:
        if not isinstance(col, Mapping):
            continue
        cid = str(col.get("id") or "").strip()
        cname = str(col.get("name") or cid).strip()
        if cid:
            id_to_name[cid] = cname
        if cname and cname not in ordered_col_names:
            ordered_col_names.append(cname)
        source = col.get("origin_type") or col.get("originType") or col.get("source")
        if is_result_column(source):
            result_columns[cname] = source, col.get("data_type") or col.get("dataType")

    def _with_result(cname: str, val: Any, cell: Any) -> Any:
        if cname not in result_columns:
            return val
        status = cell.get("status") if isinstance(cell, Mapping) else None
        return stored_result(val, status, *result_columns[cname])

    field_allowlist: Optional[List[str]] = None
    if fields is not None:
        field_allowlist = [str(f).strip() for f in as_list(fields) if str(f).strip()]
        if not field_allowlist:
            raise ValueError("fields, when provided, must contain at least one non-empty field name.")

    requested_row_ids: Optional[List[str]] = None
    requested_row_set: Optional[set[str]] = None
    if row_ids is not None:
        requested_row_ids = [str(r).strip() for r in as_list(row_ids) if str(r).strip()]
        requested_row_set = set(requested_row_ids)

    raw_rows = _extract_table_rows(data)
    parsed_rows: List[Dict[str, Any]] = []
    truncated_any = False

    def _maybe_truncate(val: Any) -> Any:
        nonlocal truncated_any
        if max_field_chars is not None and isinstance(val, str) and len(val) > max_field_chars:
            truncated_any = True
            return val[:max_field_chars]
        return val

    for idx, row in enumerate(raw_rows):
        if not isinstance(row, Mapping):
            continue
        row_ds_id = str(row.get("dataset_id") or "").strip()
        if row_ds_id and row_ds_id != dataset_id:
            continue
        rid = str(row.get("row_id") or row.get("rowId") or row.get("id") or "").strip()
        if requested_row_set is not None and rid not in requested_row_set:
            continue
        row_order = row.get("order")
        if not isinstance(row_order, int):
            row_order = idx

        values: Dict[str, Any] = {}
        cells = row.get("cells")
        if isinstance(cells, list):
            for cell in cells:
                if not isinstance(cell, Mapping):
                    continue
                cid = str(cell.get("column_id") or cell.get("columnId") or "").strip()
                cname = str(
                    cell.get("column_name")
                    or cell.get("columnName")
                    or id_to_name.get(cid)
                    or cid
                ).strip()
                if not cname:
                    continue
                val = cell.get("value")
                if val is None and "cell_value" in cell:
                    val = cell.get("cell_value")
                if val is None and "cellValue" in cell:
                    val = cell.get("cellValue")
                values[cname] = _with_result(cname, val, cell)
                if cname not in ordered_col_names:
                    ordered_col_names.append(cname)
        else:
            for key, raw_cell in row.items():
                if key in ("row_id", "rowId", "id", "order", "dataset_id", "workspace_id"):
                    continue
                cname = id_to_name.get(str(key), str(key))
                if isinstance(raw_cell, Mapping):
                    if "cell_value" in raw_cell:
                        val = raw_cell.get("cell_value")
                    elif "cellValue" in raw_cell:
                        val = raw_cell.get("cellValue")
                    elif "value" in raw_cell:
                        val = raw_cell.get("value")
                    else:
                        val = dict(raw_cell)
                else:
                    val = raw_cell
                values[cname] = _with_result(cname, val, raw_cell)
                if cname not in ordered_col_names:
                    ordered_col_names.append(cname)

        if field_allowlist is not None:
            filtered_values: Dict[str, Any] = {}
            for req_field in field_allowlist:
                resolved_name = id_to_name.get(req_field, req_field)
                if resolved_name in values:
                    filtered_values[resolved_name] = values[resolved_name]
                elif req_field in values:
                    filtered_values[req_field] = values[req_field]
            values = filtered_values

        parsed_rows.append(
            {
                "row_id": rid,
                "order": row_order,
                "values": values,
            }
        )

    reverse = order == "desc"
    if server_sorted:
        pass
    elif order_by:
        key = "order" if order_by == "order" else "row_id"
        parsed_rows.sort(key=lambda item: item[key], reverse=reverse)
    elif requested_row_ids is not None:
        pos = {rid: i for i, rid in enumerate(requested_row_ids)}
        parsed_rows.sort(key=lambda item: pos.get(item["row_id"], len(pos)), reverse=reverse)
    else:
        parsed_rows.sort(key=lambda item: int(item["order"]), reverse=reverse)

    total_available = len(parsed_rows)
    sliced = parsed_rows[offset : offset + limit]
    if max_field_chars is not None:
        for item in sliced:
            item["values"] = {k: _maybe_truncate(v) for k, v in item["values"].items()}

    raw_meta = data.get("metadata")
    meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
    has_more = bool(meta.get("has_more")) or (offset + len(sliced) < total_available)
    out_columns = (
        [id_to_name.get(f, f) for f in field_allowlist]
        if field_allowlist is not None
        else ordered_col_names
    )

    return {
        "dataset_id": dataset_id,
        "examples": sliced,
        "columns": out_columns,
        "total_returned": len(sliced),
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "truncated_fields": truncated_any,
    }


class DatasetsPrompts(DatasetsPromptsResource):
    """`client.datasets.prompts`: accepts nullable `avg_time` when a dataset has no completed prompt runs."""

    def stats(
        self,
        dataset_id: str,
        *,
        extra_query: Dict[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> models.DatasetRunPromptStatsResult:
        """Return dataset prompt IDs and token, cost and timing statistics. This is not execution status; use get_dataset for cell outputs and status.

        GET /model-hub/dataset/{dataset_id}/run-prompt-stats/
        """
        path = {"dataset_id": dataset_id}
        query = {**(extra_query or {})}
        data = self._t.request(
            _ops.OP_DATASETS_PROMPTS_STATS,
            path=path,
            query=query,
            body=None,
            options=options,
        )
        return _parse_prompt_stats(data, self._t.config.strict_responses)


class AsyncDatasetsPrompts(AsyncDatasetsPromptsResource):
    """Async `client.datasets.prompts`: accepts nullable `avg_time` when a dataset has no completed prompt runs."""

    async def stats(
        self,
        dataset_id: str,
        *,
        extra_query: Dict[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> models.DatasetRunPromptStatsResult:
        """Return dataset prompt IDs and token, cost and timing statistics. This is not execution status; use get_dataset for cell outputs and status.

        GET /model-hub/dataset/{dataset_id}/run-prompt-stats/
        """
        path = {"dataset_id": dataset_id}
        query = {**(extra_query or {})}
        data = await self._t.request(
            _ops.OP_DATASETS_PROMPTS_STATS,
            path=path,
            query=query,
            body=None,
            options=options,
        )
        return _parse_prompt_stats(data, self._t.config.strict_responses)


class Datasets(DatasetsResource):
    """`client.datasets`: generated `datasets.*` methods plus native dataset-run options."""

    _children: Dict[str, type] = {**DatasetsResource._children, "prompts": DatasetsPrompts}

    def get_examples(
        self,
        dataset_id: str,
        *,
        limit: int = 20,
        offset: int = 0,
        fields: Optional[Sequence[str]] = None,
        row_ids: Optional[Sequence[str]] = None,
        order_by: Optional[str] = None,
        order: str = "asc",
        search: Optional[Union[str, Mapping[str, Any]]] = None,
        filters: Optional[str] = None,
        max_field_chars: Optional[int] = None,
        exact_snapshot: Optional[bool] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Retrieve bounded, workspace-scoped dataset examples with cell payloads for application prompts.

        Supports row selection (``row_ids``), field allowlisting (``fields``), deterministic ordering
        (``order_by``, ``order``), and per-field character caps (``max_field_chars``). ``order_by``
        is the name or id of a column. When no column has that name, ``"order"`` is the position of
        the row and ``"row_id"`` or ``"id"`` its id; these read the whole dataset. In a column with results of an
        evaluation, a cell without a result is ``None``, as in a download. ``order`` without ``order_by`` orders only the rows that ``limit`` and ``offset`` select.
        """
        row_ids = None if row_ids is None else as_list(row_ids)  # read more than once below
        ds_id, norm_order = _validate_examples_params(
            dataset_id,
            limit=limit,
            offset=offset,
            order=order,
            max_field_chars=max_field_chars,
        )
        order_column_id = None
        if order_by:
            table = self._t.raw(
                "GET",
                f"/model-hub/develops/{quote(ds_id, safe='')}/get-dataset-table/",
                query={"column_config_only": "true"},
                unwrap=None,
                options=options,
            )
            order_column_id = _order_column_id(table, order_by)
        all_rows = bool(order_by) and order_column_id is None  # The server does not sort by the row itself.
        base_query = _build_examples_base_query(
            limit=limit,
            offset=offset,
            row_ids=row_ids,
            order_column_id=order_column_id,
            norm_order=norm_order,
            search=search,
            filters=filters,
            exact_snapshot=exact_snapshot,
            all_rows=all_rows,
        )
        acc = _ExamplesPageAccumulator(ds_id, limit=limit, offset=offset, row_ids=row_ids, all_rows=all_rows)
        page_index: Optional[int] = 0
        for _ in range(MAX_DATASET_EXAMPLE_PAGES):
            if page_index is None:
                break
            raw = self._t.raw(
                "GET",
                f"/model-hub/develops/{quote(ds_id, safe='')}/get-dataset-table/",
                query={**base_query, "current_page_index": page_index},
                unwrap=None,
                options=options,
            )
            page_index = acc.add_page(page_index, raw)
        return _extract_examples_from_table_payload(
            ds_id,
            acc.to_merged_payload(),
            limit=limit,
            offset=offset,
            fields=fields,
            row_ids=row_ids,
            order_by=order_by,
            order=norm_order,
            max_field_chars=max_field_chars,
            server_sorted=order_column_id is not None,
        )

    def _resolve_column_uuid(
        self,
        dataset_id: str,
        col_ref: Any,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Any:
        if not _needs_column_uuid_lookup(col_ref):
            return col_ref
        table = self._t.raw(
            "GET",
            f"/model-hub/develops/{quote(dataset_id, safe='')}/get-dataset-table/",
            query={"column_config_only": "true"},
            unwrap=None,
            options=options,
        )
        found = _find_column(table, str(col_ref))
        if found and found.get("id"):
            return str(found["id"])
        return col_ref

    def _resolve_dynamic_column_refs(
        self,
        dataset_id: str,
        payload: Dict[str, Any],
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        if _needs_column_uuid_lookup(payload.get("column_id")):
            payload["column_id"] = self._resolve_column_uuid(
                dataset_id, payload["column_id"], options=options
            )
        return payload

    def run_experiment(
        self,
        dataset_id: str,
        *,
        name: str,
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput],
        experiment_type: ExperimentType = "llm",
        column_id: Optional[str] = None,
        description: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        split_ids: Optional[Sequence[str]] = None,
        sample: Optional[Union[int, Mapping[str, Any]]] = None,
        trials: Optional[int] = None,
        limits: Optional[Mapping[str, Any]] = None,
        error_policy: Optional[Union[str, Mapping[str, Any]]] = None,
        max_concurrency: Optional[int] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        record: Optional[Union[bool, Mapping[str, Any]]] = None,
        start_from_experiment_id: Optional[str] = None,
        carry_over_from_experiment_id: Optional[str] = None,
        dataset_version_id: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        on_poll: Optional[Callable[[ExperimentRun], None]] = None,
        options: Optional[RequestOptions] = None,
    ) -> ExperimentRun:
        return Experiments(self._t).run(
            name=name,
            dataset_id=dataset_id,
            sources=sources,
            evaluations=evaluations,
            experiment_type=experiment_type,
            column_id=column_id,
            description=description,
            row_ids=row_ids,
            split_ids=split_ids,
            sample=sample,
            trials=trials,
            limits=limits,
            error_policy=error_policy,
            max_concurrency=max_concurrency,
            metadata=metadata,
            record=record,
            start_from_experiment_id=start_from_experiment_id,
            carry_over_from_experiment_id=carry_over_from_experiment_id,
            dataset_version_id=dataset_version_id,
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            on_poll=on_poll,
            options=options,
        )

    def _maybe_wait_column(
        self,
        dataset_id: str,
        started: Dict[str, Any],
        *,
        fallback_name: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        if not wait:
            return started
        col_ref = _column_ref_from_result(started, fallback_name=fallback_name)
        col = self.wait_for_column(
            dataset_id,
            col_ref,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )
        rows: List[Dict[str, Any]] = []
        page_index = 0
        for _ in range(10_000):
            table = self._t.raw(
                "GET",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/get-dataset-table/",
                query={"current_page_index": page_index, "page_size": 100},
                unwrap=None,
                options=options,
            )
            page_data = _unwrap_result(table)
            page_rows = _extract_column_rows(page_data, col, col_ref)
            rows.extend(page_rows)
            next_idx = _table_next_page_index(page_data, page_index, len(_extract_table_rows(page_data)))
            if next_idx is None:
                break
            page_index = next_idx
        return {
            **started,
            "column": col,
            "status": col.get("status"),
            "rows": rows,
        }

    def run_prompt(
        self,
        dataset_id: str,
        *,
        name: str,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        output_format: str = "string",
        model_params: Optional[Mapping[str, Any]] = None,
        configuration: Optional[Mapping[str, Any]] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        body = _build_run_prompt_body(
            dataset_id,
            name=name,
            model=model,
            messages=messages,
            output_format=output_format,
            model_params=model_params,
            configuration=configuration,
            extra=extra,
        )
        started = _unwrap_result(
            self._t.raw(
                "POST",
                "/model-hub/develops/add_run_prompt_column/",
                body=body,
                unwrap=None,
                options=options,
            )
        )
        return self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=name,
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    def run_prompt_for_rows(
        self,
        dataset_id: str = "",
        *,
        run_prompt_ids: Optional[Sequence[str]] = None,
        column_id: Optional[str] = None,
        row_ids: Sequence[str] = (),
        selected_all_rows: bool = False,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body = _build_run_prompt_for_rows_body(
            run_prompt_ids=run_prompt_ids,
            column_id=column_id,
            row_ids=row_ids,
            selected_all_rows=selected_all_rows,
            extra=extra,
        )
        return _unwrap_result(
            self._t.raw(
                "POST",
                "/model-hub/run-prompt-for-rows/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    def run_evaluation(
        self,
        dataset_id: str,
        *,
        name: str,
        template_id: Optional[str] = None,
        eval_template_id: Optional[str] = None,
        eval_template: Optional[str] = None,
        config: Optional[Mapping[str, Any]] = None,
        model: str = "",
        error_localizer: bool = False,
        run: bool = True,
        kb_id: Optional[str] = None,
        eval_type: Optional[str] = None,
        save_as_template: Optional[bool] = None,
        experiment_id: Optional[str] = None,
        composite_weight_overrides: Optional[Mapping[str, Any]] = None,
        pinned_version_id: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        body = _build_run_evaluation_body(
            name=name,
            template_id=template_id,
            eval_template_id=eval_template_id,
            eval_template=eval_template,
            config=config,
            model=model,
            error_localizer=error_localizer,
            run=run,
            kb_id=kb_id,
            eval_type=eval_type,
            save_as_template=save_as_template,
            experiment_id=experiment_id,
            composite_weight_overrides=composite_weight_overrides,
            pinned_version_id=pinned_version_id,
            extra=extra,
        )
        started = _unwrap_result(
            self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/add_user_eval/",
                body=body,
                unwrap=None,
                options=options,
            )
        )
        return self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=name,
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    def evaluate_rows(
        self,
        dataset_id: str = "",
        *,
        user_eval_metric_ids: Optional[Sequence[str]] = None,
        eval_ids: Optional[Sequence[str]] = None,
        eval_id: Optional[str] = None,
        row_ids: Sequence[str] = (),
        selected_all_rows: bool = False,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        del dataset_id  # Backend SingleRowEvaluationRequestSerializer rejects unknown dataset_id field.
        body = _build_evaluate_rows_body(
            user_eval_metric_ids=user_eval_metric_ids,
            eval_ids=eval_ids,
            eval_id=eval_id,
            row_ids=row_ids,
            selected_all_rows=selected_all_rows,
            extra=extra,
        )
        return _unwrap_result(
            self._t.raw(
                "POST",
                "/model-hub/evaluate-rows/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    def start_evals(
        self,
        dataset_id: str,
        *,
        user_eval_ids: Optional[Sequence[str]] = None,
        eval_ids: Optional[Sequence[str]] = None,
        experiment_id: Optional[str] = None,
        failed_only: Optional[bool] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body = _build_start_evals_body(
            user_eval_ids=user_eval_ids,
            eval_ids=eval_ids,
            experiment_id=experiment_id,
            failed_only=failed_only,
            extra=extra,
        )
        return _unwrap_result(
            self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/start_evals_process/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    def stop_eval(
        self,
        dataset_id: str,
        eval_id: str,
        *,
        experiment_id: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if experiment_id is not None:
            body["experiment_id"] = experiment_id
        return _unwrap_result(
            self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/stop_user_eval/{quote(eval_id, safe='')}/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    def eval_stats(
        self, dataset_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        return _unwrap_result(
            self._t.raw(
                "GET",
                f"/model-hub/dataset/{quote(dataset_id, safe='')}/eval-stats/",
                unwrap=None,
                options=options,
            )
        )

    def _run_dynamic_column(
        self,
        dataset_id: str,
        path: str,
        source: Any,
        kind: str,
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        payload = self._resolve_dynamic_column_refs(
            dataset_id, _normalize_dynamic_payload(source, kind), options=options
        )
        started = _unwrap_result(
            self._t.raw("POST", path, body=payload, unwrap=None, options=options)
        )
        return self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=_payload_fallback_name(payload),
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    def run_api_column(
        self,
        dataset_id: str,
        source: Union[ApiSource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        return self._run_dynamic_column(
            dataset_id,
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/add-api-column/",
            source,
            "api",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    def run_vector_db_column(
        self,
        dataset_id: str,
        source: Union[VectorDBSource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        return self._run_dynamic_column(
            dataset_id,
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/add_vector_db_column/",
            source,
            "vector_db",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    def run_classify_column(
        self,
        dataset_id: str,
        source: Union[ClassifySource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        return self._run_dynamic_column(
            dataset_id,
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/classify-column/",
            source,
            "classify",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    def run_conditional_column(
        self,
        dataset_id: str,
        source: Union[ConditionalSource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        return self._run_dynamic_column(
            dataset_id,
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/conditional-column/",
            source,
            "conditional",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    def run_extract_json_column(
        self,
        dataset_id: str,
        source: Union[ExtractJsonSource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        return self._run_dynamic_column(
            dataset_id,
            f"/model-hub/develops/{quote(dataset_id, safe='')}/extract-json-column/",
            source,
            "extract_json",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    def run_extract_entities(
        self,
        dataset_id: str,
        source: Union[ExtractEntitiesSource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        return self._run_dynamic_column(
            dataset_id,
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/extract-entities/",
            source,
            "extract_entities",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    def run_code_column(
        self,
        dataset_id: str,
        source: Union[CodeSource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """Add and run a Python code execution column on a dataset (D3)."""
        return self._run_dynamic_column(
            dataset_id,
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/execute-code/",
            source,
            "code",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    def rerun_column(
        self,
        column_id: str,
        *,
        operation_type: Optional[str] = None,
        config: Optional[Mapping[str, Any]] = None,
        scope: str = "all",
        dataset_id: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        if row_ids is not None:
            # rerun-operation reruns a whole column by scope; it has no row selection.
            raise ValueError(
                "rerun_column cannot rerun selected rows; pass scope='all', 'changed' or 'failed' instead of row_ids"
            )
        resolved_op = operation_type
        if resolved_op is None and dataset_id:
            table = self._t.raw(
                "GET",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/get-dataset-table/",
                query={"column_config_only": "true"},
                unwrap=None,
                options=options,
            )
            resolved_op = _infer_rerun_op_from_column(_find_column(table, column_id))
        if not resolved_op or resolved_op not in _VALID_RERUN_OPERATIONS:
            raise ValueError(
                f"operation_type is required and must be one of {sorted(_VALID_RERUN_OPERATIONS)}"
            )
        if scope not in _VALID_RERUN_SCOPES:
            raise ValueError(f"scope must be one of {sorted(_VALID_RERUN_SCOPES)}")
        body: Dict[str, Any] = {"operation_type": resolved_op, **extra}
        if scope != "all":
            # "all" is the server default; servers without `scope` refuse the field.
            body["scope"] = scope
        if config is not None:
            body["config"] = dict(config)
        started = _unwrap_result(
            self._t.raw(
                "POST",
                f"/model-hub/columns/{quote(column_id, safe='')}/rerun-operation/",
                body=body,
                unwrap=None,
                options=options,
            )
        )
        target_dataset = dataset_id or str(started.get("dataset_id") or "")
        if wait and target_dataset:
            return self._maybe_wait_column(
                target_dataset,
                started,
                fallback_name=column_id,
                wait=True,
                timeout=timeout,
                poll_interval=poll_interval,
                options=options,
                sleep_fn=sleep_fn,
            )
        return started

    def run_optimization(
        self,
        dataset_id: str,
        *,
        name: Optional[str] = None,
        optimize_type: str = "PROMPT_TEMPLATE",
        model_config: Optional[Mapping[str, Any]] = None,
        column_id: Optional[str] = None,
        messages: Optional[Sequence[Mapping[str, Any]]] = None,
        user_eval_template_ids: Optional[Sequence[str]] = None,
        eval_ids: Optional[Sequence[str]] = None,
        user_eval_template_mapping: Optional[Mapping[str, Any]] = None,
        prompt_name: Optional[str] = None,
        prompt_template_id: Optional[str] = None,
        optimizer_algorithm: Optional[str] = None,
        optimizer_model_id: Optional[str] = None,
        optimizer_config: Optional[Mapping[str, Any]] = None,
        config: Optional[Mapping[str, Any]] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        path, body = _build_optimization_request(
            dataset_id,
            name=name,
            optimize_type=optimize_type,
            model_config=model_config,
            column_id=column_id,
            messages=messages,
            user_eval_template_ids=user_eval_template_ids,
            eval_ids=eval_ids,
            user_eval_template_mapping=user_eval_template_mapping,
            prompt_name=prompt_name,
            prompt_template_id=prompt_template_id,
            optimizer_algorithm=optimizer_algorithm,
            optimizer_model_id=optimizer_model_id,
            optimizer_config=optimizer_config,
            config=config,
            extra=extra,
        )
        started = _unwrap_result(
            self._t.raw(
                "POST",
                path,
                body=body,
                unwrap=None,
                options=options,
            )
        )
        if wait:
            opt_id = str(started.get("id") or started.get("optimization_id") or "")
            if opt_id:
                final = self.wait_for_optimization(
                    opt_id,
                    timeout=timeout,
                    poll_interval=poll_interval,
                    options=options,
                    sleep_fn=sleep_fn,
                )
                return {**started, **final}
        return started

    def wait_for_column(
        self,
        dataset_id: str,
        column_name_or_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """Poll a dataset column until its status reaches a terminal state."""
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        deadline = time.monotonic() + timeout
        while True:
            table = self._t.raw(
                "GET",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/get-dataset-table/",
                query={"column_config_only": "true"},
                unwrap=None,
                options=options,
            )
            col = _find_column(table, column_name_or_id)
            if col is not None:
                status = str(col.get("status") or "").strip().lower()
                if status in COLUMN_TERMINAL:
                    return col
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"column '{column_name_or_id}' on dataset {dataset_id} did not finish within {timeout:g}s"
                )
            sleep_fn(min(poll_interval, remaining))

    def run_expression_column(
        self,
        dataset_id: str,
        *,
        name: Optional[str] = None,
        new_column_name: Optional[str] = None,
        expression: Optional[str] = None,
        expr: Optional[str] = None,
        reads: Optional[Sequence[str]] = None,
        dry_run: Optional[bool] = None,
        first_n_rows: Optional[int] = None,
        column_id: Optional[str] = None,
        scope: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Add and evaluate an expression column on a dataset (D3)."""
        body, resolved_name = _build_expression_body(
            name=name,
            new_column_name=new_column_name,
            expression=expression,
            expr=expr,
            reads=reads,
            dry_run=dry_run,
            first_n_rows=first_n_rows,
            column_id=column_id,
            scope=scope,
            extra=extra,
        )
        started = _as_dict(
            self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/add_expression_column/",
                body=body,
                unwrap=None,
                options=options,
            )
        )
        if dry_run:
            return started
        return self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=resolved_name,
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    def compare(
        self,
        dataset_id: str,
        *,
        dataset_ids: Optional[Sequence[str]] = None,
        compare_dataset_ids: Optional[Sequence[str]] = None,
        base_column_name: str,
        compare_id: Optional[str] = None,
        page_size: Optional[int] = None,
        current_page_index: Optional[int] = None,
        dataset_info: Optional[Mapping[str, Any]] = None,
        common_column_names: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Compare datasets (D6)."""
        body = _build_compare_body(
            dataset_ids=dataset_ids,
            compare_dataset_ids=compare_dataset_ids,
            base_column_name=base_column_name,
            compare_id=compare_id,
            page_size=page_size,
            current_page_index=current_page_index,
            dataset_info=dataset_info,
            common_column_names=common_column_names,
            extra=extra,
        )
        return _as_dict(
            self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/compare-datasets/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    def compare_add_eval(
        self,
        dataset_id: str,
        *,
        options: Optional[RequestOptions] = None,
        **payload: Any,
    ) -> Dict[str, Any]:
        """Add an evaluation to a dataset comparison (D6)."""
        return _as_dict(
            self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/compare-datasets/add-eval/",
                body=dict(payload),
                unwrap=None,
                options=options,
            )
        )

    def compare_start_eval(
        self,
        dataset_id: str,
        *,
        options: Optional[RequestOptions] = None,
        **payload: Any,
    ) -> Dict[str, Any]:
        """Start evaluations on a dataset comparison (D6)."""
        return _as_dict(
            self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/compare-datasets/start-eval/",
                body=dict(payload),
                unwrap=None,
                options=options,
            )
        )

    def stop_optimization(
        self, optimization_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        """Stop a running dataset optimization job (D7)."""
        return _as_dict(
            self._t.raw(
                "POST",
                f"/model-hub/dataset-optimization/{quote(optimization_id, safe='')}/stop/",
                body={},
                unwrap=None,
                options=options,
            )
        )

    def wait_for_optimization(
        self,
        optimization_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """Poll a dataset optimization job until it reaches a terminal state (D7)."""
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        deadline = time.monotonic() + timeout
        while True:
            detail = _as_dict(
                self._t.raw(
                    "GET",
                    f"/model-hub/dataset-optimization/{quote(optimization_id, safe='')}/",
                    unwrap=None,
                    options=options,
                )
            )
            status = str(detail.get("status") or detail.get("state") or "").strip().lower()
            if status in COLUMN_TERMINAL:
                return detail
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"optimization {optimization_id} did not finish within {timeout:g}s"
                )
            sleep_fn(min(poll_interval, remaining))

    def run_agent_graph(
        self,
        graph_id: str,
        *,
        row_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Run an Agent Playground graph over its linked dataset (X2)."""
        body: Dict[str, Any] = dict(extra)
        if row_ids is not None:
            body["row_ids"] = as_list(row_ids)
        return _as_dict(
            self._t.raw(
                "POST",
                f"/agent-playground/graphs/{quote(graph_id, safe='')}/dataset/execute/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    def run_eval_dag(
        self,
        template_id: str,
        *,
        dataset_id: str,
        mapping: Optional[Mapping[str, Any]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Run a decision-tree evaluation DAG over a dataset (X3)."""
        body: Dict[str, Any] = {"dataset_id": dataset_id, **extra}
        if mapping is not None:
            body["mapping"] = dict(mapping)
        return _as_dict(
            self._t.raw(
                "POST",
                f"/model-hub/eval-templates/{quote(template_id, safe='')}/dag/runs/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    def score_run_remote(
        self,
        template_id: str,
        *,
        run_id: str,
        row_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Start a remote scorer job against a run (X4)."""
        body: Dict[str, Any] = {"run_id": run_id, **extra}
        if row_ids is not None:
            body["row_ids"] = as_list(row_ids)
        return _as_dict(
            self._t.raw(
                "POST",
                f"/model-hub/eval-templates/{quote(template_id, safe='')}/remote/score-run/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    def get_remote_score_job(
        self,
        template_id_or_job_id: str,
        job_id: Optional[str] = None,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Fetch status/result of a remote scorer job (X4)."""
        resolved_job_id = _resolve_remote_job_id(template_id_or_job_id, job_id)
        return _as_dict(
            self._t.raw(
                "GET",
                f"/model-hub/eval-templates/remote/jobs/{quote(resolved_job_id, safe='')}/",
                unwrap=None,
                options=options,
            )
        )

    def wait_for_remote_score_job(
        self,
        template_id_or_job_id: str,
        job_id: Optional[str] = None,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """Poll a remote scorer job until it reaches a terminal state (X4)."""
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        resolved_job_id = _resolve_remote_job_id(template_id_or_job_id, job_id)
        deadline = time.monotonic() + timeout
        while True:
            job = self.get_remote_score_job(resolved_job_id, options=options)
            status = str(job.get("status") or job.get("state") or "").strip().lower()
            if status in COLUMN_TERMINAL:
                return job
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"remote score job {resolved_job_id} did not finish within {timeout:g}s"
                )
            sleep_fn(min(poll_interval, remaining))

    def wait_for_simulation_execution(
        self,
        execution_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """Poll a dataset-scenario simulation execution until terminal state (X5)."""
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        deadline = time.monotonic() + timeout
        while True:
            detail = _as_dict(
                self._t.raw(
                    "GET",
                    f"/simulate/test-executions/{quote(execution_id, safe='')}/",
                    unwrap=None,
                    options=options,
                )
            )
            status = str(detail.get("status") or detail.get("state") or "").strip().lower()
            if status in COLUMN_TERMINAL:
                return detail
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"simulation execution {execution_id} did not finish within {timeout:g}s"
                )
            sleep_fn(min(poll_interval, remaining))

    def create_version_evaluation(
        self,
        *,
        options: Optional[RequestOptions] = None,
        **payload: Any,
    ) -> Dict[str, Any]:
        """Create a version evaluation run (X7; requires evaluations:run API key scope)."""
        return _as_dict(
            self._t.raw(
                "POST",
                "/model-hub/version-evaluations/",
                body=dict(payload),
                unwrap=None,
                options=options,
            )
        )

    def get_version_evaluation(
        self, eval_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        """Fetch a version evaluation run (X7)."""
        return _as_dict(
            self._t.raw(
                "GET",
                f"/model-hub/version-evaluations/{quote(eval_id, safe='')}/",
                unwrap=None,
                options=options,
            )
        )

    def version_evaluation_verdicts(
        self, eval_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        """Fetch verdicts for a version evaluation run (X7)."""
        return _as_dict(
            self._t.raw(
                "GET",
                f"/model-hub/version-evaluations/{quote(eval_id, safe='')}/verdicts/",
                unwrap=None,
                options=options,
            )
        )

    def cancel_version_evaluation(
        self, eval_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        """Cancel a version evaluation run (X7)."""
        return _as_dict(
            self._t.raw(
                "POST",
                f"/model-hub/version-evaluations/{quote(eval_id, safe='')}/cancel/",
                body={},
                unwrap=None,
                options=options,
            )
        )


class AsyncDatasets(AsyncDatasetsResource):
    """`client.datasets` for `AsyncClient`: async dataset-run methods."""

    _children: Dict[str, type] = {**AsyncDatasetsResource._children, "prompts": AsyncDatasetsPrompts}

    async def get_examples(
        self,
        dataset_id: str,
        *,
        limit: int = 20,
        offset: int = 0,
        fields: Optional[Sequence[str]] = None,
        row_ids: Optional[Sequence[str]] = None,
        order_by: Optional[str] = None,
        order: str = "asc",
        search: Optional[Union[str, Mapping[str, Any]]] = None,
        filters: Optional[str] = None,
        max_field_chars: Optional[int] = None,
        exact_snapshot: Optional[bool] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Retrieve bounded, workspace-scoped dataset examples with cell payloads for application prompts."""
        row_ids = None if row_ids is None else as_list(row_ids)  # read more than once below
        ds_id, norm_order = _validate_examples_params(
            dataset_id,
            limit=limit,
            offset=offset,
            order=order,
            max_field_chars=max_field_chars,
        )
        order_column_id = None
        if order_by:
            table = await self._t.raw(
                "GET",
                f"/model-hub/develops/{quote(ds_id, safe='')}/get-dataset-table/",
                query={"column_config_only": "true"},
                unwrap=None,
                options=options,
            )
            order_column_id = _order_column_id(table, order_by)
        all_rows = bool(order_by) and order_column_id is None  # The server does not sort by the row itself.
        base_query = _build_examples_base_query(
            limit=limit,
            offset=offset,
            row_ids=row_ids,
            order_column_id=order_column_id,
            norm_order=norm_order,
            search=search,
            filters=filters,
            exact_snapshot=exact_snapshot,
            all_rows=all_rows,
        )
        acc = _ExamplesPageAccumulator(ds_id, limit=limit, offset=offset, row_ids=row_ids, all_rows=all_rows)
        page_index: Optional[int] = 0
        for _ in range(MAX_DATASET_EXAMPLE_PAGES):
            if page_index is None:
                break
            raw = await self._t.raw(
                "GET",
                f"/model-hub/develops/{quote(ds_id, safe='')}/get-dataset-table/",
                query={**base_query, "current_page_index": page_index},
                unwrap=None,
                options=options,
            )
            page_index = acc.add_page(page_index, raw)
        return _extract_examples_from_table_payload(
            ds_id,
            acc.to_merged_payload(),
            limit=limit,
            offset=offset,
            fields=fields,
            row_ids=row_ids,
            order_by=order_by,
            order=norm_order,
            max_field_chars=max_field_chars,
            server_sorted=order_column_id is not None,
        )

    async def _resolve_column_uuid(
        self,
        dataset_id: str,
        col_ref: Any,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Any:
        if not _needs_column_uuid_lookup(col_ref):
            return col_ref
        table = await self._t.raw(
            "GET",
            f"/model-hub/develops/{quote(dataset_id, safe='')}/get-dataset-table/",
            query={"column_config_only": "true"},
            unwrap=None,
            options=options,
        )
        found = _find_column(table, str(col_ref))
        if found and found.get("id"):
            return str(found["id"])
        return col_ref

    async def _resolve_dynamic_column_refs(
        self,
        dataset_id: str,
        payload: Dict[str, Any],
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        if _needs_column_uuid_lookup(payload.get("column_id")):
            payload["column_id"] = await self._resolve_column_uuid(
                dataset_id, payload["column_id"], options=options
            )
        return payload

    async def run_experiment(
        self,
        dataset_id: str,
        *,
        name: str,
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput],
        experiment_type: ExperimentType = "llm",
        column_id: Optional[str] = None,
        description: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        split_ids: Optional[Sequence[str]] = None,
        sample: Optional[Union[int, Mapping[str, Any]]] = None,
        trials: Optional[int] = None,
        limits: Optional[Mapping[str, Any]] = None,
        error_policy: Optional[Union[str, Mapping[str, Any]]] = None,
        max_concurrency: Optional[int] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        record: Optional[Union[bool, Mapping[str, Any]]] = None,
        start_from_experiment_id: Optional[str] = None,
        carry_over_from_experiment_id: Optional[str] = None,
        dataset_version_id: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        on_poll: Optional[Callable[[AsyncExperimentRun], Any]] = None,
        options: Optional[RequestOptions] = None,
    ) -> AsyncExperimentRun:
        return await AsyncExperiments(self._t).run(
            name=name,
            dataset_id=dataset_id,
            sources=sources,
            evaluations=evaluations,
            experiment_type=experiment_type,
            column_id=column_id,
            description=description,
            row_ids=row_ids,
            split_ids=split_ids,
            sample=sample,
            trials=trials,
            limits=limits,
            error_policy=error_policy,
            max_concurrency=max_concurrency,
            metadata=metadata,
            record=record,
            start_from_experiment_id=start_from_experiment_id,
            carry_over_from_experiment_id=carry_over_from_experiment_id,
            dataset_version_id=dataset_version_id,
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            on_poll=on_poll,
            options=options,
        )

    async def _maybe_wait_column(
        self,
        dataset_id: str,
        started: Dict[str, Any],
        *,
        fallback_name: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        if not wait:
            return started
        col_ref = _column_ref_from_result(started, fallback_name=fallback_name)
        col = await self.wait_for_column(
            dataset_id,
            col_ref,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )
        rows: List[Dict[str, Any]] = []
        page_index = 0
        for _ in range(10_000):
            table = await self._t.raw(
                "GET",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/get-dataset-table/",
                query={"current_page_index": page_index, "page_size": 100},
                unwrap=None,
                options=options,
            )
            page_data = _unwrap_result(table)
            page_rows = _extract_column_rows(page_data, col, col_ref)
            rows.extend(page_rows)
            next_idx = _table_next_page_index(page_data, page_index, len(_extract_table_rows(page_data)))
            if next_idx is None:
                break
            page_index = next_idx
        return {
            **started,
            "column": col,
            "status": col.get("status"),
            "rows": rows,
        }

    async def run_prompt(
        self,
        dataset_id: str,
        *,
        name: str,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        output_format: str = "string",
        model_params: Optional[Mapping[str, Any]] = None,
        configuration: Optional[Mapping[str, Any]] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        body = _build_run_prompt_body(
            dataset_id,
            name=name,
            model=model,
            messages=messages,
            output_format=output_format,
            model_params=model_params,
            configuration=configuration,
            extra=extra,
        )
        started = _unwrap_result(
            await self._t.raw(
                "POST",
                "/model-hub/develops/add_run_prompt_column/",
                body=body,
                unwrap=None,
                options=options,
            )
        )
        return await self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=name,
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    async def run_prompt_for_rows(
        self,
        dataset_id: str = "",
        *,
        run_prompt_ids: Optional[Sequence[str]] = None,
        column_id: Optional[str] = None,
        row_ids: Sequence[str] = (),
        selected_all_rows: bool = False,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body = _build_run_prompt_for_rows_body(
            run_prompt_ids=run_prompt_ids,
            column_id=column_id,
            row_ids=row_ids,
            selected_all_rows=selected_all_rows,
            extra=extra,
        )
        return _unwrap_result(
            await self._t.raw(
                "POST",
                "/model-hub/run-prompt-for-rows/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    async def run_evaluation(
        self,
        dataset_id: str,
        *,
        name: str,
        template_id: Optional[str] = None,
        eval_template_id: Optional[str] = None,
        eval_template: Optional[str] = None,
        config: Optional[Mapping[str, Any]] = None,
        model: str = "",
        error_localizer: bool = False,
        run: bool = True,
        kb_id: Optional[str] = None,
        eval_type: Optional[str] = None,
        save_as_template: Optional[bool] = None,
        experiment_id: Optional[str] = None,
        composite_weight_overrides: Optional[Mapping[str, Any]] = None,
        pinned_version_id: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        body = _build_run_evaluation_body(
            name=name,
            template_id=template_id,
            eval_template_id=eval_template_id,
            eval_template=eval_template,
            config=config,
            model=model,
            error_localizer=error_localizer,
            run=run,
            kb_id=kb_id,
            eval_type=eval_type,
            save_as_template=save_as_template,
            experiment_id=experiment_id,
            composite_weight_overrides=composite_weight_overrides,
            pinned_version_id=pinned_version_id,
            extra=extra,
        )
        started = _unwrap_result(
            await self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/add_user_eval/",
                body=body,
                unwrap=None,
                options=options,
            )
        )
        return await self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=name,
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    async def evaluate_rows(
        self,
        dataset_id: str = "",
        *,
        user_eval_metric_ids: Optional[Sequence[str]] = None,
        eval_ids: Optional[Sequence[str]] = None,
        eval_id: Optional[str] = None,
        row_ids: Sequence[str] = (),
        selected_all_rows: bool = False,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        del dataset_id
        body = _build_evaluate_rows_body(
            user_eval_metric_ids=user_eval_metric_ids,
            eval_ids=eval_ids,
            eval_id=eval_id,
            row_ids=row_ids,
            selected_all_rows=selected_all_rows,
            extra=extra,
        )
        return _unwrap_result(
            await self._t.raw(
                "POST",
                "/model-hub/evaluate-rows/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    async def start_evals(
        self,
        dataset_id: str,
        *,
        user_eval_ids: Optional[Sequence[str]] = None,
        eval_ids: Optional[Sequence[str]] = None,
        experiment_id: Optional[str] = None,
        failed_only: Optional[bool] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body = _build_start_evals_body(
            user_eval_ids=user_eval_ids,
            eval_ids=eval_ids,
            experiment_id=experiment_id,
            failed_only=failed_only,
            extra=extra,
        )
        return _unwrap_result(
            await self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/start_evals_process/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    async def stop_eval(
        self,
        dataset_id: str,
        eval_id: str,
        *,
        experiment_id: Optional[str] = None,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if experiment_id is not None:
            body["experiment_id"] = experiment_id
        return _unwrap_result(
            await self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/stop_user_eval/{quote(eval_id, safe='')}/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    async def eval_stats(
        self, dataset_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        return _unwrap_result(
            await self._t.raw(
                "GET",
                f"/model-hub/dataset/{quote(dataset_id, safe='')}/eval-stats/",
                unwrap=None,
                options=options,
            )
        )

    async def _run_dynamic_column(
        self,
        dataset_id: str,
        path: str,
        source: Any,
        kind: str,
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        payload = await self._resolve_dynamic_column_refs(
            dataset_id, _normalize_dynamic_payload(source, kind), options=options
        )
        started = _unwrap_result(
            await self._t.raw("POST", path, body=payload, unwrap=None, options=options)
        )
        return await self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=_payload_fallback_name(payload),
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    async def run_api_column(
        self,
        dataset_id: str,
        source: Union[ApiSource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        return await self._run_dynamic_column(
            dataset_id,
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/add-api-column/",
            source,
            "api",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    async def run_vector_db_column(
        self,
        dataset_id: str,
        source: Union[VectorDBSource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        return await self._run_dynamic_column(
            dataset_id,
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/add_vector_db_column/",
            source,
            "vector_db",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    async def run_classify_column(
        self,
        dataset_id: str,
        source: Union[ClassifySource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        return await self._run_dynamic_column(
            dataset_id,
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/classify-column/",
            source,
            "classify",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    async def run_conditional_column(
        self,
        dataset_id: str,
        source: Union[ConditionalSource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        return await self._run_dynamic_column(
            dataset_id,
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/conditional-column/",
            source,
            "conditional",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    async def run_extract_json_column(
        self,
        dataset_id: str,
        source: Union[ExtractJsonSource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        return await self._run_dynamic_column(
            dataset_id,
            f"/model-hub/develops/{quote(dataset_id, safe='')}/extract-json-column/",
            source,
            "extract_json",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    async def run_extract_entities(
        self,
        dataset_id: str,
        source: Union[ExtractEntitiesSource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        return await self._run_dynamic_column(
            dataset_id,
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/extract-entities/",
            source,
            "extract_entities",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    async def run_code_column(
        self,
        dataset_id: str,
        source: Union[CodeSource, Mapping[str, Any]],
        *,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        return await self._run_dynamic_column(
            dataset_id,
            f"/model-hub/datasets/{quote(dataset_id, safe='')}/execute-code/",
            source,
            "code",
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    async def rerun_column(
        self,
        column_id: str,
        *,
        operation_type: Optional[str] = None,
        config: Optional[Mapping[str, Any]] = None,
        scope: str = "all",
        dataset_id: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        if row_ids is not None:
            # rerun-operation reruns a whole column by scope; it has no row selection.
            raise ValueError(
                "rerun_column cannot rerun selected rows; pass scope='all', 'changed' or 'failed' instead of row_ids"
            )
        resolved_op = operation_type
        if resolved_op is None and dataset_id:
            table = await self._t.raw(
                "GET",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/get-dataset-table/",
                query={"column_config_only": "true"},
                unwrap=None,
                options=options,
            )
            resolved_op = _infer_rerun_op_from_column(_find_column(table, column_id))
        if not resolved_op or resolved_op not in _VALID_RERUN_OPERATIONS:
            raise ValueError(
                f"operation_type is required and must be one of {sorted(_VALID_RERUN_OPERATIONS)}"
            )
        if scope not in _VALID_RERUN_SCOPES:
            raise ValueError(f"scope must be one of {sorted(_VALID_RERUN_SCOPES)}")
        body: Dict[str, Any] = {"operation_type": resolved_op, **extra}
        if scope != "all":
            # "all" is the server default; servers without `scope` refuse the field.
            body["scope"] = scope
        if config is not None:
            body["config"] = dict(config)
        started = _unwrap_result(
            await self._t.raw(
                "POST",
                f"/model-hub/columns/{quote(column_id, safe='')}/rerun-operation/",
                body=body,
                unwrap=None,
                options=options,
            )
        )
        target_dataset = dataset_id or str(started.get("dataset_id") or "")
        if wait and target_dataset:
            return await self._maybe_wait_column(
                target_dataset,
                started,
                fallback_name=column_id,
                wait=True,
                timeout=timeout,
                poll_interval=poll_interval,
                options=options,
                sleep_fn=sleep_fn,
            )
        return started

    async def run_optimization(
        self,
        dataset_id: str,
        *,
        name: Optional[str] = None,
        optimize_type: str = "PROMPT_TEMPLATE",
        model_config: Optional[Mapping[str, Any]] = None,
        column_id: Optional[str] = None,
        messages: Optional[Sequence[Mapping[str, Any]]] = None,
        user_eval_template_ids: Optional[Sequence[str]] = None,
        eval_ids: Optional[Sequence[str]] = None,
        user_eval_template_mapping: Optional[Mapping[str, Any]] = None,
        prompt_name: Optional[str] = None,
        prompt_template_id: Optional[str] = None,
        optimizer_algorithm: Optional[str] = None,
        optimizer_model_id: Optional[str] = None,
        optimizer_config: Optional[Mapping[str, Any]] = None,
        config: Optional[Mapping[str, Any]] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        path, body = _build_optimization_request(
            dataset_id,
            name=name,
            optimize_type=optimize_type,
            model_config=model_config,
            column_id=column_id,
            messages=messages,
            user_eval_template_ids=user_eval_template_ids,
            eval_ids=eval_ids,
            user_eval_template_mapping=user_eval_template_mapping,
            prompt_name=prompt_name,
            prompt_template_id=prompt_template_id,
            optimizer_algorithm=optimizer_algorithm,
            optimizer_model_id=optimizer_model_id,
            optimizer_config=optimizer_config,
            config=config,
            extra=extra,
        )
        started = _unwrap_result(
            await self._t.raw(
                "POST",
                path,
                body=body,
                unwrap=None,
                options=options,
            )
        )
        if wait:
            opt_id = str(started.get("id") or started.get("optimization_id") or "")
            if opt_id:
                final = await self.wait_for_optimization(
                    opt_id,
                    timeout=timeout,
                    poll_interval=poll_interval,
                    options=options,
                    sleep_fn=sleep_fn,
                )
                return {**started, **final}
        return started

    async def wait_for_column(
        self,
        dataset_id: str,
        column_name_or_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        """Poll a dataset column until its status reaches a terminal state."""
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        deadline = time.monotonic() + timeout
        while True:
            table = await self._t.raw(
                "GET",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/get-dataset-table/",
                query={"column_config_only": "true"},
                unwrap=None,
                options=options,
            )
            col = _find_column(table, column_name_or_id)
            if col is not None:
                status = str(col.get("status") or "").strip().lower()
                if status in COLUMN_TERMINAL:
                    return col
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"column '{column_name_or_id}' on dataset {dataset_id} did not finish within {timeout:g}s"
                )
            await sleep_fn(min(poll_interval, remaining))

    async def run_expression_column(
        self,
        dataset_id: str,
        *,
        name: Optional[str] = None,
        new_column_name: Optional[str] = None,
        expression: Optional[str] = None,
        expr: Optional[str] = None,
        reads: Optional[Sequence[str]] = None,
        dry_run: Optional[bool] = None,
        first_n_rows: Optional[int] = None,
        column_id: Optional[str] = None,
        scope: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        body, resolved_name = _build_expression_body(
            name=name,
            new_column_name=new_column_name,
            expression=expression,
            expr=expr,
            reads=reads,
            dry_run=dry_run,
            first_n_rows=first_n_rows,
            column_id=column_id,
            scope=scope,
            extra=extra,
        )
        started = _as_dict(
            await self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/add_expression_column/",
                body=body,
                unwrap=None,
                options=options,
            )
        )
        if dry_run:
            return started
        return await self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=resolved_name,
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            options=options,
            sleep_fn=sleep_fn,
        )

    async def compare(
        self,
        dataset_id: str,
        *,
        dataset_ids: Optional[Sequence[str]] = None,
        compare_dataset_ids: Optional[Sequence[str]] = None,
        base_column_name: str,
        compare_id: Optional[str] = None,
        page_size: Optional[int] = None,
        current_page_index: Optional[int] = None,
        dataset_info: Optional[Mapping[str, Any]] = None,
        common_column_names: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body = _build_compare_body(
            dataset_ids=dataset_ids,
            compare_dataset_ids=compare_dataset_ids,
            base_column_name=base_column_name,
            compare_id=compare_id,
            page_size=page_size,
            current_page_index=current_page_index,
            dataset_info=dataset_info,
            common_column_names=common_column_names,
            extra=extra,
        )
        return _as_dict(
            await self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/compare-datasets/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    async def compare_add_eval(
        self,
        dataset_id: str,
        *,
        options: Optional[RequestOptions] = None,
        **payload: Any,
    ) -> Dict[str, Any]:
        return _as_dict(
            await self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/compare-datasets/add-eval/",
                body=dict(payload),
                unwrap=None,
                options=options,
            )
        )

    async def compare_start_eval(
        self,
        dataset_id: str,
        *,
        options: Optional[RequestOptions] = None,
        **payload: Any,
    ) -> Dict[str, Any]:
        return _as_dict(
            await self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/compare-datasets/start-eval/",
                body=dict(payload),
                unwrap=None,
                options=options,
            )
        )

    async def stop_optimization(
        self, optimization_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        return _as_dict(
            await self._t.raw(
                "POST",
                f"/model-hub/dataset-optimization/{quote(optimization_id, safe='')}/stop/",
                body={},
                unwrap=None,
                options=options,
            )
        )

    async def wait_for_optimization(
        self,
        optimization_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        deadline = time.monotonic() + timeout
        while True:
            detail = _as_dict(
                await self._t.raw(
                    "GET",
                    f"/model-hub/dataset-optimization/{quote(optimization_id, safe='')}/",
                    unwrap=None,
                    options=options,
                )
            )
            status = str(detail.get("status") or detail.get("state") or "").strip().lower()
            if status in COLUMN_TERMINAL:
                return detail
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"optimization {optimization_id} did not finish within {timeout:g}s"
                )
            await sleep_fn(min(poll_interval, remaining))

    async def run_agent_graph(
        self,
        graph_id: str,
        *,
        row_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = dict(extra)
        if row_ids is not None:
            body["row_ids"] = as_list(row_ids)
        return _as_dict(
            await self._t.raw(
                "POST",
                f"/agent-playground/graphs/{quote(graph_id, safe='')}/dataset/execute/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    async def run_eval_dag(
        self,
        template_id: str,
        *,
        dataset_id: str,
        mapping: Optional[Mapping[str, Any]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"dataset_id": dataset_id, **extra}
        if mapping is not None:
            body["mapping"] = dict(mapping)
        return _as_dict(
            await self._t.raw(
                "POST",
                f"/model-hub/eval-templates/{quote(template_id, safe='')}/dag/runs/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    async def score_run_remote(
        self,
        template_id: str,
        *,
        run_id: str,
        row_ids: Optional[Sequence[str]] = None,
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"run_id": run_id, **extra}
        if row_ids is not None:
            body["row_ids"] = as_list(row_ids)
        return _as_dict(
            await self._t.raw(
                "POST",
                f"/model-hub/eval-templates/{quote(template_id, safe='')}/remote/score-run/",
                body=body,
                unwrap=None,
                options=options,
            )
        )

    async def get_remote_score_job(
        self,
        template_id_or_job_id: str,
        job_id: Optional[str] = None,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        resolved_job_id = _resolve_remote_job_id(template_id_or_job_id, job_id)
        return _as_dict(
            await self._t.raw(
                "GET",
                f"/model-hub/eval-templates/remote/jobs/{quote(resolved_job_id, safe='')}/",
                unwrap=None,
                options=options,
            )
        )

    async def wait_for_remote_score_job(
        self,
        template_id_or_job_id: str,
        job_id: Optional[str] = None,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        resolved_job_id = _resolve_remote_job_id(template_id_or_job_id, job_id)
        deadline = time.monotonic() + timeout
        while True:
            job = await self.get_remote_score_job(resolved_job_id, options=options)
            status = str(job.get("status") or job.get("state") or "").strip().lower()
            if status in COLUMN_TERMINAL:
                return job
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"remote score job {resolved_job_id} did not finish within {timeout:g}s"
                )
            await sleep_fn(min(poll_interval, remaining))

    async def wait_for_simulation_execution(
        self,
        execution_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Dict[str, Any]:
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        deadline = time.monotonic() + timeout
        while True:
            detail = _as_dict(
                await self._t.raw(
                    "GET",
                    f"/simulate/test-executions/{quote(execution_id, safe='')}/",
                    unwrap=None,
                    options=options,
                )
            )
            status = str(detail.get("status") or detail.get("state") or "").strip().lower()
            if status in COLUMN_TERMINAL:
                return detail
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"simulation execution {execution_id} did not finish within {timeout:g}s"
                )
            await sleep_fn(min(poll_interval, remaining))

    async def create_version_evaluation(
        self,
        *,
        options: Optional[RequestOptions] = None,
        **payload: Any,
    ) -> Dict[str, Any]:
        return _as_dict(
            await self._t.raw(
                "POST",
                "/model-hub/version-evaluations/",
                body=dict(payload),
                unwrap=None,
                options=options,
            )
        )

    async def get_version_evaluation(
        self, eval_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        return _as_dict(
            await self._t.raw(
                "GET",
                f"/model-hub/version-evaluations/{quote(eval_id, safe='')}/",
                unwrap=None,
                options=options,
            )
        )

    async def version_evaluation_verdicts(
        self, eval_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        return _as_dict(
            await self._t.raw(
                "GET",
                f"/model-hub/version-evaluations/{quote(eval_id, safe='')}/verdicts/",
                unwrap=None,
                options=options,
            )
        )

    async def cancel_version_evaluation(
        self, eval_id: str, *, options: Optional[RequestOptions] = None
    ) -> Dict[str, Any]:
        return _as_dict(
            await self._t.raw(
                "POST",
                f"/model-hub/version-evaluations/{quote(eval_id, safe='')}/cancel/",
                body={},
                unwrap=None,
                options=options,
            )
        )


__all__ = [
    "ApiSource",
    "AsyncDatasets",
    "COLUMN_TERMINAL",
    "ClassifySource",
    "CodeSource",
    "ConditionalSource",
    "Datasets",
    "ExtractEntitiesSource",
    "ExtractJsonSource",
    "VectorDBSource",
]
