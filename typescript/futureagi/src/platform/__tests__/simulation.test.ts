// client.simulation's hand-written wait helpers, against a fake fetch (no backend).

import { Client } from "../client";
import {
  APIConnectionError, APIError, conversationBusy, InternalServerError, NotFoundError, openQuestion, RateLimitError, WaitTimeoutError,
} from "../index";
import type { FetchLike } from "../transport";

const BASE = "https://backend.test";
const JOB = "/simulate/api/harness-jobs/j1/";
const VERSIONS = "/simulate/api/harness-environments/e1/versions/";
const FAST = { pollIntervalMs: 1 };

const ok = (result: unknown) => ({ status: true, result });
const job = (state: string, extra: Record<string, unknown> = {}) => ({ job: { job_id: "j1" }, status: { state }, ...extra });

/** routes: path -> bodies, answered in order; the last one repeats. Records the paths. */
function scripted(routes: Record<string, unknown[]>): { fetch: FetchLike; seen: string[] } {
  const seen: string[] = [];
  const fetch: FetchLike = async (url) => {
    const path = new URL(url).pathname;
    seen.push(path);
    const queue = routes[path];
    const body = queue.length > 1 ? queue.shift() : queue[0];
    return new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
  };
  return { fetch, seen };
}

const client = (fetch: FetchLike) => new Client({ apiKey: "k", secretKey: "s", baseUrl: BASE, fetch, maxRetries: 0 });

