"""Hand-written additions to `client.simulation`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
regeneration. The generated methods live in `fi.platform.resources.base`.

The wait helpers poll the generated read methods the way the futureagi CLI's `--wait`
does (`fi sim run`, `fi sim env status`, `fi agents push`, `fi sim runs insights`), so a
script gets the same notion of "finished":

    started = client.simulation.environments.run(env_id, scenario_ids=["1", "2"])
    run = client.simulation.wait_for_run(started.job_id, test_execution_id=started.test_execution_id)

Each returns the last thing it read; none of them treats a failed outcome as an error (read
`status.state` or the returned status). A wait that runs out of time raises `TimeoutError`. It asks
for the last time at the limit. A request under way then is not cut off: it may take as long as the
client's own `timeout`, and its answer is returned when it says "finished". It is not retried; when
it fails, the `TimeoutError` is also the SDK's own error (`APIConnectionError`, `InternalServerError`).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Dict, Literal, Optional, TypedDict

import httpx

from .. import models
from .._errors import (
    APIConnectionError,
    APIError,
    InternalServerError,
    NotFoundError,
    RateLimitError,
)
from .._transport import (
    NOT_GIVEN,
    RETRY_IDEMPOTENT,
    RETRY_RATE_LIMITED,
    Config,
    NotGiven,
    RequestOptions,
    _backoff,
    _path_segment,
    _retry_after_exceeds_budget,
)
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


class WaitConnectionTimeoutError(APIConnectionError, TimeoutError):
    """A wait reached its limit and its last request got no answer."""


class WaitServerTimeoutError(InternalServerError, TimeoutError):
    """A wait reached its limit and the server answered its last request with a 5xx status."""


class WaitRateLimitTimeoutError(RateLimitError, TimeoutError):
    """A wait reached its limit and the server answered its last request with a 429 status."""


class WaitAPITimeoutError(APIError, TimeoutError):
    """A wait reached its limit and the server answered its last request with a 408 status."""


_TIMED_OUT: Dict[type, type[APIError]] = {InternalServerError: WaitServerTimeoutError, RateLimitError: WaitRateLimitTimeoutError}


class _Wait:
    """The time limit of one wait, shared by all its reads.

    The limit decides when the wait stops asking. A request under way at the limit still ends the way
    the client ends it, so an answer that says "finished" is never dropped. The client's retries happen
    here, up to its `max_retries` in a row, so that they stop at the limit.
    """

    def __init__(self, config: Config, timeout: float, poll_interval: float) -> None:
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        self._max_retries = config.max_retries
        self._timeout = timeout
        self._poll_interval = poll_interval
        self._deadline = time.monotonic() + timeout

    def until_next_read(self, what: str) -> float:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError(self._expired(what))
        return min(self._poll_interval, left)

    def until_retry(self, error: APIConnectionError | APIError, failures: int, what: str) -> float:
        """Raises `error` when the client would not retry it."""
        response = error.response if isinstance(error, APIError) else None
        if response is None:
            retryable = isinstance(error.__cause__, httpx.TransportError)  # not a refused redirect
        else:
            retryable = response.status_code in RETRY_RATE_LIMITED | RETRY_IDEMPOTENT
        if not retryable or _retry_after_exceeds_budget(response):
            raise error
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise self._timed_out(error, what) from error
        if failures >= self._max_retries:
            raise error
        return min(_backoff(failures, response), left)

    def _expired(self, what: str) -> str:
        return f"{what} did not finish within {self._timeout:g}s"

    def _timed_out(self, error: APIConnectionError | APIError, what: str) -> Exception:
        """The error of a wait whose last request failed: a `TimeoutError` that is still an error of `error`'s class."""
        if isinstance(error, APIError):
            timed_out = _TIMED_OUT.get(type(error), WaitAPITimeoutError)
            return timed_out(f"{self._expired(what)}; the last answer was {error}", response=error.response, body=error.body)
        return WaitConnectionTimeoutError(f"{self._expired(what)}; the server did not answer the last request")


_ONE_ATTEMPT = RequestOptions(max_retries=0)


def _poll(wait: _Wait, read: Callable[[RequestOptions], Any], done: Callable[[Any], bool], what: str) -> Any:
    failures = 0
    while True:
        try:
            value = read(_ONE_ATTEMPT)
        except (APIConnectionError, APIError) as exc:
            delay = wait.until_retry(exc, failures, what)
            failures += 1
        else:
            if done(value):
                return value
            delay = wait.until_next_read(what)
            failures = 0
        time.sleep(delay)


