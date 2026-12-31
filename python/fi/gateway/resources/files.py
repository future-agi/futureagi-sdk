"""Files resource — file management with full AgentCC integration."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlencode

from fi.gateway._agentcc_params import (
    build_extra_headers,
    collect_agentcc_params,
    merge_session_headers,
)
from fi.gateway._base_client import RequestOptions
from fi.gateway._constants import NOT_GIVEN
from fi.gateway._utils import path_segment
from fi.gateway.types.files import FileDeleted, FileList, FileObject
from fi.gateway._uploads import open_upload


def _list_url(purpose: str | None) -> str:
    """The route of the files of one purpose. A purpose that is already escaped (``a%20b``) is sent as given."""
    if purpose is None:
        return "/v1/files"
    if re.search("%[0-9A-Fa-f]{2}", str(purpose)):
        return f"/v1/files?purpose={purpose}"
    return f"/v1/files?{urlencode({'purpose': purpose})}"


class Files:
    """Sync files resource."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def create(
        self,
        *,
        file: Any,
        purpose: str,
        # AgentCC-specific params
        session_id: Any = NOT_GIVEN,
        trace_id: Any = NOT_GIVEN,
        request_metadata: Any = NOT_GIVEN,
        properties: dict[str, str] | None = None,
        user_id: str | None = None,
        request_id: str | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: Any = NOT_GIVEN,
    ) -> FileObject:
        """Upload a file. ``file`` is a ``pathlib.Path``, an open binary file, the content as bytes or text, or
        ``(name, content)``. Text is the content, also when it is the path of a file; that logs a warning."""
        agentcc_params = collect_agentcc_params(
            session_id=session_id, trace_id=trace_id,
            request_metadata=request_metadata,
        )

        extra_hdrs = build_extra_headers(
            extra_headers=extra_headers, properties=properties,
            user_id=user_id, request_id=request_id,
        )
        extra_hdrs = merge_session_headers(self._client, extra_hdrs, agentcc_params)

        from fi.gateway._utils import parse_timeout

        # Each upload the gateway receives is stored as a new file, so a failure after the
        # request went out is raised rather than retried.
        opts = RequestOptions(
            method="POST",
            url="/v1/files",
            headers=extra_hdrs,
            timeout=parse_timeout(timeout) if timeout is not NOT_GIVEN else None,
            idempotent=False,
        )
        opts.body = {"purpose": purpose}
        opts.files = {"file": file}
        with open_upload(opts):
            return self._client._get_base_client()._request_with_retry(opts, FileObject, agentcc_params)

    def list(
        self,
        *,
        purpose: str | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: Any = NOT_GIVEN,
    ) -> FileList:
        from fi.gateway._utils import parse_timeout

        opts = RequestOptions(
            method="GET",
            url=_list_url(purpose),
            headers=extra_headers or {},
            timeout=parse_timeout(timeout) if timeout is not NOT_GIVEN else None,
        )
        return self._client._get_base_client()._request_with_retry(opts, FileList)

    def retrieve(
        self,
        file_id: str,
        *,
        extra_headers: dict[str, str] | None = None,
        timeout: Any = NOT_GIVEN,
    ) -> FileObject:
        from fi.gateway._utils import parse_timeout

        opts = RequestOptions(
            method="GET",
            url=f"/v1/files/{path_segment(file_id, 'file_id')}",
            headers=extra_headers or {},
            timeout=parse_timeout(timeout) if timeout is not NOT_GIVEN else None,
        )
        return self._client._get_base_client()._request_with_retry(opts, FileObject)

    def content(
        self,
        file_id: str,
        *,
        extra_headers: dict[str, str] | None = None,
        timeout: Any = NOT_GIVEN,
    ) -> bytes:
        from fi.gateway._utils import parse_timeout

        opts = RequestOptions(
            method="GET",
            url=f"/v1/files/{path_segment(file_id, 'file_id')}/content",
            may_answer_html=True,
            headers=extra_headers or {},
            timeout=parse_timeout(timeout) if timeout is not NOT_GIVEN else None,
        )
        return self._client._get_base_client()._request_raw_with_retry(opts)

    def delete(
        self,
        file_id: str,
        *,
        extra_headers: dict[str, str] | None = None,
        timeout: Any = NOT_GIVEN,
    ) -> FileDeleted:
        from fi.gateway._utils import parse_timeout

        opts = RequestOptions(
            method="DELETE",
            url=f"/v1/files/{path_segment(file_id, 'file_id')}",
            headers=extra_headers or {},
            timeout=parse_timeout(timeout) if timeout is not NOT_GIVEN else None,
        )
        return self._client._get_base_client()._request_with_retry(opts, FileDeleted)