describe("simulation wait helpers", () => {
  test("waitForJob polls until a terminal state", async () => {
    const { fetch, seen } = scripted({ [JOB]: [ok(job("running")), ok(job("running")), ok(job("completed"))] });
    const result = await client(fetch).simulation.waitForJob("j1", FAST);
    expect((result.status as { state: string }).state).toBe("completed");
    expect(seen).toEqual([JOB, JOB, JOB]);
  });

  test("waitForJob stops at an open question, not at one already answered", async () => {
    const question = { message_id: "q1", prompt: "Docker or Python?" };
    const asked = job("running", { conversation: { blocking_input: question, messages: [] } });
    const answered = job("running", { conversation: { blocking_input: question, messages: [{ reply_to: "q1" }] } });
    const { fetch, seen } = scripted({ [JOB]: [ok(answered), ok(asked)] });
    const result = await client(fetch).simulation.waitForJob("j1", FAST);
    expect(openQuestion(result)).toEqual(question);
    expect(seen).toHaveLength(2);
    expect(openQuestion(answered)).toBeNull();
  });

  test("waitForJob waits for a busy builder chat on a finished build", async () => {
    const live = { available: true };
    const busy = job("completed", { conversation: { state: "responding", runtime: live, messages: [] } });
    const queued = job("completed", { conversation: { state: "idle", runtime: live, messages: [{ role: "user", state: "queued" }] } });
    const invoking = job("completed", { conversation: { state: "idle", active_invocation_id: "inv1", runtime: live } });
    const idle = job("completed", { conversation: { state: "idle", runtime: live, messages: [{ role: "user", state: "delivered" }] } });
    const { fetch, seen } = scripted({ [JOB]: [ok(busy), ok(queued), ok(invoking), ok(idle)] });
    const result = await client(fetch).simulation.waitForJob("j1", FAST);
    expect((result.conversation as { state: string }).state).toBe("idle");
    expect(seen).toHaveLength(4);
    expect(conversationBusy(busy)).toBe(true);
    expect(conversationBusy(job("completed", { conversation: { state: "responding", runtime: { available: false } } }))).toBe(false);
  });

  test("waitForJob times out with WaitTimeoutError and rejects a non-positive timeout", async () => {
    const { fetch } = scripted({ [JOB]: [ok(job("running"))] });
    await expect(client(fetch).simulation.waitForJob("j1", { timeoutMs: 5, pollIntervalMs: 5 })).rejects.toBeInstanceOf(WaitTimeoutError);
    await expect(client(fetch).simulation.waitForJob("j1", { timeoutMs: 0 })).rejects.toBeInstanceOf(RangeError);
  });

  test("a wait uses its whole time when the interval is longer, and reads once more at the end", async () => {
    const { fetch, seen } = scripted({ [JOB]: [ok(job("running")), ok(job("completed"))] });
    const started = Date.now();
    const result = await client(fetch).simulation.waitForJob("j1", { timeoutMs: 200, pollIntervalMs: 60_000 });
    expect((result.status as { state: string }).state).toBe("completed");
    expect(Date.now() - started).toBeGreaterThanOrEqual(190);
    expect(seen).toHaveLength(2);
  });

  describe("a request that is under way when the time is up", () => {
    const pause = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
    const reply = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
      new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });
    /** Waits for a job with a client that tries again, and returns the outcome, its time and the number of requests. */
    const waitFor = async (answer: FetchLike, options = {}, timeoutMs = 100) => {
      let calls = 0;
      const counted: FetchLike = (url, init) => {
        calls += 1;
        return answer(url, init);
      };
      const patient = new Client({ apiKey: "k", secretKey: "s", baseUrl: BASE, fetch: counted, maxRetries: 5, ...options });
      const started = Date.now();
      const result: any = await patient.simulation.waitForJob("j1", { timeoutMs, pollIntervalMs: 60_000 }).catch((e) => e);
      return { result, ms: Date.now() - started, calls };
    };

    test("returns its answer when that says finished, however late", async () => {
      const { result, ms, calls } = await waitFor(() => pause(400).then(() => reply(ok(job("completed")))));
      expect(result.status.state).toBe("completed");
      expect(ms).toBeGreaterThanOrEqual(390);
      expect(calls).toBe(1);
    });

    test("ends the wait with a WaitTimeoutError when the job still runs", async () => {
      const { result, calls } = await waitFor(() => pause(300).then(() => reply(ok(job("running")))));
      expect([result.constructor, result.name, result.message, calls]).toEqual([WaitTimeoutError, "WaitTimeoutError", "job j1 did not finish within 100ms", 1]);
      expect(result).not.toBeInstanceOf(APIConnectionError);
    });

    test("is not sent again without an answer, and gives an error of both classes", async () => {
      const stalled: FetchLike = (_url, init) =>
        new Promise((_resolve, reject) => init.signal!.addEventListener("abort", () => reject(init.signal!.reason)));
      const { result, ms, calls } = await waitFor(stalled, { timeout: 300 });
      expect(result).toBeInstanceOf(APIConnectionError);
      expect(result).toBeInstanceOf(WaitTimeoutError);
      expect([result.name, result.message]).toEqual(["APIConnectionError", "job j1 did not finish within 100ms; the server did not answer the last request"]);
      expect(result.cause).toBeInstanceOf(APIConnectionError);
      expect(result.cause).not.toBeInstanceOf(WaitTimeoutError);
      expect(ms).toBeLessThan(1_500);
      expect(calls).toBe(1);
    });

    test.each([
      [503, InternalServerError],
      [429, RateLimitError],
      [408, APIError],
    ])("is not sent again after a %i, and gives an error of both classes", async (status, type) => {
      const busy = { message: "busy", code: "later" };
      const { result, calls } = await waitFor(() => pause(200).then(() => reply(busy, status, { "retry-after": "20", "x-request-id": "r1" })));
      expect(result.constructor).toBe(type);
      expect(result).toBeInstanceOf(WaitTimeoutError);
      expect(result).toMatchObject({ message: `job j1 did not finish within 100ms; the last answer was ${status} busy`, status, code: "later", body: busy, requestId: "r1" });
      expect(calls).toBe(1);
    });

    test("a pause before another try ends at the limit, where the last one starts", async () => {
      const answers = [reply({}, 503, { "retry-after": "20" }), reply(ok(job("completed")))];
      const { result, ms, calls } = await waitFor(async () => answers.shift()!);
      expect(result.status.state).toBe("completed");
      expect(ms).toBeGreaterThanOrEqual(95);
      expect(ms).toBeLessThan(2_000);
      expect(calls).toBe(2);
    });

    test("an error before the limit is the client's own, after its usual tries", async () => {
      const failing: FetchLike = async () => reply({ message: "down" }, 500, { "retry-after": "0" });
      const down = await waitFor(failing, { maxRetries: 2 }, 5_000);
      expect([down.result.constructor, down.result.message, down.calls]).toEqual([InternalServerError, "500 down", 3]);
      expect(down.result).not.toBeInstanceOf(WaitTimeoutError);
      // An answer that is never tried again is the client's own error at any time.
      const late = await waitFor(() => pause(200).then(() => reply({ message: "gone" }, 404)));
      expect([late.result.constructor, late.result.message, late.calls]).toEqual([NotFoundError, "404 gone", 1]);
      expect(late.result).not.toBeInstanceOf(WaitTimeoutError);
    });
  });

  test("waitForRun shares one limit between the job and its execution, and reports the caller's", async () => {
    const { fetch } = scripted({ [JOB]: [ok(job("completed"))], "/simulate/test-executions/te1/": [{ status: "evaluating" }] });
    const wait = client(fetch).simulation.waitForRun("j1", { timeoutMs: 50, pollIntervalMs: 60_000, testExecutionId: "te1" });
    await expect(wait).rejects.toThrow("test execution te1 did not finish within 50ms");
  });

  test("a limit that a timer cannot hold is a limit all the same", async () => {
    const { fetch } = scripted({ [JOB]: [ok(job("running")), ok(job("completed"))] });
    expect(await client(fetch).simulation.waitForJob("j1", { timeoutMs: Infinity, pollIntervalMs: 1 })).toMatchObject({ status: { state: "completed" } });
  });

  test("waitForRun waits for grading after a completed, failed or canceled job", async () => {
    const te = "/simulate/test-executions/te1/";
    const graded = scripted({ [JOB]: [ok(job("completed"))], [te]: [{ status: "evaluating" }, { status: "completed" }] });
    const run = await client(graded.fetch).simulation.waitForRun("j1", { ...FAST, testExecutionId: "te1" });
    expect(run.executionStatus).toBe("completed");
    expect(graded.seen).toEqual([JOB, te, te]);

    for (const state of ["failed", "canceled"]) {
      const rerun = scripted({ [JOB]: [ok(job(state))], [te]: [{ status: "evaluating" }, { status: "failed" }] });
      const result = await client(rerun.fetch).simulation.waitForRun("j1", { ...FAST, testExecutionId: "te1" });
      expect(result.executionStatus).toBe("failed");
      expect(rerun.seen).toEqual([JOB, te, te]);
    }
  });

  test("waitForRun takes the execution id from the job and stops on a missing status", async () => {
    const te = "/simulate/test-executions/te9/";
    const fromJob = scripted({ [JOB]: [ok({ ...job("completed"), job: { job_id: "j1", test_execution_id: "te9" } })], [te]: [{}] });
    expect((await client(fromJob.fetch).simulation.waitForRun("j1", FAST)).executionStatus).toBeNull();
    expect(fromJob.seen).toEqual([JOB, te]);
    const none = scripted({ [JOB]: [ok(job("completed"))] });
    expect((await client(none.fetch).simulation.waitForRun("j1", FAST)).executionStatus).toBeNull();
    expect(none.seen).toEqual([JOB]);
  });

  test("202 operations are typed, and persona update takes lists", async () => {
    const run = scripted({ "/simulate/api/harness-environments/e1/run/": [ok({ job_id: "j1", test_execution_id: "te1" })] });
    const started = await client(run.fetch).simulation.environments.run("e1", { scenario_ids: ["1"] });
    const jobId: string | null | undefined = started.job_id; // HarnessRunCreateResponse, not unknown
    expect(jobId).toBe("j1");
    const persona = scripted({ "/simulate/api/personas/p1/": [ok({ id: "p1", name: "x", gender: ["female"] })] });
    await client(persona.fetch).simulation.personas.update("p1", { name: "x", gender: ["female"], keywords: ["refund"] });
  });

  test("waitForAgentVersion polls until the check leaves pending, and fails if the version vanishes", async () => {
    const versions = (check: string) => ok({ agent: [{ id: "v1", preflight_status: "passed" }, { id: "v2", preflight_status: check }], environment: [], suite: [] });
    const { fetch, seen } = scripted({ [VERSIONS]: [versions("pending"), versions("failed")] });
    const version = await client(fetch).simulation.waitForAgentVersion("e1", "v2", FAST);
    expect(version.preflight_status).toBe("failed");
    expect(seen).toHaveLength(2);

    const gone = scripted({ [VERSIONS]: [ok({ agent: [], environment: [], suite: [] })] });
    await expect(client(gone.fetch).simulation.waitForAgentVersion("e1", "v2", FAST)).rejects.toThrow(/no longer listed/);
  });

  test("waitForInsights polls until terminal", async () => {
    const path = "/simulate/test-executions/te1/debug-analysis/";
    const { fetch, seen } = scripted({ [path]: [ok({ test_execution_id: "te1", status: "running" }), ok({ test_execution_id: "te1", status: "completed" })] });
    const analysis = await client(fetch).simulation.waitForInsights("te1", FAST);
    expect(analysis.status).toBe("completed");
    expect(seen).toHaveLength(2);
  });
});
