import { Client } from "../client";
import type { SimulationEnvironmentsRunParams } from "../resources/base";
import type { FetchLike } from "../transport";

const BASE = "https://backend.test";
const ENV_ID = "env-123";
const RUN_PATH = `/simulate/api/harness-environments/${ENV_ID}/run/`;
const PLAN_PATH = `/simulate/api/harness-environments/${ENV_ID}/run-plan/`;

describe("simulation.environments.run max_credits contract", () => {
  test("serializes max_credits in POST body and omits it when unset", async () => {
    const requests: Array<{ method: string; path: string; body: Record<string, unknown> }> = [];
    const fetch: FetchLike = async (url, init) => {
      const path = new URL(url).pathname;
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      requests.push({ method: init?.method ?? "GET", path, body });
      return new Response(
        JSON.stringify({ job_id: "job-1", test_execution_id: "te-1", status: "queued" }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    };

    const client = new Client({
      apiKey: "k",
      secretKey: "s",
      baseUrl: BASE,
      fetch,
      maxRetries: 0,
    });

    const paramsWithCap: SimulationEnvironmentsRunParams = { trials: 1, max_credits: 2 };
    const started = await client.simulation.environments.run(ENV_ID, paramsWithCap);
    expect(started.test_execution_id).toBe("te-1");
    expect(requests).toEqual([
      { method: "POST", path: RUN_PATH, body: { trials: 1, max_credits: 2 } },
    ]);

    requests.length = 0;
    await client.simulation.environments.run(ENV_ID, { trials: 1 });
    expect(requests).toEqual([{ method: "POST", path: RUN_PATH, body: { trials: 1 } }]);
    expect("max_credits" in requests[0].body).toBe(false);
  });

  test("runPlan returns the server cost estimate", async () => {
    const fetch: FetchLike = async (url, init) => {
      const parsed = new URL(url);
      expect(init?.method ?? "GET").toBe("GET");
      expect(parsed.pathname).toBe(PLAN_PATH);
      expect(parsed.searchParams.get("trials")).toBe("2");
      return new Response(
        JSON.stringify({
          runnable: true,
          trials: 2,
          calls: 10,
          cost: {
            available: true,
            low: 12.5,
            high: 18.0,
            basis_runs: 3,
            max_allowed: 500,
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    };

    const client = new Client({
      apiKey: "k",
      secretKey: "s",
      baseUrl: BASE,
      fetch,
      maxRetries: 0,
    });

    const plan = await client.simulation.environments.runPlan(ENV_ID, { trials: 2 });
    expect(plan.runnable).toBe(true);
    expect(plan.cost?.available).toBe(true);
    expect(plan.cost?.low).toBe(12.5);
    expect(plan.cost?.high).toBe(18.0);
    expect(plan.cost?.max_allowed).toBe(500);
  });
});
