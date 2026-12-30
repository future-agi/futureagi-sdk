"""Hand-written additions to `client.simulation`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
regeneration. The generated methods live in `fi.platform.resources.base`.

The wait helpers poll the generated read methods the way the futureagi CLI's `--wait`
does (`fi sim run`, `fi sim env status`, `fi agents push`, `fi sim runs insights`), so a
script gets the same notion of "finished":

    started = client.simulation.environments.run(env_id, scenario_ids=["1", "2"])
    run = client.simulation.wait_for_run(started.job_id, test_execution_id=started.test_execution_id)

Each returns the last thing it read; none of them treats a failed outcome as an error (read
`status.state` or the returned status). A wait that runs out of time raises `TimeoutError`.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Dict, Literal, Optional, TypedDict

from .. import models
from .._errors import NotFoundError
from .._transport import NOT_GIVEN, NotGiven, RequestOptions, _path_segment
from .base import (
    AsyncSimulationResource,
    AsyncSimulationRlEvaluationsResource,
    AsyncSimulationRlResource,
    AsyncSimulationRlRunsResource,
    SimulationResource,
    SimulationRlEvaluationsResource,
    SimulationRlResource,
    SimulationRlRunsResource,
)

# The same terminal states as the CLI (internal/cli/sim_runs_status.go, sim_runs_insights.go).
JOB_TERMINAL = frozenset({"completed", "failed", "canceled"})
EXECUTION_TERMINAL = frozenset({"completed", "failed", "cancelled"})
INSIGHTS_TERMINAL = frozenset({"completed", "failed", "not_requested"})
# A builder chat turn still running (internal/cli/sim_env_jobs.go simConvBusy).
CONVERSATION_BUSY = frozenset({"starting", "hydrating", "responding"})


def _get(obj: Any, dotted: str) -> Any:
    for key in dotted.split("."):
        if obj is None:
            return None
        obj = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    return obj


def open_question(job: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The builder's unanswered question on a job (`conversation.blocking_input`), or None.

    A question already answered by a message the builder has not processed yet counts as
    answered. Reply with `client.simulation.jobs.send_message(job_id, content=...,
    kind="user_response", reply_to=question["message_id"], client_request_id=...)`."""
    question = _get(job, "conversation.blocking_input")
    if not isinstance(question, dict):
        return None
    for message in _get(job, "conversation.messages") or []:
        if isinstance(message, dict) and message.get("reply_to") and message.get("reply_to") == question.get("message_id"):
            return None
    return question


def conversation_busy(job: Dict[str, Any]) -> bool:
    """Whether the builder is still working on a chat turn: a running invocation, a busy
    conversation state, or a user message still queued. A message sent to a finished build
    (`jobs.send_message`) changes the conversation, not `status.state`, so a finished job can
    still be busy. A chat the server cannot run (`runtime.available` false) never is."""
    conversation = _get(job, "conversation")
    if not isinstance(conversation, dict) or _get(conversation, "runtime.available") is False:
        return False
    if conversation.get("active_invocation_id") is not None or conversation.get("state") in CONVERSATION_BUSY:
        return True
    return any(isinstance(m, dict) and m.get("role") == "user" and m.get("state") == "queued" for m in conversation.get("messages") or [])


def _job_settled(job: Dict[str, Any]) -> bool:
    # The CLI's builderDone: an open question, or a terminal job whose chat is idle.
    return open_question(job) is not None or (_get(job, "status.state") in JOB_TERMINAL and not conversation_busy(job))


def _execution_settled(status: Any) -> bool:
    # An execution without a status cannot be waited on (the CLI's pollRun returns then too).
    return not status or status in EXECUTION_TERMINAL


def _execution_id(job: Dict[str, Any], given: Optional[str]) -> Optional[str]:
    return given or _get(job, "job.test_execution_id")


def _agent_version(versions: Any, version_id: str) -> Any:
    for version in _get(versions, "agent") or []:
        if _get(version, "id") == version_id:
            return version
    raise LookupError(f"agent version {version_id} is no longer listed for this environment")


def _check(timeout: float, poll_interval: float) -> None:
    if timeout <= 0 or poll_interval <= 0:
        raise ValueError("timeout and poll_interval must be positive")


def _poll(read: Callable[[], Any], done: Callable[[Any], bool], what: str, timeout: float, poll_interval: float) -> Any:
    _check(timeout, poll_interval)
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if done(value):
            return value
        if time.monotonic() + poll_interval > deadline:
            raise TimeoutError(f"{what} did not finish within {timeout:g}s")
        time.sleep(poll_interval)


