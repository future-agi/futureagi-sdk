// The versioned agent and environment operations on client.agents and client.simulation, against a fake fetch (no backend).

import { Client } from "../client";
import type { FetchLike } from "../transport";

const BASE = "https://backend.test";
const AGENT = "22222222-2222-4222-8222-22222222222a";
const VERSION = "33333333-3333-4333-8333-33333333333a";
const ENV = "11111111-1111-4111-8111-11111111111a";
const RUN = "44444444-4444-4444-8444-44444444444a";
const CALL = "55555555-5555-4555-8555-55555555555a";
const SCAN = "66666666-6666-4666-8666-66666666666a";
const A = `/simulate/agent-definitions/${AGENT}/`;
const H = `/simulate/api/harness-environments/${ENV}/`;
const V3 = `/simulate/v3/test-executions/${RUN}/`;

type Seen = { method: string; path: string; query: Record<string, string>; body: unknown; key: string | null };

function recording(result: unknown = {}): { fetch: FetchLike; seen: Seen[] } {
  const seen: Seen[] = [];
  const fetch: FetchLike = async (url, init) => {
    const u = new URL(url);
    const raw = init?.body ? String(init.body) : "";
    const key = new Headers(init?.headers).get("idempotency-key");
    seen.push({ method: init?.method ?? "GET", path: u.pathname, query: Object.fromEntries(u.searchParams), body: raw ? JSON.parse(raw) : undefined, key });
    if (init?.method === "DELETE") return new Response(null, { status: 204 });
    return new Response(JSON.stringify({ status: true, result }), { status: 200, headers: { "content-type": "application/json" } });
  };
  return { fetch, seen };
}

const client = (fetch: FetchLike) => new Client({ apiKey: "k", secretKey: "s", baseUrl: BASE, fetch, maxRetries: 0 });

describe("versioned agent operations", () => {
  test("connect, scan, preflight, found check and every version action", async () => {
    const { fetch, seen } = recording();
    const agents = client(fetch).agents;

    await agents.connect({ kind: "github", name: "support", repository: "acme/agent", subfolder: "bot", entry: "main.py" });
    await agents.scans.create({ kind: "archive", archive_artifact_id: "art-1" });
    await agents.scans.get(SCAN);
    await agents.buildPreflight(AGENT, { version_id: VERSION });
    await agents.confirmFoundCheck(AGENT);
    await agents.versions.change(AGENT, { kind: "credentials", secret_values: { API_TOKEN: "t" }, remove_names: ["OLD"] });
    await agents.versions.values(AGENT, VERSION);
    await agents.versions.retry(AGENT, VERSION);
    await agents.versions.discard(AGENT, VERSION);
    await agents.versions.setProduction(AGENT, VERSION);

    expect(seen.map((s) => [s.method, s.path])).toEqual([
      ["POST", "/simulate/agents/connect/"],
      ["POST", "/simulate/agents/scan/"],
      ["GET", `/simulate/agents/scan/${SCAN}/`],
      ["GET", A + "build-preflight/"],
      ["POST", A + "found-check/"],
      ["POST", A + "versions/change/"],
      ["GET", A + `versions/${VERSION}/values/`],
      ["POST", A + `versions/${VERSION}/retry/`],
      ["POST", A + `versions/${VERSION}/discard/`],
      ["POST", A + `versions/${VERSION}/production/`],
    ]);
    expect(seen[0].body).toEqual({ kind: "github", name: "support", repository: "acme/agent", subfolder: "bot", entry: "main.py" });
    expect(seen[1].body).toEqual({ kind: "archive", archive_artifact_id: "art-1" });
    expect(seen[3].query).toEqual({ version_id: VERSION });
    expect(seen[5].body).toEqual({ kind: "credentials", secret_values: { API_TOKEN: "t" }, remove_names: ["OLD"] });
  });
});

