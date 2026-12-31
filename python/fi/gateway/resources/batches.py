"""Batch resource — create, retrieve, cancel, and wait for batch jobs.

Batches are an admin API on the gateway (``/-/batches``): calls need the gateway's admin
credential and must come from a network the gateway allows for admin calls. An ordinary gateway
key is refused. To call them, create a client with ``api_key=<gateway admin token>``; the SDK
sends it as ``Authorization: Bearer <token>``.
"""

from __future__ import annotations

import time
from typing import Any

import anyio

from fi.gateway._base_client import RequestOptions
from fi.gateway._exceptions import APITimeoutError
from fi.gateway._utils import path_segment
from fi.gateway.types.batch import BatchCancelResponse, BatchResponse


class Batches:
    """Sync batches resource."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def create(
        self,
        requests: list[dict[str, Any]],
        *,
        max_concurrency: int = 10,
    ) -> BatchResponse:
        """Create a batch job. POST /-/batches."""
        body = {"requests": requests, "max_concurrency": max_concurrency}
        # Each create the gateway receives starts a new batch, so a failure after the request
        # went out is raised rather than retried.
        opts = RequestOptions(method="POST", url="/-/batches", body=body, idempotent=False)
        return self._client._get_base_client()._request_with_retry(opts, BatchResponse)

    def retrieve(self, batch_id: str) -> BatchResponse:
        """Get batch status. GET /-/batches/{batch_id}."""
        opts = RequestOptions(method="GET", url=f"/-/batches/{path_segment(batch_id, 'batch_id')}")
        return self._client._get_base_client()._request_with_retry(opts, BatchResponse)

    def cancel(self, batch_id: str) -> BatchCancelResponse:
        """Cancel a batch job. POST /-/batches/{batch_id}/cancel."""
        opts = RequestOptions(method="POST", url=f"/-/batches/{path_segment(batch_id, 'batch_id')}/cancel")
        return self._client._get_base_client()._request_with_retry(opts, BatchCancelResponse)

    def wait(
        self,
        batch_id: str,
        *,
        poll_interval: float = 2.0,
        timeout: float = 3600.0,
    ) -> BatchResponse:
        """Poll until the batch completes or times out."""
        deadline = time.monotonic() + timeout
        while True:
            result = self.retrieve(batch_id)
            if result.status in ("completed", "failed", "cancelled"):
                return result
            if time.monotonic() >= deadline:
                msg = f"Batch {batch_id} did not complete within {timeout}s"
                raise APITimeoutError(msg)
            time.sleep(poll_interval)

    def create_and_wait(
        self,
        requests: list[dict[str, Any]],
        *,
        max_concurrency: int = 10,
        poll_interval: float = 2.0,
        timeout: float = 3600.0,
    ) -> BatchResponse:
        """Create a batch and wait for it to complete."""
        batch = self.create(requests, max_concurrency=max_concurrency)
        return self.wait(batch.batch_id, poll_interval=poll_interval, timeout=timeout)


class AsyncBatches:
    """Async batches resource."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def create(
        self,
        requests: list[dict[str, Any]],
        *,
        max_concurrency: int = 10,
    ) -> BatchResponse:
        """Create a batch job. POST /-/batches."""
        body = {"requests": requests, "max_concurrency": max_concurrency}
        # See Batches.create: a batch that may have been started is not sent again.
        opts = RequestOptions(method="POST", url="/-/batches", body=body, idempotent=False)
        return await self._client._get_base_client()._request_with_retry(opts, BatchResponse)

    async def retrieve(self, batch_id: str) -> BatchResponse:
        """Get batch status. GET /-/batches/{batch_id}."""
        opts = RequestOptions(method="GET", url=f"/-/batches/{path_segment(batch_id, 'batch_id')}")
        return await self._client._get_base_client()._request_with_retry(opts, BatchResponse)

    async def cancel(self, batch_id: str) -> BatchCancelResponse:
        """Cancel a batch job. POST /-/batches/{batch_id}/cancel."""
        opts = RequestOptions(method="POST", url=f"/-/batches/{path_segment(batch_id, 'batch_id')}/cancel")
        return await self._client._get_base_client()._request_with_retry(opts, BatchCancelResponse)

    async def wait(
        self,
        batch_id: str,
        *,
        poll_interval: float = 2.0,
        timeout: float = 3600.0,
    ) -> BatchResponse:
        """Poll until the batch completes or times out."""
        deadline = time.monotonic() + timeout
        while True:
            result = await self.retrieve(batch_id)
            if result.status in ("completed", "failed", "cancelled"):
                return result
            if time.monotonic() >= deadline:
                msg = f"Batch {batch_id} did not complete within {timeout}s"
                raise APITimeoutError(msg)
            await anyio.sleep(poll_interval)

    async def create_and_wait(
        self,
        requests: list[dict[str, Any]],
        *,
        max_concurrency: int = 10,
        poll_interval: float = 2.0,
        timeout: float = 3600.0,
    ) -> BatchResponse:
        """Create a batch and wait for it to complete."""
        batch = await self.create(requests, max_concurrency=max_concurrency)
        return await self.wait(batch.batch_id, poll_interval=poll_interval, timeout=timeout)