async def _apoll(read: Callable[[], Any], done: Callable[[Any], bool], what: str, timeout: float, poll_interval: float) -> Any:
    _check(timeout, poll_interval)
    deadline = time.monotonic() + timeout
    while True:
        value = await read()
        if done(value):
            return value
        if time.monotonic() + poll_interval > deadline:
            raise TimeoutError(f"{what} did not finish within {timeout:g}s")
        await asyncio.sleep(poll_interval)


class _RlPolicyRequired(TypedDict):
    base_url: str
    api_key: str


class RlRunPolicy(_RlPolicyRequired, total=False):
    """Trainer OpenAI-compatible endpoint passed to RL runs (server refuses extra keys)."""

    url_mode: Literal["header", "path"]
    model: str


class RlEvalPolicy(_RlPolicyRequired, total=False):
    """Trainer endpoint passed to RL evaluations; ``model`` is required in ``policy_only`` mode and omitted in ``hosted_agent`` mode."""

    model: str


def _raise_if_unrouted_rl_eval_404(exc: NotFoundError) -> None:
    if exc.code is None:
        raise NotFoundError("this server does not support RL evaluations yet", response=exc.response, body=exc.body) from exc


class _RlEvaluationsResource(SimulationRlEvaluationsResource):
    def create(
        self,
        *,
        checkpoint_id: str,
        mode: Literal["policy_only", "hosted_agent"],
        policy: RlEvalPolicy,
        env_name: str | None | NotGiven = NOT_GIVEN,
        trials: int | None | NotGiven = NOT_GIVEN,
        agent_prompt: str | None | NotGiven = NOT_GIVEN,
        harness: Dict[str, Any] | None | NotGiven = NOT_GIVEN,
        training_run: str | None | NotGiven = NOT_GIVEN,
        idempotency_key: str | None = None,
        extra_query: Dict[str, Any] | None = None,
        extra_body: Dict[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> models.RlEvaluation:
        try:
            return super().create(
                checkpoint_id=checkpoint_id,
                mode=mode,
                policy=dict(policy),
                env_name=NOT_GIVEN if env_name is None else env_name,
                trials=NOT_GIVEN if trials is None else trials,
                agent_prompt=NOT_GIVEN if agent_prompt is None else agent_prompt,
                harness=NOT_GIVEN if harness is None else harness,
                training_run=NOT_GIVEN if training_run is None else training_run,
                idempotency_key=idempotency_key,
                extra_query=extra_query,
                extra_body=extra_body,
                options=options,
            )
        except NotFoundError as exc:
            _raise_if_unrouted_rl_eval_404(exc)
            raise

    def get(
        self,
        evaluation_id: str,
        *,
        extra_query: Dict[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> models.RlEvaluation:
        try:
            return super().get(evaluation_id, extra_query=extra_query, options=options)
        except NotFoundError as exc:
            _raise_if_unrouted_rl_eval_404(exc)
            raise


class _RlRunsResource(SimulationRlRunsResource):
    def create(
        self,
        *,
        policy: RlRunPolicy,
        env_name: str | None | NotGiven = NOT_GIVEN,
        task_specs: list[str] | None | NotGiven = NOT_GIVEN,
        trials: int | None | NotGiven = NOT_GIVEN,
        lock_id: str | None | NotGiven = NOT_GIVEN,
        release_digest: str | None | NotGiven = NOT_GIVEN,
        parallelism: int | None | NotGiven = NOT_GIVEN,
        harness: Dict[str, Any] | None | NotGiven = NOT_GIVEN,
        training_run: str | None | NotGiven = NOT_GIVEN,
        round: int | None | NotGiven = NOT_GIVEN,
        checkpoint: str | None | NotGiven = NOT_GIVEN,
        max_credits: float | None | NotGiven = NOT_GIVEN,
        idempotency_key: str | None = None,
        extra_query: Dict[str, Any] | None = None,
        extra_body: Dict[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> models.RlRun:
        return super().create(
            policy=dict(policy),
            env_name=NOT_GIVEN if env_name is None else env_name,
            task_specs=NOT_GIVEN if task_specs is None else task_specs,
            trials=NOT_GIVEN if trials is None else trials,
            lock_id=NOT_GIVEN if lock_id is None else lock_id,
            release_digest=NOT_GIVEN if release_digest is None else release_digest,
            parallelism=NOT_GIVEN if parallelism is None else parallelism,
            harness=NOT_GIVEN if harness is None else harness,
            training_run=NOT_GIVEN if training_run is None else training_run,
            round=NOT_GIVEN if round is None else round,
            checkpoint=NOT_GIVEN if checkpoint is None else checkpoint,
            max_credits=NOT_GIVEN if max_credits is None else max_credits,
            idempotency_key=idempotency_key,
            extra_query=extra_query,
            extra_body=extra_body,
            options=options,
        )


class _SimulationRlResource(SimulationRlResource):
    _children: Dict[str, type] = {
        **SimulationRlResource._children,
        "evaluations": _RlEvaluationsResource,
        "runs": _RlRunsResource,
    }


class _AsyncRlEvaluationsResource(AsyncSimulationRlEvaluationsResource):
    async def create(
        self,
        *,
        checkpoint_id: str,
        mode: Literal["policy_only", "hosted_agent"],
        policy: RlEvalPolicy,
        env_name: str | None | NotGiven = NOT_GIVEN,
        trials: int | None | NotGiven = NOT_GIVEN,
        agent_prompt: str | None | NotGiven = NOT_GIVEN,
        harness: Dict[str, Any] | None | NotGiven = NOT_GIVEN,
        training_run: str | None | NotGiven = NOT_GIVEN,
        idempotency_key: str | None = None,
        extra_query: Dict[str, Any] | None = None,
        extra_body: Dict[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> models.RlEvaluation:
        try:
            return await super().create(
                checkpoint_id=checkpoint_id,
                mode=mode,
                policy=dict(policy),
                env_name=NOT_GIVEN if env_name is None else env_name,
                trials=NOT_GIVEN if trials is None else trials,
                agent_prompt=NOT_GIVEN if agent_prompt is None else agent_prompt,
                harness=NOT_GIVEN if harness is None else harness,
                training_run=NOT_GIVEN if training_run is None else training_run,
                idempotency_key=idempotency_key,
                extra_query=extra_query,
                extra_body=extra_body,
                options=options,
            )
        except NotFoundError as exc:
            _raise_if_unrouted_rl_eval_404(exc)
            raise

    async def get(
        self,
        evaluation_id: str,
        *,
        extra_query: Dict[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> models.RlEvaluation:
        try:
            return await super().get(evaluation_id, extra_query=extra_query, options=options)
        except NotFoundError as exc:
            _raise_if_unrouted_rl_eval_404(exc)
            raise


class _AsyncRlRunsResource(AsyncSimulationRlRunsResource):
    async def create(
        self,
        *,
        policy: RlRunPolicy,
        env_name: str | None | NotGiven = NOT_GIVEN,
        task_specs: list[str] | None | NotGiven = NOT_GIVEN,
        trials: int | None | NotGiven = NOT_GIVEN,
        lock_id: str | None | NotGiven = NOT_GIVEN,
        release_digest: str | None | NotGiven = NOT_GIVEN,
        parallelism: int | None | NotGiven = NOT_GIVEN,
        harness: Dict[str, Any] | None | NotGiven = NOT_GIVEN,
        training_run: str | None | NotGiven = NOT_GIVEN,
        round: int | None | NotGiven = NOT_GIVEN,
        checkpoint: str | None | NotGiven = NOT_GIVEN,
        max_credits: float | None | NotGiven = NOT_GIVEN,
        idempotency_key: str | None = None,
        extra_query: Dict[str, Any] | None = None,
        extra_body: Dict[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> models.RlRun:
        return await super().create(
            policy=dict(policy),
            env_name=NOT_GIVEN if env_name is None else env_name,
            task_specs=NOT_GIVEN if task_specs is None else task_specs,
            trials=NOT_GIVEN if trials is None else trials,
            lock_id=NOT_GIVEN if lock_id is None else lock_id,
            release_digest=NOT_GIVEN if release_digest is None else release_digest,
            parallelism=NOT_GIVEN if parallelism is None else parallelism,
            harness=NOT_GIVEN if harness is None else harness,
            training_run=NOT_GIVEN if training_run is None else training_run,
            round=NOT_GIVEN if round is None else round,
            checkpoint=NOT_GIVEN if checkpoint is None else checkpoint,
            max_credits=NOT_GIVEN if max_credits is None else max_credits,
            idempotency_key=idempotency_key,
            extra_query=extra_query,
            extra_body=extra_body,
            options=options,
        )


class _AsyncSimulationRlResource(AsyncSimulationRlResource):
    _children: Dict[str, type] = {
        **AsyncSimulationRlResource._children,
        "evaluations": _AsyncRlEvaluationsResource,
        "runs": _AsyncRlRunsResource,
    }


class Simulation(SimulationResource):
    """`client.simulation`: every generated `simulation.*` method, plus the hand-written additions in this module."""

    _children: Dict[str, type] = {**SimulationResource._children, "rl": _SimulationRlResource}

    def wait_for_job(self, job_id: str, *, timeout: float = 3600, poll_interval: float = 5) -> Dict[str, Any]:
        """Poll a harness job (an environment build, or a run's job) until it is completed, failed
        or canceled and its builder chat is idle (see `conversation_busy`), or until the builder
        asks a question (see `open_question`). Returns the job."""
        return _poll(lambda: self.jobs.get(job_id), _job_settled, f"job {job_id}", timeout, poll_interval)

    def wait_for_run(self, job_id: str, *, test_execution_id: Optional[str] = None, timeout: float = 3600, poll_interval: float = 5) -> Dict[str, Any]:
        """Wait for a run started with `environments.run`: its job settles, then its test execution,
        whose grading can outlast the job whatever the job's end state (a failed or canceled re-run
        can still be grading the calls that finished). The execution is `test_execution_id`, or the
        job's own `job.test_execution_id`. Returns `{"job": ..., "execution_status": ...}`;
        `execution_status` is None when the run has no execution to read."""
        deadline = time.monotonic() + timeout
        job = self.wait_for_job(job_id, timeout=timeout, poll_interval=poll_interval)
        execution_id = _execution_id(job, test_execution_id)
        status = None
        if execution_id:
            path = f"/simulate/test-executions/{_path_segment('simulation.wait_for_run', 'test_execution_id', execution_id)}/"
            status = _poll(
                lambda: _get(self._t.raw("GET", path, query={"limit": 1}), "status"),
                _execution_settled,
                f"test execution {execution_id}",
                max(deadline - time.monotonic(), poll_interval),
                poll_interval,
            )
        return {"job": job, "execution_status": status or None}

    def wait_for_agent_version(self, environment_id: str, version_id: str, *, timeout: float = 3600, poll_interval: float = 5) -> Any:
        """Poll an environment's agent version until its connection check leaves `pending`
        (`preflight_status`), after `versions.create_agent`, `versions.retry_agent` or
        `jobs.set_secret_values`. Returns the version."""
        return _poll(
            lambda: _agent_version(self.environments.versions.list(environment_id), version_id),
            lambda v: _get(v, "preflight_status") != "pending",
            f"agent version {version_id}",
            timeout,
            poll_interval,
        )

    def wait_for_insights(self, test_execution_id: str, *, timeout: float = 1800, poll_interval: float = 5) -> Any:
        """Poll a run's Insights (after `executions.insights.start`) until completed or failed."""
        return _poll(
            lambda: self.executions.insights.get(test_execution_id),
            lambda a: _get(a, "status") in INSIGHTS_TERMINAL,
            f"insights of {test_execution_id}",
            timeout,
            poll_interval,
        )


class AsyncSimulation(AsyncSimulationResource):
    """`client.simulation` for `AsyncClient`: the same methods as `Simulation`, awaited."""

    _children: Dict[str, type] = {**AsyncSimulationResource._children, "rl": _AsyncSimulationRlResource}

    async def wait_for_job(self, job_id: str, *, timeout: float = 3600, poll_interval: float = 5) -> Dict[str, Any]:
        """See `Simulation.wait_for_job`."""
        return await _apoll(lambda: self.jobs.get(job_id), _job_settled, f"job {job_id}", timeout, poll_interval)

    async def wait_for_run(self, job_id: str, *, test_execution_id: Optional[str] = None, timeout: float = 3600, poll_interval: float = 5) -> Dict[str, Any]:
        """See `Simulation.wait_for_run`."""
        deadline = time.monotonic() + timeout
        job = await self.wait_for_job(job_id, timeout=timeout, poll_interval=poll_interval)
        execution_id = _execution_id(job, test_execution_id)
        status = None
        if execution_id:
            path = f"/simulate/test-executions/{_path_segment('simulation.wait_for_run', 'test_execution_id', execution_id)}/"

            async def read() -> Any:
                return _get(await self._t.raw("GET", path, query={"limit": 1}), "status")

            status = await _apoll(read, _execution_settled, f"test execution {execution_id}", max(deadline - time.monotonic(), poll_interval), poll_interval)
        return {"job": job, "execution_status": status or None}

    async def wait_for_agent_version(self, environment_id: str, version_id: str, *, timeout: float = 3600, poll_interval: float = 5) -> Any:
        """See `Simulation.wait_for_agent_version`."""

        async def read() -> Any:
            return _agent_version(await self.environments.versions.list(environment_id), version_id)

        return await _apoll(read, lambda v: _get(v, "preflight_status") != "pending", f"agent version {version_id}", timeout, poll_interval)

    async def wait_for_insights(self, test_execution_id: str, *, timeout: float = 1800, poll_interval: float = 5) -> Any:
        """See `Simulation.wait_for_insights`."""
        return await _apoll(lambda: self.executions.insights.get(test_execution_id), lambda a: _get(a, "status") in INSIGHTS_TERMINAL, f"insights of {test_execution_id}", timeout, poll_interval)
