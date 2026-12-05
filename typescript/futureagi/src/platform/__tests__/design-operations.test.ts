import { Client } from "../client";
import type { FetchLike } from "../transport";

const BASE = "https://backend.test";
const AGENT = "22222222-2222-4222-8222-22222222222a";
const VERSION = "33333333-3333-4333-8333-33333333333a";
const OTHER = "33333333-3333-4333-8333-33333333333b";
const ENV = "11111111-1111-4111-8111-11111111111a";
const EDIT = "0123456789abcdef0123456789abcdef";
const REVISION = "a".repeat(64);
const A = `/simulate/agent-definitions/${AGENT}/versions/${VERSION}/`;
const H = `/simulate/api/harness-environments/${ENV}/`;

type Seen = { method: string; path: string; query: Array<[string, string]>; body: unknown };

function recording(result: unknown = {}): { fetch: FetchLike; seen: Seen[] } {
  const seen: Seen[] = [];
  const fetch: FetchLike = async (url, init) => {
    const u = new URL(url);
    const raw = init?.body ? String(init.body) : "";
    seen.push({ method: init?.method ?? "GET", path: u.pathname, query: [...u.searchParams.entries()], body: raw ? JSON.parse(raw) : undefined });
    const status = u.pathname.endsWith("/build/retry/") ? 202 : 200;
    return new Response(JSON.stringify({ status: true, result }), { status, headers: { "content-type": "application/json" } });
  };
  return { fetch, seen };
}

const client = (fetch: FetchLike) => new Client({ apiKey: "k", secretKey: "s", baseUrl: BASE, fetch, maxRetries: 0 });

describe("environment design operations", () => {
  test("design review, scratch design and build retry", async () => {
    const { fetch, seen } = recording();
    const environments = client(fetch).simulation.environments;

    await environments.designReview.get(ENV);
    await environments.designReview.edit(ENV, { op: "edit", kind: "rule", id: "r1", text: "Refund within 30 days" });
    await environments.designReview.undoEdit(ENV, EDIT);
    await environments.designReview.impact(ENV, { kind: "table", id: "orders" });
    await environments.designReview.approve(ENV, { revision: REVISION });
    await environments.designReview.retrySource(ENV);
    await environments.designReview.removeSource(ENV, { key: "doc-1" });
    await environments.designReview.discard(ENV);
    await environments.scratchDesign.get(ENV);
    await environments.scratchDesign.edit(ENV, { op: "remove", section: "tools", index: 2 });
    await environments.scratchDesign.undoEdit(ENV, EDIT);
    await environments.scratchDesign.impact(ENV, { section: "records", index: 0 });
    await environments.scratchDesign.approve(ENV, { revision: REVISION });
    await environments.retryBuild(ENV);

    expect(seen.map((s) => [s.method, s.path])).toEqual([
      ["GET", H + "design-review/"],
      ["POST", H + "design-review/edits/"],
      ["DELETE", H + `design-review/edits/${EDIT}/`],
      ["GET", H + "design-review/impact/"],
      ["POST", H + "design-review/approve/"],
      ["POST", H + "design-review/sources/retry/"],
      ["POST", H + "design-review/sources/remove/"],
      ["POST", H + "design-review/discard/"],
      ["GET", H + "design-edits/"],
      ["POST", H + "design-edits/edits/"],
      ["DELETE", H + `design-edits/edits/${EDIT}/`],
      ["GET", H + "design-edits/impact/"],
      ["POST", H + "design-edits/approve/"],
      ["POST", H + "build/retry/"],
    ]);
    expect(seen[1].body).toEqual({ op: "edit", kind: "rule", id: "r1", text: "Refund within 30 days" });
    expect(seen[3].query).toEqual([["kind", "table"], ["id", "orders"]]);
    expect(seen[4].body).toEqual({ revision: REVISION });
    expect(seen[6].body).toEqual({ key: "doc-1" });
    expect(seen[9].body).toEqual({ op: "remove", section: "tools", index: 2 });
    expect(seen[11].query).toEqual([["section", "records"], ["index", "0"]]);
    expect(seen[12].body).toEqual({ revision: REVISION });
  });

  test("scenario tags", async () => {
    const { fetch, seen } = recording();
    const tags = client(fetch).simulation.environments.scenarioTags;

    await tags.list(ENV);
    await tags.change(ENV, { scenario_keys: ["refund-flow"], add: ["smoke"], remove: ["old"] });
    await tags.set(ENV, "refund-flow", { tags: ["smoke", "billing"] });

    expect(seen.map((s) => [s.method, s.path])).toEqual([
      ["GET", H + "scenario-tags/"],
      ["POST", H + "scenario-tags/change/"],
      ["PUT", H + "scenario-tags/scenarios/refund-flow/"],
    ]);
    expect(seen[1].body).toEqual({ scenario_keys: ["refund-flow"], add: ["smoke"], remove: ["old"] });
    expect(seen[2].body).toEqual({ tags: ["smoke", "billing"] });
  });

  test("a build retry returns where the build resumes", async () => {
    const { fetch } = recording({ environment_id: ENV, state: "queued", resume_from: "checks" });
    const retry = await client(fetch).simulation.environments.retryBuild(ENV);
    expect(retry.resume_from).toBe("checks");
  });
});

describe("agent connect and code operations", () => {
  test("connected agent, compatibility, availability and code reads", async () => {
    const { fetch, seen } = recording();
    const agents = client(fetch).agents;

    await agents.connected({ connector: "vapi", assistant_id: "asst-1" });
    await agents.versions.compatibility(AGENT, VERSION, { environment_id: ENV });
    await agents.connectAvailability();
    await agents.versions.code.tree(AGENT, VERSION);
    await agents.versions.code.file(AGENT, VERSION, { path: "src/main.py" });
    await agents.versions.code.changes(AGENT, VERSION, { against: OTHER });
    await agents.versions.code.compare(AGENT, VERSION, { against: OTHER });
    await agents.versions.code.patches(AGENT, VERSION, { path: ["src/main.py", "src/tools.py"], against: OTHER });

    expect(seen.map((s) => [s.method, s.path])).toEqual([
      ["GET", "/simulate/agents/connected/"],
      ["GET", A + "compatibility/"],
      ["GET", "/simulate/agents/connect/availability/"],
      ["GET", A + "code/tree/"],
      ["GET", A + "code/file/"],
      ["GET", A + "code/changes/"],
      ["GET", A + "code/compare/"],
      ["GET", A + "code/compare/patches/"],
    ]);
    expect(seen[0].query).toEqual([["connector", "vapi"], ["assistant_id", "asst-1"]]);
    expect(seen[1].query).toEqual([["environment_id", ENV]]);
    expect(seen[4].query).toEqual([["path", "src/main.py"]]);
    expect(seen[5].query).toEqual([["against", OTHER]]);
    expect(seen[6].query).toEqual([["against", OTHER]]);
    expect(seen[7].query).toEqual([["path", "src/main.py"], ["path", "src/tools.py"], ["against", OTHER]]);
  });
});