class AsyncFiles:
    """Async files resource."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def create(
        self,
        *,
        file: Any,
        purpose: str,
        # AgentCC-specific params
        session_id: Any = NOT_GIVEN,
        trace_id: Any = NOT_GIVEN,
        request_metadata: Any = NOT_GIVEN,
        properties: dict[str, str] | None = None,
        user_id: str | None = None,
        request_id: str | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: Any = NOT_GIVEN,
    ) -> FileObject:
        """Upload a file. ``file`` is a ``pathlib.Path``, an open binary file, the content as bytes or text, or
        ``(name, content)``. Text is the content, also when it is the path of a file; that logs a warning."""
        agentcc_params = collect_agentcc_params(
            session_id=session_id, trace_id=trace_id,
            request_metadata=request_metadata,
        )

        extra_hdrs = build_extra_headers(
            extra_headers=extra_headers, properties=properties,
            user_id=user_id, request_id=request_id,
        )
        extra_hdrs = merge_session_headers(self._client, extra_hdrs, agentcc_params)

        from fi.gateway._utils import parse_timeout

        # See Files.create: an upload that may have been stored is not sent again.
        opts = RequestOptions(
            method="POST",
            url="/v1/files",
            headers=extra_hdrs,
            timeout=parse_timeout(timeout) if timeout is not NOT_GIVEN else None,
            idempotent=False,
        )
        opts.body = {"purpose": purpose}
        opts.files = {"file": file}
        with open_upload(opts):
            return await self._client._get_base_client()._request_with_retry(opts, FileObject, agentcc_params)

    async def list(
        self,
        *,
        purpose: str | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: Any = NOT_GIVEN,
    ) -> FileList:
        from fi.gateway._utils import parse_timeout

        opts = RequestOptions(
            method="GET",
            url=_list_url(purpose),
            headers=extra_headers or {},
            timeout=parse_timeout(timeout) if timeout is not NOT_GIVEN else None,
        )
        return await self._client._get_base_client()._request_with_retry(opts, FileList)

    async def retrieve(
        self,
        file_id: str,
        *,
        extra_headers: dict[str, str] | None = None,
        timeout: Any = NOT_GIVEN,
    ) -> FileObject:
        from fi.gateway._utils import parse_timeout

        opts = RequestOptions(
            method="GET",
            url=f"/v1/files/{path_segment(file_id, 'file_id')}",
            headers=extra_headers or {},
            timeout=parse_timeout(timeout) if timeout is not NOT_GIVEN else None,
        )
        return await self._client._get_base_client()._request_with_retry(opts, FileObject)

    async def content(
        self,
        file_id: str,
        *,
        extra_headers: dict[str, str] | None = None,
        timeout: Any = NOT_GIVEN,
    ) -> bytes:
        from fi.gateway._utils import parse_timeout

        opts = RequestOptions(
            method="GET",
            url=f"/v1/files/{path_segment(file_id, 'file_id')}/content",
            may_answer_html=True,
            headers=extra_headers or {},
            timeout=parse_timeout(timeout) if timeout is not NOT_GIVEN else None,
        )
        return await self._client._get_base_client()._request_raw_with_retry(opts)

    async def delete(
        self,
        file_id: str,
        *,
        extra_headers: dict[str, str] | None = None,
        timeout: Any = NOT_GIVEN,
    ) -> FileDeleted:
        from fi.gateway._utils import parse_timeout

        opts = RequestOptions(
            method="DELETE",
            url=f"/v1/files/{path_segment(file_id, 'file_id')}",
            headers=extra_headers or {},
            timeout=parse_timeout(timeout) if timeout is not NOT_GIVEN else None,
        )
        return await self._client._get_base_client()._request_with_retry(opts, FileDeleted)
