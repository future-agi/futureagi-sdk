"""Hand-written additions to `client.optimizations`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
regeneration. The generated methods live in `fi.platform.resources.base`.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Dict, Mapping, Optional
from urllib.parse import quote

from .._transport import RequestOptions
from .base import AsyncOptimizationsResource, OptimizationsResource
from .datasets import COLUMN_TERMINAL

OPTIMIZATION_TERMINAL = COLUMN_TERMINAL


def _opt_status(detail: Any) -> str:
    if isinstance(detail, Mapping):
        return str(detail.get("status") or detail.get("state") or "").strip().lower()
    val = getattr(detail, "status", None) or getattr(detail, "state", None)
    return str(val or "").strip().lower()


def _unwrap_opt(res: Any) -> Dict[str, Any]:
    if isinstance(res, Mapping) and "result" in res:
        inner = res["result"]
        return dict(inner) if isinstance(inner, Mapping) else {"result": inner}
    return dict(res) if isinstance(res, Mapping) else {"result": res}


class Optimizations(OptimizationsResource):
    """`client.optimizations`: generated methods plus stop and wait lifecycle helpers."""

    def stop(
        self,
        optimization_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Stop a running dataset optimization job."""
        return _unwrap_opt(
            self._t.raw(
                "POST",
                f"/model-hub/dataset-optimization/{quote(optimization_id, safe='')}/stop/",
                body={},
                unwrap=None,
                options=options,
            )
        )

    def wait(
        self,
        optimization_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Any:
        """Poll `client.optimizations.get(...)` until it reaches a terminal state."""
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        deadline = time.monotonic() + timeout
        while True:
            detail = self.get(optimization_id, options=options)
            if _opt_status(detail) in OPTIMIZATION_TERMINAL:
                return detail
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"optimization {optimization_id} did not finish within {timeout:g}s"
                )
            sleep_fn(min(poll_interval, remaining))


class AsyncOptimizations(AsyncOptimizationsResource):
    """`client.optimizations` for `AsyncClient`: the same methods as `Optimizations`, awaited."""

    async def stop(
        self,
        optimization_id: str,
        *,
        options: Optional[RequestOptions] = None,
    ) -> Dict[str, Any]:
        """Stop a running dataset optimization job."""
        return _unwrap_opt(
            await self._t.raw(
                "POST",
                f"/model-hub/dataset-optimization/{quote(optimization_id, safe='')}/stop/",
                body={},
                unwrap=None,
                options=options,
            )
        )

    async def wait(
        self,
        optimization_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 2.0,
        options: Optional[RequestOptions] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> Any:
        """Poll `client.optimizations.get(...)` until it reaches a terminal state."""
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        deadline = time.monotonic() + timeout
        while True:
            detail = await self.get(optimization_id, options=options)
            if _opt_status(detail) in OPTIMIZATION_TERMINAL:
                return detail
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"optimization {optimization_id} did not finish within {timeout:g}s"
                )
            await sleep_fn(min(poll_interval, remaining))


__all__ = ["OPTIMIZATION_TERMINAL", "Optimizations", "AsyncOptimizations"]
