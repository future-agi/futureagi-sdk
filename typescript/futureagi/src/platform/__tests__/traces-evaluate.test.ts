import { Client } from "../client";
import type { ScoreTracesTask, TraceScore } from "../index";
import type { FetchLike } from "../transport";

const BASE = "https://backend.test";
const PROJECT = "22222222-2222-4222-8222-222222222222";
const TEMPLATE = "33333333-3333-4333-8333-333333333333";
const CONFIG = "44444444-4444-4444-8444-444444444444";
const TASK = "55555555-5555-4555-8555-555555555555";
const T1 = "0af76519-16cd-43dd-8448-eb211c80319c";
const T2 = "4bf92f35-77b3-4da6-a3ce-929d0e0e4736";
const T3 = "6e0c63ff-1d3b-4f61-9a3c-0c2f7d1e5b42";

const ROOTS: Record<string, string> = {
  [T1]: "00f067aa0ba902b7",
  [T2]: "b7ad6b7169203331",
  [T3]: "c3d4e5f6a7b8c9d0",
};

function makeFakeFetch(): { fetch: FetchLike; taskBodies: Record<string, unknown>[] } {
  const reads: Record<string, number> = {};
  const taskBodies: Record<string, unknown>[] = [];
  const rowsByTrace: Record<string, Record<string, unknown>[][]> = {
    [T1]: [
      [],
      [{ eval_config_id: CONFIG, eval_name: "is_json", status: "completed", result: "Passed", score: 1.0 }],
    ],
    [T2]: [
      [],
      [{ eval_config_id: CONFIG, eval_name: "is_json", status: "completed", result: "Failed", score: 0.0 }],
    ],
    [T3]: [
      [],
      [{ eval_config_id: CONFIG, eval_name: "is_json", status: "skipped", skipped: true, skipped_reason: "missing required input" }],
    ],
  };

  const reply = (payload: unknown): Response =>
    new Response(JSON.stringify(payload), { status: 200, headers: { "content-type": "application/json" } });

  const fakeFetch: FetchLike = async (input, init) => {
    const url = new URL(String(input));
    const method = (init?.method ?? "GET").toUpperCase();
    const path = url.pathname;

    if (method === "GET" && path === "/tracer/project/") {
      return reply({ projects: [{ id: PROJECT, name: "demo-proj" }] });
    }
    if (method === "POST" && path === "/model-hub/eval-templates/list/") {
      return reply({ result: { items: [{ id: TEMPLATE, name: "is_json", owner: "system" }] } });
    }
    if (method === "GET" && path === `/model-hub/eval-templates/${TEMPLATE}/detail/`) {
      return reply({ result: { id: TEMPLATE, name: "is_json", required_keys: ["text"] } });
    }
    if (method === "GET" && path === "/tracer/custom-eval-config/") {
      return reply({ results: [], next: null });
    }
    if (method === "POST" && path === "/tracer/custom-eval-config/") {
      const body = JSON.parse(String(init?.body ?? "{}"));
      return reply({ id: CONFIG, ...body });
    }
    if (method === "POST" && path === "/tracer/eval-task/") {
      const body = JSON.parse(String(init?.body ?? "{}"));
      taskBodies.push(body);
      return reply({ result: { id: TASK, status: "running" } });
    }
    if (method === "GET" && path === `/tracer/eval-task/${TASK}/`) {
      return reply({ id: TASK, status: "completed" });
    }
    if (method === "GET" && path === "/tracer/eval-task/get_usage/") {
      // A server that does not list what a task has written: the results come from the traces.
      return new Response(JSON.stringify({ detail: "Not found." }), { status: 404, headers: { "content-type": "application/json" } });
    }
    if (method === "GET" && path.startsWith("/tracer/trace/")) {
      const tid = path.replace(/\/$/, "").split("/").pop() ?? "";
      const idx = reads[tid] ?? 0;
      reads[tid] = idx + 1;
      const seq = rowsByTrace[tid] ?? [[]];
      const rows = seq[Math.min(idx, seq.length - 1)];
      return reply({
        result: {
          observation_spans: [
            {
              observation_span: {
                id: ROOTS[tid],
                parent_span_id: null,
                start_time: "2026-12-10T10:00:00Z",
              },
              eval_scores: rows,
            },
          ],
        },
      });
    }
    throw new Error(`Unexpected request: ${method} ${path}`);
  };

  return { fetch: fakeFetch, taskBodies };
}

describe("client.traces.evaluate", () => {
  it("evaluates three stored traces and returns per-trace status and errors", async () => {
    const { fetch, taskBodies } = makeFakeFetch();
    const client = new Client({
      apiKey: "synthetic-key",
      secretKey: "synthetic-secret",
      baseUrl: BASE,
      fetch,
    });

    const scores = (await client.traces.evaluate({
      traceIds: [T1, T2, T3],
      evalTemplate: "is_json",
      project: "demo-proj",
      pollIntervalMs: 5,
    })) as TraceScore[];

    expect(scores).toHaveLength(3);
    expect(scores.map((s) => s.traceId)).toEqual([T1, T2, T3]);
    expect(scores[0]).toMatchObject({ status: "completed", score: 1.0, passed: true });
    expect(scores[1]).toMatchObject({ status: "completed", score: 0.0, passed: false });
    expect(scores[2]).toMatchObject({ status: "failed", error: "skipped: missing required input" });
    expect(taskBodies).toHaveLength(1);
    expect(taskBodies[0].run_type).toBe("historical");
  });

  it("returns a ScoreTracesTask handle when wait is false", async () => {
    const { fetch } = makeFakeFetch();
    const client = new Client({
      apiKey: "synthetic-key",
      secretKey: "synthetic-secret",
      baseUrl: BASE,
      fetch,
    });

    const task = (await client.traces.evaluate({
      traceIds: [T1, T2, T3],
      evalTemplate: "is_json",
      project: "demo-proj",
      wait: false,
    })) as ScoreTracesTask;

    expect(task.taskId).toBe(TASK);
    const results = await task.wait({ pollIntervalMs: 5 });
    expect(results.map((r) => r.status)).toEqual(["completed", "completed", "failed"]);
  });
});
