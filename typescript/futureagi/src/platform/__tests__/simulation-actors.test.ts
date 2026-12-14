// client.simulation.environments.actors, against a fake fetch (no backend).

import { Client } from "../client";
import type { FetchLike } from "../transport";

const BASE = "https://backend.test";
const ENV = "11111111-1111-4111-8111-11111111111a";
const H = `/simulate/api/harness-environments/${ENV}/`;
const ACTORS = { status: true, result: { actors: [], limits: {}, revision: 3 } };

type Seen = { method: string; path: string; query: URLSearchParams; body: unknown; key?: string | null };

function recording(): { fetch: FetchLike; seen: Seen[] } {
  const seen: Seen[] = [];
  const fetch: FetchLike = async (url, init) => {
    const u = new URL(url);
    const raw = init?.body ? String(init.body) : "";
    const key = new Headers(init?.headers).get("idempotency-key");
    seen.push({ method: init?.method ?? "GET", path: u.pathname, query: u.searchParams, body: raw ? JSON.parse(raw) : undefined, key });
    return new Response(JSON.stringify(ACTORS), { status: 200, headers: { "content-type": "application/json" } });
  };
  return { fetch, seen };
}

const client = (fetch: FetchLike) => new Client({ apiKey: "k", secretKey: "s", baseUrl: BASE, fetch, maxRetries: 0 });

