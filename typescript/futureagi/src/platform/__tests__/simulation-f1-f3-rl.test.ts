// RL v1 operations on client.simulation, against a fake fetch (no backend).

import { Client } from "../client";
import { NotFoundError } from "../errors";
import type { RlEvalPolicy, RlRunPolicy } from "../resources/simulation";
import type { FetchLike } from "../transport";

const BASE = "https://backend.test";
const EVAL_ID = "33333333-3333-4333-8333-33333333333a";
const RUN_ID = "44444444-4444-4444-8444-44444444444a";
const RL = "/simulate/api/rl/v1/";
const POLICY: RlRunPolicy = { base_url: "https://trainer.test/v1", api_key: "tok-test" };
const EVAL_POLICY: RlEvalPolicy = { ...POLICY, model: "m1" };
// @ts-expect-error RlRunPolicy rejects unknown keys
const _badRunPolicy: RlRunPolicy = { ...POLICY, extra: 1 };
// @ts-expect-error RlEvalPolicy rejects unknown keys
const _badEvalPolicy: RlEvalPolicy = { ...EVAL_POLICY, extra: 1 };
void _badRunPolicy;
void _badEvalPolicy;

const RUNNING_EVAL_PAYLOAD = {
  evaluation_id: EVAL_ID,
  env_name: "deals-desk",
  checkpoint_id: "ckpt-1",
  mode: "policy_only",
  split: "test",
  state: "running",
  stop_reason: null,
  trials_per_task: 2,
  test_tasks: 5,
  total: 10,
  graded: 4,
  passed: null,
  failed: null,
  ungraded: 0,
  running: 4,
  waiting: 2,
  ungraded_by: {},
  pass_rate: null,
  pass_rate_wilson_95: null,
  coverage_too_low: false,
  limited_validation: false,
  test_exposures: 1,
  reward_definition: "binary",
  provenance: {
    environment: { name: "deals-desk", digest: "sha256:aaa" },
    suite: { name: "s1", digest: "sha256:bbb" },
  },
  created_at: "2026-12-07T00:00:00Z",
  ended_at: null,
};

const RUN_CREATE_PAYLOAD = {
  run_id: RUN_ID,
  env_name: "deals-desk",
  split: "train",
  task_specs: ["t1"],
  trials: 1,
  episodes: 2,
  policy: { base_url: "https://trainer.test/v1" },
  state: "running",
};

const RUN_EPISODES_PAYLOAD = {
  ...RUN_CREATE_PAYLOAD,
  episodes: [
    {
      episode_id: "ep-1",
      task_spec: "t1",
      trial_index: 0,
      finished: true,
      reward: 1.0,
      grading: { graded: true, status: "passed", reward_definition: "binary" },
      transcript: [{ role: "user", content: "hi" }],
      policy_calls: 1,
    },
    {
      episode_id: "ep-2",
      task_spec: "t1",
      trial_index: 1,
      finished: false,
      reward: null,
      grading: null,
      transcript: null,
      policy_calls: null,
    },
  ],
};

type Seen = { method: string; path: string; query: Record<string, string>; headers: Record<string, string>; body: unknown };

