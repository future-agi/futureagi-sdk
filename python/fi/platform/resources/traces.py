"""Hand-written additions to `client.traces`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
regeneration. The generated methods live in `fi.platform.resources.base`.
"""

from __future__ import annotations

from typing import Any, List, Mapping, Optional, Sequence, Union

from .._transport import NOT_GIVEN, NotGiven, RequestOptions
from .base import AsyncTracesResource, TracesResource
from .evals import (
    DEFAULT_POLL_INTERVAL_S,
    DEFAULT_TIMEOUT_S,
    AsyncEvals,
    AsyncScoreTracesTask,
    Evals,
    ScoreTracesTask,
    TraceScore,
)


class Traces(TracesResource):
    """`client.traces`: every generated `traces.*` method, plus the hand-written additions in this module."""

    def evaluate(
        self,
        *,
        trace_ids: Sequence[str],
        eval_template: str,
        project: str,
        mapping: Optional[Mapping[str, str]] = None,
        config: Optional[Mapping[str, Any]] = None,
        model: Union[str, None, NotGiven] = NOT_GIVEN,
        config_name: Optional[str] = None,
        wait: bool = True,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        options: Optional[RequestOptions] = None,
    ) -> Union[List[TraceScore], ScoreTracesTask]:
        """Evaluate stored traces with a saved eval template via a historical eval task.

        Delegates to :meth:`Evals.score_traces` so callers can evaluate stored traces
        directly from ``client.traces.evaluate(...)`` and inspect per-trace scores,
        status, and any per-row errors.
        """
        return Evals(self._t).score_traces(
            trace_ids=trace_ids,
            eval_template=eval_template,
            project=project,
            mapping=mapping,
            config=config,
            model=model,
            config_name=config_name,
            wait=wait,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
            options=options,
        )


class AsyncTraces(AsyncTracesResource):
    """`client.traces` for `AsyncClient`: the same methods as `Traces`, awaited."""

    async def evaluate(
        self,
        *,
        trace_ids: Sequence[str],
        eval_template: str,
        project: str,
        mapping: Optional[Mapping[str, str]] = None,
        config: Optional[Mapping[str, Any]] = None,
        model: Union[str, None, NotGiven] = NOT_GIVEN,
        config_name: Optional[str] = None,
        wait: bool = True,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        options: Optional[RequestOptions] = None,
    ) -> Union[List[TraceScore], AsyncScoreTracesTask]:
        """Evaluate stored traces with a saved eval template via a historical eval task."""
        return await AsyncEvals(self._t).score_traces(
            trace_ids=trace_ids,
            eval_template=eval_template,
            project=project,
            mapping=mapping,
            config=config,
            model=model,
            config_name=config_name,
            wait=wait,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
            options=options,
        )