async def _apoll(wait: _Wait, read: Callable[[RequestOptions], Awaitable[Any]], done: Callable[[Any], bool], what: str) -> Any:
    failures = 0
    while True:
        try:
            value = await read(_ONE_ATTEMPT)
        except (APIConnectionError, APIError) as exc:
            delay = wait.until_retry(exc, failures, what)
            failures += 1
        else:
            if done(value):
                return value
            delay = wait.until_next_read(what)
            failures = 0
        await asyncio.sleep(delay)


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
        return self._wait_for_job(_Wait(self._t.config, timeout, poll_interval), job_id)

    def _wait_for_job(self, wait: _Wait, job_id: str) -> Dict[str, Any]:
        return _poll(wait, lambda options: self.jobs.get(job_id, options=options), _job_settled, f"job {job_id}")

    def wait_for_run(self, job_id: str, *, test_execution_id: Optional[str] = None, timeout: float = 3600, poll_interval: float = 5) -> Dict[str, Any]:
        """Wait for a run started with `environments.run`: its job settles, then its test execution,
        whose grading can outlast the job whatever the job's end state (a failed or canceled re-run
        can still be grading the calls that finished). The execution is `test_execution_id`, or the
        job's own `job.test_execution_id`. Returns `{"job": ..., "execution_status": ...}`;
        `execution_status` is None when the run has no execution to read."""
        wait = _Wait(self._t.config, timeout, poll_interval)
        job = self._wait_for_job(wait, job_id)
        execution_id = _execution_id(job, test_execution_id)
        status = None
        if execution_id:
            path = f"/simulate/test-executions/{_path_segment('simulation.wait_for_run', 'test_execution_id', execution_id)}/"
            status = _poll(
                wait,
                lambda options: _get(self._t.raw("GET", path, query={"limit": 1}, options=options), "status"),
                _execution_settled,
                f"test execution {execution_id}",
            )
        return {"job": job, "execution_status": status or None}

    def wait_for_agent_version(self, environment_id: str, version_id: str, *, timeout: float = 3600, poll_interval: float = 5) -> Any:
        """Poll an environment's agent version until its connection check leaves `pending`
        (`preflight_status`), after `versions.create_agent`, `versions.retry_agent` or
        `jobs.set_secret_values`. Returns the version."""
        return _poll(
            _Wait(self._t.config, timeout, poll_interval),
            lambda options: _agent_version(self.environments.versions.list(environment_id, options=options), version_id),
            lambda v: _get(v, "preflight_status") != "pending",
            f"agent version {version_id}",
        )

    def wait_for_insights(self, test_execution_id: str, *, timeout: float = 1800, poll_interval: float = 5) -> Any:
        """Poll a run's Insights (after `executions.insights.start`) until completed or failed."""
        return _poll(
            _Wait(self._t.config, timeout, poll_interval),
            lambda options: self.executions.insights.get(test_execution_id, options=options),
            lambda a: _get(a, "status") in INSIGHTS_TERMINAL,
            f"insights of {test_execution_id}",
        )


class AsyncSimulation(AsyncSimulationResource):
    """`client.simulation` for `AsyncClient`: the same methods as `Simulation`, awaited."""

    _children: Dict[str, type] = {**AsyncSimulationResource._children, "rl": _AsyncSimulationRlResource}

    async def wait_for_job(self, job_id: str, *, timeout: float = 3600, poll_interval: float = 5) -> Dict[str, Any]:
        """See `Simulation.wait_for_job`."""
        return await self._wait_for_job(_Wait(self._t.config, timeout, poll_interval), job_id)

    async def _wait_for_job(self, wait: _Wait, job_id: str) -> Dict[str, Any]:
        return await _apoll(wait, lambda options: self.jobs.get(job_id, options=options), _job_settled, f"job {job_id}")

    async def wait_for_run(self, job_id: str, *, test_execution_id: Optional[str] = None, timeout: float = 3600, poll_interval: float = 5) -> Dict[str, Any]:
        """See `Simulation.wait_for_run`."""
        wait = _Wait(self._t.config, timeout, poll_interval)
        job = await self._wait_for_job(wait, job_id)
        execution_id = _execution_id(job, test_execution_id)
        status = None
        if execution_id:
            path = f"/simulate/test-executions/{_path_segment('simulation.wait_for_run', 'test_execution_id', execution_id)}/"

            async def read(options: RequestOptions) -> Any:
                return _get(await self._t.raw("GET", path, query={"limit": 1}, options=options), "status")

            status = await _apoll(wait, read, _execution_settled, f"test execution {execution_id}")
        return {"job": job, "execution_status": status or None}

    async def wait_for_agent_version(self, environment_id: str, version_id: str, *, timeout: float = 3600, poll_interval: float = 5) -> Any:
        """See `Simulation.wait_for_agent_version`."""

        async def read(options: RequestOptions) -> Any:
            return _agent_version(await self.environments.versions.list(environment_id, options=options), version_id)

        wait = _Wait(self._t.config, timeout, poll_interval)
        return await _apoll(wait, read, lambda v: _get(v, "preflight_status") != "pending", f"agent version {version_id}")

    async def wait_for_insights(self, test_execution_id: str, *, timeout: float = 1800, poll_interval: float = 5) -> Any:
        """See `Simulation.wait_for_insights`."""
        return await _apoll(
            _Wait(self._t.config, timeout, poll_interval),
            lambda options: self.executions.insights.get(test_execution_id, options=options),
            lambda a: _get(a, "status") in INSIGHTS_TERMINAL,
            f"insights of {test_execution_id}",
        )