function recording(payload: unknown = {}): { fetch: FetchLike; seen: Seen[] } {
  const seen: Seen[] = [];
  const fetch: FetchLike = async (url, init) => {
    const u = new URL(url);
    const raw = init?.body ? String(init.body) : "";
    const headers: Record<string, string> = {};
    new Headers(init?.headers).forEach((value, key) => {
      headers[key] = value;
    });
    seen.push({
      method: init?.method ?? "GET",
      path: u.pathname,
      query: Object.fromEntries(u.searchParams),
      headers,
      body: raw ? JSON.parse(raw) : undefined,
    });
    return new Response(JSON.stringify(payload), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  return { fetch, seen };
}

const client = (fetch: FetchLike) => new Client({ apiKey: "k", secretKey: "s", baseUrl: BASE, fetch, maxRetries: 0 });

describe("simulation RL v1", () => {
  test("every operation sends its expected method, path, and body", async () => {
    const { fetch, seen } = recording();
    const sim = client(fetch).simulation;

    await sim.rl.evaluations.create({
      checkpoint_id: "ckpt-1",
      mode: "hosted_agent",
      policy: POLICY,
      env_name: "deals-desk",
      trials: 2,
    });
    await sim.rl.evaluations.get(EVAL_ID);
    await sim.rl.runs.create({
      policy: POLICY,
      env_name: "deals-desk",
      task_specs: ["t1"],
      trials: 1,
    });
    await sim.rl.runs.episodes(RUN_ID);

    expect(seen.map((s) => [s.method, s.path])).toEqual([
      ["POST", RL + "evaluations/"],
      ["GET", RL + `evaluations/${EVAL_ID}/`],
      ["POST", RL + "runs/"],
      ["GET", RL + `runs/${RUN_ID}/episodes/`],
    ]);

    expect(seen[0].body).toEqual({
      checkpoint_id: "ckpt-1",
      mode: "hosted_agent",
      policy: POLICY,
      env_name: "deals-desk",
      trials: 2,
    });
    expect(seen[2].body).toEqual({
      policy: POLICY,
      env_name: "deals-desk",
      task_specs: ["t1"],
      trials: 1,
    });
  });

  test("parses RL evaluation and run episodes payloads", async () => {
    const { fetch: evalFetch } = recording(RUNNING_EVAL_PAYLOAD);
    const evalResult = await client(evalFetch).simulation.rl.evaluations.get(EVAL_ID);
    expect(evalResult.evaluation_id).toBe(EVAL_ID);
    expect(evalResult.passed).toBeNull();
    expect(evalResult.pass_rate).toBeNull();
    expect(evalResult.provenance?.environment).toEqual({ name: "deals-desk", digest: "sha256:aaa" });

    const { fetch: runCreateFetch } = recording(RUN_CREATE_PAYLOAD);
    const runResult = await client(runCreateFetch).simulation.rl.runs.create({ policy: POLICY });
    expect(runResult.run_id).toBe(RUN_ID);
    expect(runResult.episodes).toBe(2);

    const { fetch: episodesFetch } = recording(RUN_EPISODES_PAYLOAD);
    const episodesResult = await client(episodesFetch).simulation.rl.runs.episodes(RUN_ID);
    expect(episodesResult.episodes).toHaveLength(2);
    expect(episodesResult.episodes?.[0]?.reward).toBe(1.0);
    expect(episodesResult.episodes?.[1]?.reward).toBeNull();
  });

  test("unrouted 404 on evaluations gives a clear message while structured 404 preserves backend code", async () => {
    const html404: FetchLike = async () => new Response("<h1>Not Found</h1>", { status: 404 });
    const sim = client(html404).simulation;
    await expect(sim.rl.evaluations.create({ checkpoint_id: "ckpt-1", mode: "policy_only", policy: POLICY })).rejects.toThrow(
      "this server does not support RL evaluations yet",
    );
    await expect(sim.rl.evaluations.get(EVAL_ID)).rejects.toThrow("this server does not support RL evaluations yet");

    const api404: FetchLike = async () =>
      new Response(JSON.stringify({ error: "evaluation_not_found", message: "No such evaluation." }), {
        status: 404,
        headers: { "content-type": "application/json" },
      });
    try {
      await client(api404).simulation.rl.evaluations.get(EVAL_ID);
      throw new Error("expected NotFoundError");
    } catch (err) {
      expect(err).toBeInstanceOf(NotFoundError);
      expect((err as NotFoundError).code).toBe("evaluation_not_found");
      expect((err as NotFoundError).message).toContain("No such evaluation.");
    }
  });

  test("rl.evaluations.create and rl.runs.create send Idempotency-Key header", async () => {
    const { fetch, seen } = recording();
    const sim = client(fetch).simulation;

    await sim.rl.evaluations.create({ checkpoint_id: "ckpt-1", mode: "policy_only", policy: POLICY });
    await sim.rl.runs.create({ policy: POLICY });
    await sim.rl.evaluations.create({
      checkpoint_id: "ckpt-1",
      mode: "policy_only",
      policy: POLICY,
      idempotencyKey: "eval-key-1",
    });
    await sim.rl.runs.create({ policy: POLICY, idempotencyKey: "run-key-1" });

    expect(seen.every((s) => Boolean(s.headers["idempotency-key"]))).toBe(true);
    expect(seen[2].headers["idempotency-key"]).toBe("eval-key-1");
    expect(seen[3].headers["idempotency-key"]).toBe("run-key-1");
  });

  test("rl.evaluations.create and rl.runs.create omit explicit null on optional fields", async () => {
    const { fetch, seen } = recording();
    const sim = client(fetch).simulation;

    await sim.rl.evaluations.create({
      checkpoint_id: "ckpt-1",
      mode: "policy_only",
      policy: POLICY,
      env_name: null,
      trials: null,
      agent_prompt: null,
    });
    await sim.rl.runs.create({
      policy: POLICY,
      env_name: null,
      task_specs: null,
      trials: null,
    });

    expect(seen[0].body).toEqual({
      checkpoint_id: "ckpt-1",
      mode: "policy_only",
      policy: POLICY,
    });
    expect(seen[1].body).toEqual({
      policy: POLICY,
    });
  });
});
