// Hand-written additions to `client.simulation`.
//
// Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
// regeneration. The generated methods live in `./base`.
//
// The wait helpers poll the generated read methods the way the futureagi CLI's `--wait` does
// (`fi sim run`, `fi sim env status`, `fi agents push`, `fi sim runs insights`), so a script gets
// the same notion of "finished":
//
//   const started = await client.simulation.environments.run(envId, { scenario_ids: ["1", "2"] });
//   const run = await client.simulation.waitForRun(started.job_id!, { testExecutionId: started.test_execution_id });
//
// Each returns the last thing it read; none of them treats a failed outcome as an error (read
// `status.state` or the returned status). A wait that runs out of time throws `WaitTimeoutError`. It asks for the last
// time at the limit. A request under way then is not cut off: it may take as long as the client's own `timeout`, and its
// answer is returned when it says "finished". It is not tried again; when it fails, the `WaitTimeoutError` is also the
// client's own error.

import { APIConnectionError, APIError, NotFoundError } from "../errors";
import type * as models from "../models";
import { pathSegment, type RequestOptions, type Transport, withRetryLimit } from "../transport";
import {
  SimulationEnvironmentsResource,
  SimulationJobsResource,
  SimulationResource,
  SimulationRlEvaluationsResource,
  SimulationRlRunsResource,
  type SimulationEnvironmentsGetParams,
  type SimulationJobsGetParams,
  type SimulationRlEvaluationsCreateParams,
  type SimulationRlRunsCreateParams,
} from "./base";

// The same terminal states as the CLI (internal/cli/sim_runs_status.go, sim_runs_insights.go).
export const JOB_TERMINAL: ReadonlySet<string> = new Set(["completed", "failed", "canceled"]);
export const EXECUTION_TERMINAL: ReadonlySet<string> = new Set(["completed", "failed", "cancelled"]);
export const INSIGHTS_TERMINAL: ReadonlySet<string> = new Set(["completed", "failed", "not_requested"]);
// A builder chat turn still running (internal/cli/sim_env_jobs.go simConvBusy).
export const CONVERSATION_BUSY: ReadonlySet<string> = new Set(["starting", "hydrating", "responding"]);

/** How long to wait and how often to look, in milliseconds. */
export interface WaitOptions {
  /** Default one hour (30 minutes for Insights). */
  timeoutMs?: number;
  /** Default 5 seconds. */
  pollIntervalMs?: number;
}

/** The client's errors for a last request that failed when the time of a wait was over. */
const lateFailures = new WeakSet<object>();

/**
 * A wait helper ran out of time; the operation may still finish on the server. When its last request failed, the error
 * is the client's own (`APIConnectionError`, `InternalServerError`, ...), and also an instance of this class.
 */
export class WaitTimeoutError extends Error {
  constructor(what: string, timeoutMs: number) {
    super(`${what} did not finish within ${timeoutMs}ms`);
    this.name = "WaitTimeoutError";
  }

  static [Symbol.hasInstance](value: unknown): boolean {
    return Function.prototype[Symbol.hasInstance].call(this, value) || (this === WaitTimeoutError && lateFailures.has(value as object));
  }
}

/** The error of a wait whose last request failed at the limit: of the same class as `error`, and a WaitTimeoutError. */
function lateFailure(expired: string, error: unknown): Error {
  const late = error instanceof APIError
    ? new (error.constructor as typeof APIError)(`${expired}; the last answer was ${error.message}`, error.status, error.body, error.requestId)
    : new APIConnectionError(`${expired}; the server did not answer the last request`);
  Object.defineProperty(late, "cause", { value: error, configurable: true, writable: true });
  lateFailures.add(late);
  return late;
}

type Json = Record<string, unknown>;

function field(value: unknown, dotted: string): unknown {
  let current = value;
  for (const key of dotted.split(".")) {
    if (current === null || typeof current !== "object") {
      return undefined;
    }
    current = (current as Json)[key];
  }
  return current;
}

/**
 * The builder's unanswered question on a job (`conversation.blocking_input`), or null. A question
 * already answered by a message the builder has not processed yet counts as answered. Reply with
 * `client.simulation.jobs.sendMessage(jobId, { content, kind: "user_response", reply_to: question.message_id, client_request_id })`.
 */
export function openQuestion(job: unknown): Json | null {
  const question = field(job, "conversation.blocking_input");
  if (question === null || typeof question !== "object" || Array.isArray(question)) {
    return null;
  }
  const messages = field(job, "conversation.messages");
  for (const message of Array.isArray(messages) ? messages : []) {
    const replyTo = field(message, "reply_to");
    if (replyTo && replyTo === (question as Json).message_id) {
      return null;
    }
  }
  return question as Json;
}