describe("simulation environment actors", () => {
  test("list, get and validate read; create and update write the draft", async () => {
    const { fetch, seen } = recording();
    const actors = client(fetch).simulation.environments.actors;

    await actors.list(ENV);
    await actors.get(ENV, "caller", { scenario_key: "refund-flow" });
    await actors.validate(ENV, { op: "delete", actor_id: "caller" });
    await actors.create(ENV, { actor: { name: "Dispatcher" }, id: "dispatcher" });
    await actors.update(ENV, "caller", { changes: { goal: "Book a ride" } });

    expect(seen.map((s) => [s.method, s.path])).toEqual([
      ["GET", H + "actors/"],
      ["GET", H + "actors/caller/"],
      ["POST", H + "actor-validation/"],
      ["POST", H + "actors/"],
      ["PUT", H + "actors/caller/"],
    ]);
    expect(seen[1].query.get("scenario_key")).toBe("refund-flow");
    expect(seen[2].body).toEqual({ op: "delete", actor_id: "caller" });
    expect(seen[3].body).toEqual({ actor: { name: "Dispatcher" }, id: "dispatcher" });
  });

  test("delete, setLimits and acceptUnresolved", async () => {
    const { fetch, seen } = recording();
    const actors = client(fetch).simulation.environments.actors;

    await actors.delete(ENV, "coworker", { expected_revision: 3 });
    await actors.setLimits(ENV, { limits: { max_active: 2, actor_seconds_per_call: null } });
    await actors.acceptUnresolved(ENV, { policy: "refunds over 500 need a manager" });

    expect(seen.map((s) => [s.method, s.path])).toEqual([
      ["DELETE", H + "actors/coworker/"],
      ["PUT", H + "actor-limits/"],
      ["POST", H + "actor-unresolved/accept/"],
    ]);
    expect(seen[0].query.get("expected_revision")).toBe("3");
    expect(seen[1].body).toEqual({ limits: { max_active: 2, actor_seconds_per_call: null } });
    expect(seen[2].body).toEqual({ policy: "refunds over 500 need a manager" });
  });

  test("an environment refusal carries its code", async () => {
    const fetch: FetchLike = async () =>
      new Response(JSON.stringify({ error: "unresolved_not_found", message: "gone", retryable: false }), {
        status: 404,
        headers: { "content-type": "application/json" },
      });

    await expect(client(fetch).simulation.environments.actors.acceptUnresolved(ENV, { policy: "gone" })).rejects.toMatchObject({
      status: 404,
      code: "unresolved_not_found",
    });
  });

  test("a run sends an idempotency key, the one given or a new one", async () => {
    const { fetch, seen } = recording();
    const environments = client(fetch).simulation.environments;

    await environments.run(ENV, { scenario_ids: ["refund-flow"], idempotencyKey: "run-1" });
    await environments.run(ENV, { scenario_ids: ["refund-flow"] });
    await environments.run(ENV, { scenario_ids: ["refund-flow"] });

    expect(seen[0].key).toBe("run-1");
    expect(seen[1].key).toBeTruthy();
    expect(seen[1].key).not.toBe(seen[2].key);
    expect(seen[0].body).toEqual({ scenario_ids: ["refund-flow"] });
  });

  test("an empty path value is refused before any request", async () => {
    const { fetch, seen } = recording();

    await expect(client(fetch).simulation.environments.actors.get(ENV, " ")).rejects.toThrow(/is empty/);
    expect(seen).toEqual([]);
  });

  // A "." or ".." id would be resolved away by URL parsing, and the request would reach the environment's own route.
  const refused: Array<[string, RegExp, RegExp]> = [
    [".", /actor_id must not be "\." or "\.\."/, /import_id must not be "\." or "\.\."/],
    ["..", /actor_id must not be "\." or "\.\."/, /import_id must not be "\." or "\.\."/],
    ["", /actor_id is empty/, /import_id is empty/],
  ];
  test.each(refused)("actors.delete and evidenceImports.discard refuse the id %j before any request", async (bad, actorError, importError) => {
    const { fetch, seen } = recording();
    const environments = client(fetch).simulation.environments;

    const deleting = environments.actors.delete(ENV, bad, { expected_revision: 3 });
    await expect(deleting).rejects.toThrow(TypeError);
    await expect(deleting).rejects.toThrow(actorError);
    const discarding = environments.evidenceImports.discard(ENV, bad);
    await expect(discarding).rejects.toThrow(TypeError);
    await expect(discarding).rejects.toThrow(importError);
    expect(seen).toEqual([]);
  });

  test("the other actor and evidence-import calls refuse a dot-segment id before any request", async () => {
    const { fetch, seen } = recording();
    const c = client(fetch);
    const environments = c.simulation.environments;

    await expect(environments.actors.get(ENV, "..")).rejects.toThrow(TypeError);
    await expect(environments.actors.update(ENV, ".", { changes: { goal: "x" } })).rejects.toThrow(TypeError);
    await expect(environments.evidenceImports.get(ENV, "..")).rejects.toThrow(TypeError);
    await expect(environments.evidenceImports.draft(ENV, ".")).rejects.toThrow(TypeError);
    // the first id of a path as well
    await expect(environments.actors.delete("..", "caller")).rejects.toThrow(/id must not be "\." or "\.\."/);
    await expect(c.knowledgeBases.delete("..")).rejects.toThrow(TypeError);
    await expect(c.knowledgeBases.delete(".")).rejects.toThrow(TypeError);
    expect(seen).toEqual([]);
  });

  test("ids with dots that are not a whole dot segment are sent in their own segment", async () => {
    const { fetch, seen } = recording();
    const environments = client(fetch).simulation.environments;

    await environments.actors.delete(ENV, "a.b", { expected_revision: 3 });
    await environments.actors.delete(ENV, "...");
    await environments.evidenceImports.discard(ENV, "a.b");
    // a "%2e%2e" given as the id is encoded as text ("%252e%252e"), so it stays one segment
    await environments.evidenceImports.discard(ENV, "%2e%2e");

    expect(seen.map((s) => [s.method, s.path])).toEqual([
      ["DELETE", H + "actors/a.b/"],
      ["DELETE", H + "actors/.../"],
      ["DELETE", H + "evidence-imports/a.b/"],
      ["DELETE", H + "evidence-imports/%252e%252e/"],
    ]);
    expect(seen[0].query.get("expected_revision")).toBe("3");
  });

  // A run whose job has already settled (one job read) and whose execution reads as graded.
  const JOB = "/simulate/api/harness-jobs/j1/";
  function settledRun(executionId?: string): { fetch: FetchLike; paths: string[] } {
    const paths: string[] = [];
    const fetch: FetchLike = async (url) => {
      const path = new URL(url).pathname;
      paths.push(path);
      const body =
        path === JOB
          ? { status: true, result: { job: { job_id: "j1", ...(executionId ? { test_execution_id: executionId } : {}) }, status: { state: "completed" } } }
          : { status: "completed" };
      return new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
    };
    return { fetch, paths };
  }
  const FAST = { pollIntervalMs: 1 };

  test.each(["..", "."])("waitForRun refuses the execution id %j before reading the execution", async (bad) => {
    const given = settledRun();
    const giving = client(given.fetch).simulation.waitForRun("j1", { ...FAST, testExecutionId: bad });
    await expect(giving).rejects.toThrow(TypeError);
    await expect(giving).rejects.toThrow(/testExecutionId must not be "\." or "\.\."/);
    expect(given.paths).toEqual([JOB]);

    // the job's own test_execution_id as well
    const fromJob = settledRun(bad);
    await expect(client(fromJob.fetch).simulation.waitForRun("j1", FAST)).rejects.toThrow(/testExecutionId must not be "\." or "\.\."/);
    expect(fromJob.paths).toEqual([JOB]);
  });

  test("waitForRun sends an execution id with a slash as one encoded segment", async () => {
    const { fetch, paths } = settledRun();

    const run = await client(fetch).simulation.waitForRun("j1", { ...FAST, testExecutionId: "a/b" });

    expect(run.executionStatus).toBe("completed");
    expect(paths).toEqual([JOB, "/simulate/test-executions/a%2Fb/"]);
  });

  test("a run sends its seed", async () => {
    const { fetch, seen } = recording();

    await client(fetch).simulation.environments.run(ENV, { scenario_ids: ["refund-flow"], trials: 1, seed: "7" });

    expect([seen[0].method, seen[0].path]).toEqual(["POST", H + "run/"]);
    expect(seen[0].body).toEqual({ scenario_ids: ["refund-flow"], trials: 1, seed: "7" });
  });
});