describe("versioned environment operations", () => {
  test("agent policy, run comparison, drafts, versions and starting records", async () => {
    const { fetch, seen } = recording();
    const environments = client(fetch).simulation.environments;

    await environments.setAgentPolicy(ENV, { policy: "pinned", version_id: VERSION });
    await environments.compareRuns(ENV, { runs: `${RUN},${CALL}`, group_by: "goal", page: 2, page_size: 50 });
    await environments.drafts.decide(ENV, { expected_revisions: { suite: 3 }, decisions: [{ remaining: true, decision: "accepted" }] });
    await environments.drafts.discard(ENV, "suite");
    await environments.versions.discardAgent(ENV, VERSION);
    await environments.versions.lockPreview(ENV);
    await environments.versions.lock(ENV, { environment_version_id: "ev1", suite_version_id: "sv1" });
    await environments.versions.unlock(ENV, { locked_version_id: "lv1" });
    await environments.scenarios.startingRecords(ENV, "refund-flow");
    await environments.scenarios.reworkStartingRecord(ENV, "refund-flow", { path: ["customer"], table: "customers", key: "c-2" });
    await client(fetch).simulation.jobs.scenarios.coverage(ENV);

    expect(seen.map((s) => [s.method, s.path])).toEqual([
      ["POST", H + "agent-policy/"],
      ["GET", H + "compare-runs/"],
      ["POST", H + "drafts/review/decisions/"],
      ["DELETE", H + "drafts/suite/"],
      ["POST", H + `versions/agent/${VERSION}/discard/`],
      ["GET", H + "versions/lock-preview/"],
      ["POST", H + "versions/lock/"],
      ["POST", H + "versions/unlock/"],
      ["GET", H + "scenarios/refund-flow/starting-records/"],
      ["POST", H + "scenarios/refund-flow/starting-records/rework/"],
      ["GET", `/simulate/api/harness-jobs/${ENV}/scenarios/coverage/`],
    ]);
    expect(seen[0].body).toEqual({ policy: "pinned", version_id: VERSION });
    expect(seen[1].query).toEqual({ runs: `${RUN},${CALL}`, group_by: "goal", page: "2", page_size: "50" });
    expect(seen[2].body).toEqual({ expected_revisions: { suite: 3 }, decisions: [{ remaining: true, decision: "accepted" }] });
    expect(seen[6].body).toEqual({ environment_version_id: "ev1", suite_version_id: "sv1" });
    expect(seen[7].body).toEqual({ locked_version_id: "lv1" });
    expect(seen[9].body).toEqual({ path: ["customer"], table: "customers", key: "c-2" });
  });

  test("compare runs returns the whole page with the runs it compares", async () => {
    const page = { baseline_execution_id: RUN, runs: [{ id: RUN }], page: 1, page_size: 50, total_pages: 3, rows: [{ scenario_key: "refund-flow" }] };
    const { fetch } = recording(page);

    const result = await client(fetch).simulation.environments.compareRuns(ENV, { runs: RUN });

    expect(result.baseline_execution_id).toBe(RUN);
    expect(result.total_pages).toBe(3);
    expect(result.rows).toHaveLength(1);
  });
});

describe("run operations", () => {
  test("analytics, reliability, trial routes and call traces", async () => {
    const { fetch, seen } = recording();
    const executions = client(fetch).simulation.executions;

    await executions.runAnalytics(RUN);
    await executions.reliability(RUN);
    await executions.trialRoutes(RUN, { scenario_key: "refund-flow", tool_calls: true, compare: "3,1" });
    await executions.callTraces(RUN, { call_execution_id: CALL });

    expect(seen.map((s) => [s.method, s.path])).toEqual([
      ["GET", V3 + "analytics/"],
      ["GET", V3 + "reliability/"],
      ["GET", V3 + "trial-routes/"],
      ["GET", V3 + "traces/"],
    ]);
    expect(seen[2].query).toEqual({ scenario_key: "refund-flow", tool_calls: "true", compare: "3,1" });
    expect(seen[3].query).toEqual({ call_execution_id: CALL });
  });
});

describe("idempotency keys", () => {
  test("a builder job sends an idempotency key, the one given or a new one", async () => {
    const { fetch, seen } = recording();
    const jobs = client(fetch).simulation.jobs;
    const job = { agent: { kind: "existing" }, artifacts: { level: "standard" } };

    await jobs.create({ ...job, idempotencyKey: "job-1" });
    await jobs.create(job);
    await jobs.create(job);
    await jobs.create(job, { headers: { "Idempotency-Key": "from-options" } });

    expect(seen[0].key).toBe("job-1");
    expect(seen[1].key).toBeTruthy();
    expect(seen[1].key).not.toBe(seen[2].key);
    expect(seen[3].key).toBe("from-options");
    expect(seen[0].body).toEqual(job);
  });
});