/**
 * Whether the builder is still working on a chat turn: a running invocation, a busy conversation
 * state, or a user message still queued. A message sent to a finished build (`jobs.sendMessage`)
 * changes the conversation, not `status.state`, so a finished job can still be busy. A chat the
 * server cannot run (`runtime.available` false) never is.
 */
export function conversationBusy(job: unknown): boolean {
  const conversation = field(job, "conversation");
  if (conversation === null || typeof conversation !== "object" || field(conversation, "runtime.available") === false) {
    return false;
  }
  const active = field(conversation, "active_invocation_id");
  if ((active !== null && active !== undefined) || CONVERSATION_BUSY.has(String(field(conversation, "state")))) {
    return true;
  }
  const messages = field(conversation, "messages");
  return (Array.isArray(messages) ? messages : []).some((m) => field(m, "role") === "user" && field(m, "state") === "queued");
}

// The CLI's builderDone: an open question, or a terminal job whose chat is idle.
function jobSettled(job: unknown): boolean {
  return openQuestion(job) !== null || (JOB_TERMINAL.has(String(field(job, "status.state"))) && !conversationBusy(job));
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

const HOUR_MS = 3_600_000;
const MAX_TIMER_MS = 2 ** 31 - 1;

/**
 * The time limit of one wait, shared by all its reads. It decides when the wait stops asking. A request under way then
 * still ends the way the client ends it, so an answer that says "finished" is never dropped.
 */
class Wait {
  private readonly timeoutMs: number;
  private readonly every: number;
  private readonly deadline: number;

  constructor(opts: WaitOptions | undefined, defaultTimeoutMs = HOUR_MS) {
    this.timeoutMs = opts?.timeoutMs ?? defaultTimeoutMs;
    this.every = opts?.pollIntervalMs ?? 5000;
    if (!(this.timeoutMs > 0) || !(this.every > 0)) {
      throw new RangeError("timeoutMs and pollIntervalMs must be positive");
    }
    this.deadline = Date.now() + this.timeoutMs;
  }

  async until<T>(done: (value: T) => boolean, what: string, read: (options: RequestOptions) => Promise<T>): Promise<T> {
    for (;;) {
      const value = await this.read(what, read);
      if (done(value)) {
        return value;
      }
      const left = this.deadline - Date.now();
      if (left <= 0) {
        throw new WaitTimeoutError(what, this.timeoutMs);
      }
      // A timer can end a moment early.
      await sleep(Math.min(this.every, left + 1, MAX_TIMER_MS));
    }
  }

  /** One read. The client tries it again as it does any other, but not after the limit. */
  private async read<T>(what: string, read: (options: RequestOptions) => Promise<T>): Promise<T> {
    const limit = { until: this.deadline, reached: false };
    try {
      return await read(withRetryLimit(limit));
    } catch (error) {
      throw limit.reached ? lateFailure(new WaitTimeoutError(what, this.timeoutMs).message, error) : error;
    }
  }
}

/** Trainer OpenAI-compatible endpoint passed to RL runs (server refuses extra keys). */
export type RlRunPolicy = {
  base_url: string;
  api_key: string;
};

/**
 * Trainer endpoint passed to RL evaluations; `model` is required in `policy_only` mode
 * and omitted in `hosted_agent` mode.
 */
export type RlEvalPolicy = {
  base_url: string;
  api_key: string;
  model?: string;
};

class RlEvaluationsResource extends SimulationRlEvaluationsResource {
  override async create(
    params: Omit<SimulationRlEvaluationsCreateParams, "policy"> & { policy: RlEvalPolicy },
    options?: RequestOptions,
  ): Promise<models.RlEvaluation> {
    const cleaned: SimulationRlEvaluationsCreateParams = {
      ...params,
      env_name: params.env_name ?? undefined,
      trials: params.trials ?? undefined,
      agent_prompt: params.agent_prompt ?? undefined,
    };
    try {
      return await super.create(cleaned, options);
    } catch (err) {
      if (err instanceof NotFoundError && err.code === null) {
        throw new NotFoundError("this server does not support RL evaluations yet", err.status, err.body, err.requestId);
      }
      throw err;
    }
  }

  override async get(evaluationId: string, options?: RequestOptions): Promise<models.RlEvaluation> {
    try {
      return await super.get(evaluationId, options);
    } catch (err) {
      if (err instanceof NotFoundError && err.code === null) {
        throw new NotFoundError("this server does not support RL evaluations yet", err.status, err.body, err.requestId);
      }
      throw err;
    }
  }
}

class RlRunsResource extends SimulationRlRunsResource {
  override create(
    params: Omit<SimulationRlRunsCreateParams, "policy"> & { policy: RlRunPolicy },
    options?: RequestOptions,
  ): Promise<models.RlRun> {
    return super.create(
      {
        ...params,
        env_name: params.env_name ?? undefined,
        task_specs: params.task_specs ?? undefined,
        trials: params.trials ?? undefined,
      },
      options,
    );
  }
}

class EnvironmentsResource extends SimulationEnvironmentsResource {
  /**
   * Return a simulation environment with its contract, world, scenarios and evaluations. The request options are the
   * third argument; without one, they are also read from the second, where they were in 0.4.0.
   */
  override get(
    id: string,
    params?: SimulationEnvironmentsGetParams | RequestOptions,
    options?: RequestOptions,
  ): Promise<models.HarnessEnvironmentDetail> {
    return super.get(id, (params ?? {}) as SimulationEnvironmentsGetParams, options ?? (params as RequestOptions));
  }
}

class JobsResource extends SimulationJobsResource {
  /**
   * Return a harness job's state, stage, events, scenarios and consumption (a builder job, or a run's job). The request
   * options are the third argument; without one, they are also read from the second, where they were in 0.4.0.
   */
  override get(id: string, params?: SimulationJobsGetParams | RequestOptions, options?: RequestOptions): Promise<unknown> {
    return super.get(id, (params ?? {}) as SimulationJobsGetParams, options ?? (params as RequestOptions));
  }
}

/** `client.simulation`: every generated `simulation.*` method, plus the hand-written additions in this file. */
export class Simulation extends SimulationResource {
  override environments: EnvironmentsResource = new EnvironmentsResource(this._t);
  override jobs: JobsResource = new JobsResource(this._t);

  constructor(transport: Transport) {
    super(transport);
    this.rl.evaluations = new RlEvaluationsResource(transport);
    this.rl.runs = new RlRunsResource(transport);
  }
  /**
   * Poll a harness job (an environment build, or a run's job) until it is completed, failed or
   * canceled and its builder chat is idle (see `conversationBusy`), or until the builder asks a
   * question (see `openQuestion`). Resolves to the job.
   */
  async waitForJob(jobId: string, opts?: WaitOptions): Promise<Json> {
    return this._settledJob(new Wait(opts), jobId);
  }

  private _settledJob(wait: Wait, jobId: string): Promise<Json> {
    return wait.until(jobSettled, `job ${jobId}`, async (options) => (await this.jobs.get(jobId, {}, options)) as Json);
  }

  /**
   * Wait for a run started with `environments.run`: its job settles, then its test execution, whose
   * grading can outlast the job whatever the job's end state (a failed or canceled re-run can still
   * be grading the calls that finished). The execution is `testExecutionId`, or the job's own
   * `job.test_execution_id`; `executionStatus` is null when the run has no execution to read.
   */
  async waitForRun(jobId: string, opts?: WaitOptions & { testExecutionId?: string | null }): Promise<{ job: Json; executionStatus: string | null }> {
    const wait = new Wait(opts);
    const job = await this._settledJob(wait, jobId);
    const fromJob = field(job, "job.test_execution_id");
    const executionId = opts?.testExecutionId || (typeof fromJob === "string" ? fromJob : "");
    if (!executionId) {
      return { job, executionStatus: null };
    }
    const executionPath = `/simulate/test-executions/${pathSegment("simulation.waitForRun", "testExecutionId", executionId)}/`;
    const status = await wait.until(
      // An execution without a status cannot be waited on (the CLI's pollRun returns then too).
      (value: string) => value === "" || EXECUTION_TERMINAL.has(value),
      `test execution ${executionId}`,
      async (options) => {
        const value = field(await this._t.raw("GET", executionPath, { query: { limit: 1 } }, options), "status");
        return typeof value === "string" ? value : "";
      },
    );
    return { job, executionStatus: status || null };
  }

  /**
   * Poll an environment's agent version until its connection check leaves `pending`
   * (`preflight_status`), after `versions.createAgent`, `versions.retryAgent` or `jobs.setSecretValues`.
   */
  async waitForAgentVersion(environmentId: string, versionId: string, opts?: WaitOptions): Promise<models.HarnessVersion & { preflight_status?: string }> {
    return new Wait(opts).until(
      (version) => version.preflight_status !== "pending",
      `agent version ${versionId}`,
      async (options) => {
        const versions = await this.environments.versions.list(environmentId, options);
        const version = (versions.agent ?? []).find((v) => v?.id === versionId);
        if (!version) {
          throw new Error(`agent version ${versionId} is no longer listed for environment ${environmentId}`);
        }
        return version as models.HarnessVersion & { preflight_status?: string };
      },
    );
  }

  /** Poll a run's Insights (after `executions.insights.start`) until completed or failed. */
  async waitForInsights(testExecutionId: string, opts?: WaitOptions): Promise<models.TestExecutionDebugAnalysisResponse> {
    return new Wait(opts, HOUR_MS / 2).until(
      (analysis) => INSIGHTS_TERMINAL.has(String(analysis.status)),
      `insights of ${testExecutionId}`,
      (options) => this.executions.insights.get(testExecutionId, options),
    );
  }
}
