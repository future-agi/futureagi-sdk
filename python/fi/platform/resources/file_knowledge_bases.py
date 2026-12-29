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
from typing import List

from .. import _operations as _ops
from .. import models
from .._transport import FileInput, NotGiven, RequestOptions, NOT_GIVEN
from .base import AsyncFileKnowledgeBasesResource, FileKnowledgeBasesResource


class FileKnowledgeBases(FileKnowledgeBasesResource):
    """`client.file_knowledge_bases`: every generated `file_knowledge_bases.*` method, plus the hand-written additions in this module."""

    def create(self, *, name: str, files: List[FileInput] | None | NotGiven = NOT_GIVEN, extra_query=None, extra_body=None, options: RequestOptions | None = None) -> models.LegacyKnowledgeBaseCreateResult:
        op = _ops.OP_FILE_KNOWLEDGE_BASES_CREATE if files not in (None, NOT_GIVEN, []) else replace(_ops.OP_FILE_KNOWLEDGE_BASES_CREATE, multipart=False)
        upload = {"file": files} if files not in (None, NOT_GIVEN, []) else None
        return self._t.call(op, path=None, query={**(extra_query or {})}, body={"name": name, **(extra_body or {})}, files=upload, model=models.LegacyKnowledgeBaseCreateResult, options=options)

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

    async def update(self, *, kb_id: str, name: str | None | NotGiven = NOT_GIVEN, files: List[FileInput] | None | NotGiven = NOT_GIVEN, extra_query=None, extra_body=None, options: RequestOptions | None = None) -> models.LegacyKnowledgeBaseMutationResult:
        op = _ops.OP_FILE_KNOWLEDGE_BASES_UPDATE if files not in (None, NOT_GIVEN, []) else replace(_ops.OP_FILE_KNOWLEDGE_BASES_UPDATE, multipart=False)
        upload = {"file": files} if files not in (None, NOT_GIVEN, []) else None
        return await self._t.acall(op, path=None, query={**(extra_query or {})}, body={"kb_id": kb_id, "name": name, **(extra_body or {})}, files=upload, model=models.LegacyKnowledgeBaseMutationResult, options=options)
