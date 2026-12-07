// RL v1 operations on client.simulation, against a fake fetch (no backend).

import { Client } from "../client";
import type { FetchLike } from "../transport";

const BASE = "https://backend.test";
const EVAL_ID = "33333333-3333-4333-8333-33333333333a";
const RUN_ID = "44444444-4444-4444-8444-44444444444a";
const RL = "/simulate/api/rl/v1/";

type Seen = { method: string; path: string; query: Record<string, string>; body: unknown };

function recording(result: unknown = {}): { fetch: FetchLike; seen: Seen[] } {
  const seen: Seen[] = [];
  const fetch: FetchLike = async (url, init) => {
    const u = new URL(url);
    const raw = init?.body ? String(init.body) : "";
    seen.push({
      method: init?.method ?? "GET",
      path: u.pathname,
      query: Object.fromEntries(u.searchParams),
      body: raw ? JSON.parse(raw) : undefined,
    });
    return new Response(JSON.stringify({ status: true, result }), {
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
      policy: { kind: "openai" },
      env_name: "deals-desk",
      trials: 2,
    });
    await sim.rl.evaluations.get(EVAL_ID);
    await sim.rl.runs.create({
      policy: { kind: "openai" },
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
      policy: { kind: "openai" },
      env_name: "deals-desk",
      trials: 2,
    });
    expect(seen[2].body).toEqual({
      policy: { kind: "openai" },
      env_name: "deals-desk",
      task_specs: ["t1"],
      trials: 1,
    });
  });
});
