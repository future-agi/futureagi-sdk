"""Hand-written additions to `client.file_knowledge_bases`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
regeneration. The generated methods live in `fi.platform.resources.base`.

    class Datasets(DatasetsResource):
        def get_by_name(self, name: str):
            ...                                     # compose generated methods, or
            return self._t.raw("GET", "/some/path/")  # call an endpoint the catalog lacks
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict, List

from .. import _operations as _ops
from .. import models
from .._transport import FileInput, NotGiven, RequestOptions, NOT_GIVEN
from .base import AsyncFileKnowledgeBasesResource, FileKnowledgeBasesResource

_DEFAULT_KB_PAGE_SIZE = 100
_MAX_KB_PAGES = 1000


def _kb_page_rows(page: Any) -> List[Any]:
    rows = page.get("table_data") if isinstance(page, dict) else getattr(page, "table_data", None)
    return list(rows) if isinstance(rows, list) else []


def _kb_page_total(page: Any) -> int | None:
    total = page.get("total_rows") if isinstance(page, dict) else getattr(page, "total_rows", None)
    return total if isinstance(total, int) else None


def _kb_row_id(row: Any) -> str | None:
    if isinstance(row, dict):
        raw = row.get("id")
    else:
        raw = getattr(row, "id", None)
    return str(raw) if raw not in (None, "") else None


def _merge_kb_pages(first_page: Any, all_rows: List[Any], total_rows: int | None) -> Any:
    resolved_total = total_rows if total_rows is not None else len(all_rows)
    if isinstance(first_page, models.LegacyKnowledgeBaseTableResult):
        return first_page.model_copy(update={"table_data": all_rows, "total_rows": resolved_total})
    if isinstance(first_page, dict):
        return {**first_page, "table_data": all_rows, "total_rows": resolved_total}
    return first_page


class FileKnowledgeBases(FileKnowledgeBasesResource):
    """`client.file_knowledge_bases`: every generated `file_knowledge_bases.*` method, plus the hand-written additions in this module."""

    def create(self, *, name: str, files: List[FileInput] | None | NotGiven = NOT_GIVEN, extra_query=None, extra_body=None, options: RequestOptions | None = None) -> models.LegacyKnowledgeBaseCreateResult:
        op = _ops.OP_FILE_KNOWLEDGE_BASES_CREATE if files not in (None, NOT_GIVEN, []) else replace(_ops.OP_FILE_KNOWLEDGE_BASES_CREATE, multipart=False)
        upload = {"file": files} if files not in (None, NOT_GIVEN, []) else None
        return self._t.call(op, path=None, query={**(extra_query or {})}, body={"name": name, **(extra_body or {})}, files=upload, model=models.LegacyKnowledgeBaseCreateResult, options=options)

    def list(self, *, extra_query: Dict[str, Any] | None = None, options: RequestOptions | None = None) -> models.LegacyKnowledgeBaseTableResult:
        """List all file knowledge bases of the workspace as a table, paginating through every page."""
        base_query = dict(extra_query or {})
        if "page_number" in base_query:
            return self._t.call(_ops.OP_FILE_KNOWLEDGE_BASES_LIST, path=None, query=base_query, body=None, model=models.LegacyKnowledgeBaseTableResult, options=options)
        raw_page_size = base_query.get("page_size", _DEFAULT_KB_PAGE_SIZE)
        page_size = int(raw_page_size) if isinstance(raw_page_size, int) and raw_page_size >= 1 else _DEFAULT_KB_PAGE_SIZE
        first_page: Any = None
        all_rows: List[Any] = []
        seen_ids: set[str] = set()
        total_rows: int | None = None
        pages_fetched = 0
        for page_number in range(_MAX_KB_PAGES):
            page = self._t.call(
                _ops.OP_FILE_KNOWLEDGE_BASES_LIST,
                path=None,
                query={**base_query, "page_number": page_number, "page_size": page_size},
                body=None,
                model=models.LegacyKnowledgeBaseTableResult,
                options=options,
            )
            pages_fetched += 1
            if first_page is None:
                first_page = page
            page_rows = _kb_page_rows(page)
            page_total = _kb_page_total(page)
            if page_total is not None:
                total_rows = page_total
            if not page_rows:
                break
            added = 0
            for row in page_rows:
                rid = _kb_row_id(row)
                if rid is not None:
                    if rid in seen_ids:
                        continue
                    seen_ids.add(rid)
                all_rows.append(row)
                added += 1
            if added == 0:
                break
            if total_rows is not None:
                if len(all_rows) >= total_rows:
                    break
            elif len(page_rows) < page_size:
                break
        if pages_fetched <= 1:
            return first_page
        return _merge_kb_pages(first_page, all_rows, total_rows)

    def update(self, *, kb_id: str, name: str | None | NotGiven = NOT_GIVEN, files: List[FileInput] | None | NotGiven = NOT_GIVEN, extra_query=None, extra_body=None, options: RequestOptions | None = None) -> models.LegacyKnowledgeBaseMutationResult:
        op = _ops.OP_FILE_KNOWLEDGE_BASES_UPDATE if files not in (None, NOT_GIVEN, []) else replace(_ops.OP_FILE_KNOWLEDGE_BASES_UPDATE, multipart=False)
        upload = {"file": files} if files not in (None, NOT_GIVEN, []) else None
        return self._t.call(op, path=None, query={**(extra_query or {})}, body={"kb_id": kb_id, "name": name, **(extra_body or {})}, files=upload, model=models.LegacyKnowledgeBaseMutationResult, options=options)


class AsyncFileKnowledgeBases(AsyncFileKnowledgeBasesResource):
    """`client.file_knowledge_bases` for `AsyncClient`: the same methods as `FileKnowledgeBases`, awaited."""

    async def create(self, *, name: str, files: List[FileInput] | None | NotGiven = NOT_GIVEN, extra_query=None, extra_body=None, options: RequestOptions | None = None) -> models.LegacyKnowledgeBaseCreateResult:
        op = _ops.OP_FILE_KNOWLEDGE_BASES_CREATE if files not in (None, NOT_GIVEN, []) else replace(_ops.OP_FILE_KNOWLEDGE_BASES_CREATE, multipart=False)
        upload = {"file": files} if files not in (None, NOT_GIVEN, []) else None
        return await self._t.acall(op, path=None, query={**(extra_query or {})}, body={"name": name, **(extra_body or {})}, files=upload, model=models.LegacyKnowledgeBaseCreateResult, options=options)

    async def list(self, *, extra_query: Dict[str, Any] | None = None, options: RequestOptions | None = None) -> models.LegacyKnowledgeBaseTableResult:
        """List all file knowledge bases of the workspace as a table, paginating through every page."""
        base_query = dict(extra_query or {})
        if "page_number" in base_query:
            return await self._t.acall(_ops.OP_FILE_KNOWLEDGE_BASES_LIST, path=None, query=base_query, body=None, model=models.LegacyKnowledgeBaseTableResult, options=options)
        raw_page_size = base_query.get("page_size", _DEFAULT_KB_PAGE_SIZE)
        page_size = int(raw_page_size) if isinstance(raw_page_size, int) and raw_page_size >= 1 else _DEFAULT_KB_PAGE_SIZE
        first_page: Any = None
        all_rows: List[Any] = []
        seen_ids: set[str] = set()
        total_rows: int | None = None
        pages_fetched = 0
        for page_number in range(_MAX_KB_PAGES):
            page = await self._t.acall(
                _ops.OP_FILE_KNOWLEDGE_BASES_LIST,
                path=None,
                query={**base_query, "page_number": page_number, "page_size": page_size},
                body=None,
                model=models.LegacyKnowledgeBaseTableResult,
                options=options,
            )
            pages_fetched += 1
            if first_page is None:
                first_page = page
            page_rows = _kb_page_rows(page)
            page_total = _kb_page_total(page)
            if page_total is not None:
                total_rows = page_total
            if not page_rows:
                break
            added = 0
            for row in page_rows:
                rid = _kb_row_id(row)
                if rid is not None:
                    if rid in seen_ids:
                        continue
                    seen_ids.add(rid)
                all_rows.append(row)
                added += 1
            if added == 0:
                break
            if total_rows is not None:
                if len(all_rows) >= total_rows:
                    break
            elif len(page_rows) < page_size:
                break
        if pages_fetched <= 1:
            return first_page
        return _merge_kb_pages(first_page, all_rows, total_rows)

    async def update(self, *, kb_id: str, name: str | None | NotGiven = NOT_GIVEN, files: List[FileInput] | None | NotGiven = NOT_GIVEN, extra_query=None, extra_body=None, options: RequestOptions | None = None) -> models.LegacyKnowledgeBaseMutationResult:
        op = _ops.OP_FILE_KNOWLEDGE_BASES_UPDATE if files not in (None, NOT_GIVEN, []) else replace(_ops.OP_FILE_KNOWLEDGE_BASES_UPDATE, multipart=False)
        upload = {"file": files} if files not in (None, NOT_GIVEN, []) else None
        return await self._t.acall(op, path=None, query={**(extra_query or {})}, body={"kb_id": kb_id, "name": name, **(extra_body or {})}, files=upload, model=models.LegacyKnowledgeBaseMutationResult, options=options)
