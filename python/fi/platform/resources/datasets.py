"""Hand-written additions to `client.datasets`.

Exposes typed column-run sources and native methods for every dataset run option:
experiments, prompt columns, selected-row prompt/eval runs, evaluation runs,
API/webhook columns, vector DB retrieval columns, classification, conditional,
JSON extraction, entity extraction, column reruns, optimization, and column polling.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Union, cast
from urllib.parse import quote

from .. import _operations as _ops
from .. import models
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


@dataclass(frozen=True)
class ApiSource:
    """Typed source for adding an API / webhook column run to a dataset."""

    column_name: str
    url: str
    method: str = "POST"
    headers: Dict[str, str] = field(default_factory=dict)
    body: Optional[Dict[str, Any]] = None
    output_path: Optional[str] = None
    timeout_seconds: Optional[float] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "name": self.column_name,
            "url": self.url,
            "method": self.method.upper(),
            "headers": dict(self.headers),
        }
        if self.body is not None:
            payload["body"] = dict(self.body)
        if self.output_path is not None:
            payload["output_path"] = self.output_path
        if self.timeout_seconds is not None:
            payload["timeout_seconds"] = self.timeout_seconds
        return payload


@dataclass(frozen=True)
class VectorDBSource:
    """Typed source for adding a Vector DB retrieval column run to a dataset."""

    column_name: str
    vector_db_id: str
    query_column: str
    top_k: int = 5
    filters: Optional[Dict[str, Any]] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "name": self.column_name,
            "vector_db_id": self.vector_db_id,
            "query_column": self.query_column,
            "top_k": self.top_k,
        }
        if self.filters is not None:
            payload["filters"] = dict(self.filters)
        return payload


@dataclass(frozen=True)
class ClassifySource:
    """Typed source for adding a classification column run to a dataset."""

    column_name: str
    input_column: str
    labels: Sequence[str]
    model: str
    instructions: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "name": self.column_name,
            "input_column": self.input_column,
            "labels": list(self.labels),
            "model": self.model,
        }
        if self.instructions is not None:
            payload["instructions"] = self.instructions
        return payload


@dataclass(frozen=True)
class ConditionalSource:
    """Typed source for adding a conditional expression column run to a dataset."""

    column_name: str
    conditions: Sequence[Dict[str, Any]]
    default_value: Any = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "name": self.column_name,
            "conditions": [dict(c) for c in self.conditions],
        }
        if self.default_value is not None:
            payload["default_value"] = self.default_value
        return payload


@dataclass(frozen=True)
class ExtractJsonSource:
    """Typed source for extracting JSON fields from a dataset column."""

    column_name: str
    input_column: str
    json_path: Optional[str] = None
    schema: Optional[Dict[str, Any]] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "name": self.column_name,
            "input_column": self.input_column,
        }
        if self.json_path is not None:
            payload["json_path"] = self.json_path
        if self.schema is not None:
            payload["schema"] = dict(self.schema)
        return payload


@dataclass(frozen=True)
class ExtractEntitiesSource:
    """Typed source for extracting named entities from a dataset column."""

    column_name: str
    input_column: str
    entities: Sequence[str]
    model: Optional[str] = None

    def to_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "name": self.column_name,
            "input_column": self.input_column,
            "entities": list(self.entities),
        }
        if self.model is not None:
            payload["model"] = self.model
        return payload


def _to_payload(source: Any) -> Dict[str, Any]:
    if hasattr(source, "to_payload"):
        return source.to_payload()
    if isinstance(source, Mapping):
        return dict(source)
    raise TypeError(f"Unsupported dataset column source: {type(source).__name__}")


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


def _extract_table_rows(data: Mapping[str, Any]) -> List[Any]:
    for key in ("table", "rows", "data", "items"):
        val = data.get(key)
        if isinstance(val, list):
            return val
    return []


def _table_next_page_index(data: Mapping[str, Any], current_page: int, page_row_count: int) -> Optional[int]:
    if page_row_count <= 0:
        return None
    meta = data.get("metadata") if isinstance(data.get("metadata"), Mapping) else {}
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


def _extract_column_rows(table_payload: Any, col: Optional[Mapping[str, Any]], fallback_ref: str) -> List[Dict[str, Any]]:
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
    for key in ("column_id", "eval_id", "id", "name", "column_name"):
        val = result.get(key)
        if val not in (None, ""):
            return str(val)
    return str(fallback_name or "")


def _parse_prompt_stats(data: Any, strict: bool) -> models.DatasetRunPromptStatsResult:
    """Validate dataset prompt stats while accepting nullable `avg_time` when no prompt runs completed."""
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

    def run_experiment(
        self,
        dataset_id: str,
        *,
        name: str,
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput],
        experiment_type: ExperimentType = "llm",
        column_id: Optional[str] = None,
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
        prompt_config: Dict[str, Any] = {
            "model": model,
            "messages": [dict(m) for m in messages],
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
        body: Dict[str, Any] = {
            "dataset_id": dataset_id,
            "name": name,
            "config": prompt_config,
        }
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
        ids = list(run_prompt_ids) if run_prompt_ids is not None else ([column_id] if column_id else [])
        if not ids:
            raise ValueError("run_prompt_ids (or column_id) is required")
        body: Dict[str, Any] = {
            "run_prompt_ids": ids,
            "row_ids": list(row_ids),
            "selected_all_rows": bool(selected_all_rows),
            **extra,
        }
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
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        resolved_template_id = template_id or eval_template_id or eval_template
        body: Dict[str, Any] = {
            "name": name,
            "config": dict(config or {}),
            "model": model,
            "error_localizer": error_localizer,
            "run": bool(run),
            **extra,
        }
        if resolved_template_id is not None:
            body["template_id"] = resolved_template_id
        if kb_id is not None:
            body["kb_id"] = kb_id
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
        dataset_id: str,
        *,
        eval_id: str,
        row_ids: Sequence[str],
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "dataset_id": dataset_id,
            "eval_id": eval_id,
            "row_ids": list(row_ids),
            **extra,
        }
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
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {**extra}
        resolved_ids = user_eval_ids if user_eval_ids is not None else eval_ids
        if resolved_ids is not None:
            body["user_eval_ids"] = list(resolved_ids)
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
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return _unwrap_result(
            self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/stop_user_eval/{quote(eval_id, safe='')}/",
                body={},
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
        payload = _to_payload(source)
        started = _unwrap_result(
            self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/add-api-column/",
                body=payload,
                unwrap=None,
                options=options,
            )
        )
        return self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=str(payload.get("name") or ""),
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
        payload = _to_payload(source)
        started = _unwrap_result(
            self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/add_vector_db_column/",
                body=payload,
                unwrap=None,
                options=options,
            )
        )
        return self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=str(payload.get("name") or ""),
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
        payload = _to_payload(source)
        started = _unwrap_result(
            self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/classify-column/",
                body=payload,
                unwrap=None,
                options=options,
            )
        )
        return self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=str(payload.get("name") or ""),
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
        payload = _to_payload(source)
        started = _unwrap_result(
            self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/conditional-column/",
                body=payload,
                unwrap=None,
                options=options,
            )
        )
        return self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=str(payload.get("name") or ""),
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
        payload = _to_payload(source)
        started = _unwrap_result(
            self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/extract-json-column/",
                body=payload,
                unwrap=None,
                options=options,
            )
        )
        return self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=str(payload.get("name") or ""),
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
        payload = _to_payload(source)
        started = _unwrap_result(
            self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/extract-entities/",
                body=payload,
                unwrap=None,
                options=options,
            )
        )
        return self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=str(payload.get("name") or ""),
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
        dataset_id: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {**extra}
        if row_ids is not None:
            body["row_ids"] = list(row_ids)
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
        prompt_template_id: Optional[str] = None,
        eval_ids: Optional[Sequence[str]] = None,
        config: Optional[Mapping[str, Any]] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"dataset_id": dataset_id, **extra}
        if prompt_template_id is not None:
            body["prompt_template_id"] = prompt_template_id
        if eval_ids is not None:
            body["eval_ids"] = list(eval_ids)
        if config is not None:
            body["config"] = dict(config)
        started = _unwrap_result(
            self._t.raw(
                "POST",
                "/model-hub/optimisation/create/",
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

    # --- D3 (Expression / Code), D6 (Compare), D7 (Optimization Stop/Wait), X2-X5, X7 ---

    def run_expression_column(
        self,
        dataset_id: str,
        *,
        name: str,
        expression: str,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Add and evaluate an expression column on a dataset (D3)."""
        started = _as_dict(
            self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/add_expression_column/",
                body={"name": name, "expression": expression, **extra},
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

    def compare(
        self,
        dataset_id: str,
        *,
        compare_dataset_ids: Sequence[str],
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Compare datasets (D6)."""
        return _as_dict(
            self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/compare-datasets/",
                body={"compare_dataset_ids": list(compare_dataset_ids), **extra},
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
            body["row_ids"] = list(row_ids)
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
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Start a remote scorer job against a run (X4)."""
        return _as_dict(
            self._t.raw(
                "POST",
                f"/model-hub/eval-templates/{quote(template_id, safe='')}/remote/score-run/",
                body={"run_id": run_id, **extra},
                unwrap=None,
                options=options,
            )
        )

    def get_remote_score_job(
        self,
        template_id: str,
        job_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Fetch status/result of a remote scorer job (X4)."""
        return _as_dict(
            self._t.raw(
                "GET",
                f"/model-hub/eval-templates/{quote(template_id, safe='')}/remote/jobs/{quote(job_id, safe='')}/",
                unwrap=None,
                options=options,
            )
        )

    def wait_for_remote_score_job(
        self,
        template_id: str,
        job_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """Poll a remote scorer job until it reaches a terminal state (X4)."""
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        deadline = time.monotonic() + timeout
        while True:
            job = self.get_remote_score_job(template_id, job_id, options=options)
            status = str(job.get("status") or job.get("state") or "").strip().lower()
            if status in COLUMN_TERMINAL:
                return job
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"remote score job {job_id} did not finish within {timeout:g}s"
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
                    f"/simulate/executions/{quote(execution_id, safe='')}/",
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
    """`client.datasets` for `AsyncClient`: async native dataset-run options."""

    _children: Dict[str, type] = {**AsyncDatasetsResource._children, "prompts": AsyncDatasetsPrompts}

    async def run_experiment(
        self,
        dataset_id: str,
        *,
        name: str,
        sources: Sequence[ExperimentSource],
        evaluations: Sequence[ExperimentEvalInput],
        experiment_type: ExperimentType = "llm",
        column_id: Optional[str] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        on_poll: Optional[Callable[[AsyncExperimentRun], None]] = None,
        options: Optional[RequestOptions] = None,
    ) -> AsyncExperimentRun:
        return await AsyncExperiments(self._t).run(
            name=name,
            dataset_id=dataset_id,
            sources=sources,
            evaluations=evaluations,
            experiment_type=experiment_type,
            column_id=column_id,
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
        prompt_config: Dict[str, Any] = {
            "model": model,
            "messages": [dict(m) for m in messages],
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
        body: Dict[str, Any] = {
            "dataset_id": dataset_id,
            "name": name,
            "config": prompt_config,
        }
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
        ids = list(run_prompt_ids) if run_prompt_ids is not None else ([column_id] if column_id else [])
        if not ids:
            raise ValueError("run_prompt_ids (or column_id) is required")
        body: Dict[str, Any] = {
            "run_prompt_ids": ids,
            "row_ids": list(row_ids),
            "selected_all_rows": bool(selected_all_rows),
            **extra,
        }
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
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        resolved_template_id = template_id or eval_template_id or eval_template
        body: Dict[str, Any] = {
            "name": name,
            "config": dict(config or {}),
            "model": model,
            "error_localizer": error_localizer,
            "run": bool(run),
            **extra,
        }
        if resolved_template_id is not None:
            body["template_id"] = resolved_template_id
        if kb_id is not None:
            body["kb_id"] = kb_id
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
        dataset_id: str,
        *,
        eval_id: str,
        row_ids: Sequence[str],
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "dataset_id": dataset_id,
            "eval_id": eval_id,
            "row_ids": list(row_ids),
            **extra,
        }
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
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {**extra}
        resolved_ids = user_eval_ids if user_eval_ids is not None else eval_ids
        if resolved_ids is not None:
            body["user_eval_ids"] = list(resolved_ids)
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
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return _unwrap_result(
            await self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/stop_user_eval/{quote(eval_id, safe='')}/",
                body={},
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
        payload = _to_payload(source)
        started = _unwrap_result(
            await self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/add-api-column/",
                body=payload,
                unwrap=None,
                options=options,
            )
        )
        return await self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=str(payload.get("name") or ""),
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
        payload = _to_payload(source)
        started = _unwrap_result(
            await self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/add_vector_db_column/",
                body=payload,
                unwrap=None,
                options=options,
            )
        )
        return await self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=str(payload.get("name") or ""),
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
        payload = _to_payload(source)
        started = _unwrap_result(
            await self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/classify-column/",
                body=payload,
                unwrap=None,
                options=options,
            )
        )
        return await self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=str(payload.get("name") or ""),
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
        payload = _to_payload(source)
        started = _unwrap_result(
            await self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/conditional-column/",
                body=payload,
                unwrap=None,
                options=options,
            )
        )
        return await self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=str(payload.get("name") or ""),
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
        payload = _to_payload(source)
        started = _unwrap_result(
            await self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/extract-json-column/",
                body=payload,
                unwrap=None,
                options=options,
            )
        )
        return await self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=str(payload.get("name") or ""),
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
        payload = _to_payload(source)
        started = _unwrap_result(
            await self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/extract-entities/",
                body=payload,
                unwrap=None,
                options=options,
            )
        )
        return await self._maybe_wait_column(
            dataset_id,
            started,
            fallback_name=str(payload.get("name") or ""),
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
        dataset_id: Optional[str] = None,
        row_ids: Optional[Sequence[str]] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {**extra}
        if row_ids is not None:
            body["row_ids"] = list(row_ids)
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
        prompt_template_id: Optional[str] = None,
        eval_ids: Optional[Sequence[str]] = None,
        config: Optional[Mapping[str, Any]] = None,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"dataset_id": dataset_id, **extra}
        if prompt_template_id is not None:
            body["prompt_template_id"] = prompt_template_id
        if eval_ids is not None:
            body["eval_ids"] = list(eval_ids)
        if config is not None:
            body["config"] = dict(config)
        started = _unwrap_result(
            await self._t.raw(
                "POST",
                "/model-hub/optimisation/create/",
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
        name: str,
        expression: str,
        wait: bool = False,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        **extra: Any,
    ) -> Dict[str, Any]:
        started = _as_dict(
            await self._t.raw(
                "POST",
                f"/model-hub/develops/{quote(dataset_id, safe='')}/add_expression_column/",
                body={"name": name, "expression": expression, **extra},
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

    async def compare(
        self,
        dataset_id: str,
        *,
        compare_dataset_ids: Sequence[str],
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        return _as_dict(
            await self._t.raw(
                "POST",
                f"/model-hub/datasets/{quote(dataset_id, safe='')}/compare-datasets/",
                body={"compare_dataset_ids": list(compare_dataset_ids), **extra},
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
            body["row_ids"] = list(row_ids)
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
        options: Optional[RequestOptions] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        return _as_dict(
            await self._t.raw(
                "POST",
                f"/model-hub/eval-templates/{quote(template_id, safe='')}/remote/score-run/",
                body={"run_id": run_id, **extra},
                unwrap=None,
                options=options,
            )
        )

    async def get_remote_score_job(
        self,
        template_id: str,
        job_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        return _as_dict(
            await self._t.raw(
                "GET",
                f"/model-hub/eval-templates/{quote(template_id, safe='')}/remote/jobs/{quote(job_id, safe='')}/",
                unwrap=None,
                options=options,
            )
        )

    async def wait_for_remote_score_job(
        self,
        template_id: str,
        job_id: str,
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
            job = await self.get_remote_score_job(template_id, job_id, options=options)
            status = str(job.get("status") or job.get("state") or "").strip().lower()
            if status in COLUMN_TERMINAL:
                return job
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"remote score job {job_id} did not finish within {timeout:g}s"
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
                    f"/simulate/executions/{quote(execution_id, safe='')}/",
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
    "ConditionalSource",
    "Datasets",
    "ExtractEntitiesSource",
    "ExtractJsonSource",
    "VectorDBSource",
]
