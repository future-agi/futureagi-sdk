// client.evals.scoreTraces: score a list of traces with one eval template, against a fake fetch (no backend).
// The fake answers with the wire envelopes the platform sends; every request is recorded.

import { Client } from "../client";
import { ScoreTracesError, type ScoreTracesTask, type TraceScore } from "../index";
import type { FetchLike } from "../transport";

const BASE = "https://backend.test";
const KEY = "synthetic-score-api-key-value";
const SECRET = "synthetic-score-secret-key-value";
const HEADER = "synthetic-score-header-value";
const SECRETS = [KEY, SECRET, HEADER];

const PROJECT = "22222222-2222-4222-8222-222222222222";
const TEMPLATE = "33333333-3333-4333-8333-333333333333";
const CONFIG = "44444444-4444-4444-8444-444444444444";
const TASK = "55555555-5555-4555-8555-555555555555";

// Trace ids as a tracer prints them (32 hex) and as the API stores them (UUID).
const HEX1 = "0af7651916cd43dd8448eb211c80319c";
const T1 = "0af76519-16cd-43dd-8448-eb211c80319c";
const T2 = "4bf92f35-77b3-4da6-a3ce-929d0e0e4736";
const T3 = "6e0c63ff-1d3b-4f61-9a3c-0c2f7d1e5b42";
const T4 = "7f1d2c3b-4a59-4687-9a1b-2c3d4e5f6a7b";
const ROOT: Record<string, string> = { [T1]: "00f067aa0ba902b7", [T2]: "b7ad6b7169203331", [T3]: "c3d4e5f6a7b8c9d0", [T4]: "d1e2f3a4b5c6d7e8" };
const CHILD: Record<string, string> = { [T1]: "1111aaaa2222bbbb", [T2]: "3333cccc4444dddd", [T3]: "5555eeee6666ffff", [T4]: "e1f2a3b4c5d6e7f8" };
const START: Record<string, string> = {
  [T1]: "2026-11-29T10:00:00.000Z",
  [T2]: "2026-11-29T10:00:05.000Z",
  [T3]: "2026-11-29T10:00:02.000Z",
  [T4]: "2026-11-29T10:00:01.000Z",
};

type Json = Record<string, unknown>;
type Seen = { method: string; path: string; query: Record<string, string>; body: unknown };

type Score = {
  traceId: string;
  spanId: string | null;
  evalName: string;
  configId: string;
  taskId: string;
  status: string;
  result: unknown;
  score: number | null;
  passed: boolean | null;
  error: string | null;
};

interface Handle {
  taskId: string;
  configId: string;
  templateId: string;
  projectId: string;
  evalName: string;
  traceIds: string[];
  spanIds: string[];
  results(): Promise<Score[]>;
  wait(opts?: { timeoutMs?: number; pollIntervalMs?: number }): Promise<Score[]>;
}

// Typed locally: the method under test is reached through a loose view of `client.evals`.
interface ScoringEvals {
  scoreTraces(params: Json, options?: Json): Promise<unknown>;
}

interface Backend {
  /** Rows the config list returns (the create route adds to it). */
  configs: Json[];
  /** Status the config create answers with (200 by default). */
  createStatus?: number;
  /** Template list items. */
  templates?: Json[];
  requiredKeys?: string[];
  /** More fields of the template. */
  template?: Json;
  /** Task status per task read; the last one repeats. */
  taskStatus?: string[];
  /** Root-span eval rows per trace, one entry per readback after the task is created; the last one repeats. */
  scores?: Record<string, Json[][]>;
  /** Projects the project list returns. */
  projects?: Json[];
  /** Project list pages by page_number (instead of `projects`). */
  projectPages?: Json[][];
  /** Root-span rows from earlier runs: present before the task is created, and kept after it. */
  earlier?: Record<string, Json[]>;
  /** What the task lists as written, one entry per read; the last one repeats. Without it the server has no such list. */
  written?: Json[][];
  /** The rows in `scores` take the place of the earlier ones, as when the server writes a new result. */
  replaces?: boolean;
  /** Answer `${method} ${path}` with this status and body instead. */
  fail?: Record<string, { status: number; body: unknown }>;
}

function json(status: number, data: unknown): Response {
  return new Response(JSON.stringify(data), { status, headers: { "content-type": "application/json" } });
}

const ok = (result: unknown) => ({ status: true, result });

function traceDetail(id: string, rows: Json[]): Json {
  const node = (span: string, parent: string | null, evalScores: Json[], children: Json[] = []) => ({
    observation_span: { id: span, trace_id: id, parent_span_id: parent, start_time: START[id], name: span === ROOT[id] ? "agent" : "llm" },
    children,
    eval_scores: evalScores,
    annotations: [],
  });
  // An orphan child listed before the root: the root is the node without a parent.
  return ok({
    trace: { id },
    observation_spans: [node(CHILD[id], ROOT[id], []), node(ROOT[id], null, rows, [node(CHILD[id], ROOT[id], [])])],
  });
}

function backend(state: Backend): { fetch: FetchLike; calls: Seen[] } {
  const calls: Seen[] = [];
  let taskCreated = false;
  let taskReads = 0;
  let listReads = 0;
  const readbacks: Record<string, number> = {};
  const fetch: FetchLike = async (url, init) => {
    const u = new URL(url);
    const raw = init?.body ? String(init.body) : "";
    const method = init?.method ?? "GET";
    const seen: Seen = { method, path: u.pathname, query: Object.fromEntries(u.searchParams), body: raw ? JSON.parse(raw) : undefined };
    calls.push(seen);
    const failure = state.fail?.[`${method} ${u.pathname}`];
    if (failure) {
      return json(failure.status, failure.body);
    }
    if (method === "GET" && u.pathname === "/tracer/project/") {
      if (state.projectPages) {
        return json(200, ok({ projects: state.projectPages[Number(u.searchParams.get("page_number") ?? 0)] ?? [] }));
      }
      return json(200, ok({ projects: state.projects ?? [] }));
    }
    if (method === "POST" && u.pathname === "/model-hub/eval-templates/list/") {
      const items = state.templates ?? [{ id: TEMPLATE, name: "is_json", owner: "system" }, { id: "99999999-9999-4999-8999-999999999999", name: "is_json_strict", owner: "system" }];
      return json(200, ok({ items, total: items.length, page: 0, page_size: 100 }));
    }
    if (method === "GET" && u.pathname === `/model-hub/eval-templates/${TEMPLATE}/detail/`) {
      return json(200, ok({ id: TEMPLATE, name: "is_json", required_keys: state.requiredKeys ?? ["text"], ...state.template }));
    }
    if (method === "GET" && u.pathname === "/tracer/custom-eval-config/") {
      return json(200, { count: state.configs.length, next: null, previous: null, results: state.configs, total_pages: 1, current_page: 1 });
    }
    if (method === "POST" && u.pathname === "/tracer/custom-eval-config/") {
      const body = seen.body as Json;
      const created = { id: CONFIG, eval_template: body.eval_template, name: body.name, config: body.config, mapping: body.mapping, project: body.project, filters: {}, error_localizer: false, kb_id: null, model: body.model, eval_group: null };
      state.configs.push(created);
      if (state.createStatus && state.createStatus !== 200) {
        return json(state.createStatus, { status: false, result: "Error in creating custom eval config", message: "Error in creating custom eval config" });
      }
      return json(200, ok({ id: CONFIG }));
    }
    if (method === "POST" && u.pathname === "/tracer/eval-task/") {
      taskCreated = true;
      for (const key of Object.keys(readbacks)) delete readbacks[key];
      return json(200, ok({ id: TASK }));
    }
    if (method === "GET" && u.pathname === `/tracer/eval-task/${TASK}/`) {
      const statuses = state.taskStatus ?? ["running"];
      const status = statuses[Math.min(taskReads, statuses.length - 1)];
      taskReads += 1;
      return json(200, { id: TASK, project: PROJECT, name: "task", status, run_type: "historical", row_type: "spans", evals: [CONFIG] });
    }
    if (method === "GET" && u.pathname === "/tracer/eval-task/get_usage/" && state.written) {
      const items = state.written[Math.min(listReads++, state.written.length - 1)];
      // Two for each page.
      const page = Number(u.searchParams.get("page"));
      return json(200, ok({ eval_task_id: TASK, logs: { count: items.length, results: items.slice(page * 2 - 2, page * 2), has_more: items.length > page * 2 } }));
    }
    const trace = /^\/tracer\/trace\/([^/]+)\/$/.exec(u.pathname);
    if (method === "GET" && trace && ROOT[trace[1]]) {
      const id = trace[1];
      let rows: Json[] = [...(state.earlier?.[id] ?? [])];
      if (taskCreated) {
        readbacks[id] = (readbacks[id] ?? 0) + 1;
        const sequence = state.scores?.[id] ?? [[]];
        rows = [...(state.replaces ? [] : rows), ...sequence[Math.min(readbacks[id] - 1, sequence.length - 1)]];
      }
      return json(200, traceDetail(id, rows));
    }
    return json(404, { detail: "Not found." });
  };
  return { fetch, calls };
}

const client = (fetch: FetchLike) =>
  new Client({ apiKey: KEY, secretKey: SECRET, baseUrl: BASE, fetch, maxRetries: 0, defaultHeaders: { "x-team-tag": HEADER } });

const scorer = (c: Client) => c.evals as unknown as ScoringEvals;

function row(fields: Json = {}): Json {
  return {
    eval_config_id: CONFIG,
    eval_name: "is_json",
    output_type: "Pass/Fail",
    template_type: "Function",
    score: null,
    score_label: null,
    score_items: null,
    result: null,
    explanation: null,
    status: "completed",
    error: false,
    skipped: false,
    skipped_reason: null,
    target_type: "span",
    ...fields,
  };
}

const passed = row({ result: "Passed", score: 100 });

function existing(fields: Json = {}): Json {
  return { id: CONFIG, eval_template: TEMPLATE, name: "is_json", config: {}, mapping: { text: "output.value" }, project: PROJECT, filters: {}, error_localizer: false, kb_id: null, model: null, eval_group: null, ...fields };
}

async function caught(run: () => Promise<unknown>): Promise<Error> {
  try {
    await run();
  } catch (error) {
    return error as Error;
  }
  throw new Error("the call resolved");
}

function noSecrets(error: Error): void {
  for (const text of [error.message, String(error), error.stack ?? ""]) {
    for (const value of SECRETS) expect(text).not.toContain(value);
  }
}

const routes = (calls: Seen[]) => calls.map((c) => `${c.method} ${c.path}`);
const fast = { timeoutMs: 200, pollIntervalMs: 1 };

describe("client.evals.scoreTraces", () => {
  test("looks up the template, creates the config and a task on exactly the root spans of those traces", async () => {
    const { fetch, calls } = backend({ configs: [], scores: { [T1]: [[passed]], [T2]: [[passed]] } });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [HEX1, T2, T1], evalTemplate: "is_json", ...fast })) as Score[];

    expect(routes(calls).slice(0, 7)).toEqual([
      "POST /model-hub/eval-templates/list/",
      "GET /model-hub/eval-templates/" + TEMPLATE + "/detail/",
      "GET /tracer/custom-eval-config/",
      "POST /tracer/custom-eval-config/",
      `GET /tracer/trace/${T1}/`,
      `GET /tracer/trace/${T2}/`,
      "POST /tracer/eval-task/",
    ]);
    expect(calls[0].body).toEqual({ search: "is_json", page_size: 100, owner_filter: "all", filters: { names: ["is_json"] } });
    expect(calls[2].query).toEqual({ project_id: PROJECT, eval_template_id: TEMPLATE, name: "is_json", limit: "100", page: "1" });
    expect(calls[3].body).toEqual({ eval_template: TEMPLATE, project: PROJECT, name: "is_json", mapping: { text: "output.value" }, config: {}, model: null });
    expect(calls[4].query).toEqual({ project_id: PROJECT });
    expect(calls[5].query).toEqual({ project_id: PROJECT });
    expect(calls[6].body).toEqual({
      project: PROJECT,
      name: "Score is_json on 2 trace(s)",
      run_type: "historical",
      row_type: "spans",
      sampling_rate: 100,
      spans_limit: 2,
      evals: [CONFIG],
      filters: {
        trace_id: [T1, T2],
        span_id: [ROOT[T1], ROOT[T2]],
        date_range: ["2026-11-29T09:59:00.000Z", "2026-11-29T10:01:05.000Z"],
      },
    });
    expect(scores.map((s) => [s.traceId, s.spanId, s.status, s.result, s.configId, s.taskId])).toEqual([
      [T1, ROOT[T1], "completed", "Passed", CONFIG, TASK],
      [T2, ROOT[T2], "completed", "Passed", CONFIG, TASK],
    ]);
  });

  test("reuses the config a second call finds, without creating another", async () => {
    const state: Backend = { configs: [], scores: { [T1]: [[passed]] } };
    const { fetch, calls } = backend(state);
    const evals = scorer(client(fetch));

    const first = (await evals.scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", ...fast })) as Score[];
    const mark = calls.length;
    const second = (await evals.scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", ...fast })) as Score[];

    const later = routes(calls.slice(mark));
    expect(later.filter((r) => r === "POST /tracer/custom-eval-config/")).toEqual([]);
    expect(later).toContain("GET /tracer/custom-eval-config/");
    expect(later).toContain("POST /tracer/eval-task/");
    expect(second[0].configId).toBe(first[0].configId);
    expect(second[0].configId).toBe(CONFIG);
  });

  test("adopts the config another caller created first (create answers 400)", async () => {
    const { fetch, calls } = backend({ configs: [], createStatus: 400, scores: { [T1]: [[passed]] } });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", ...fast })) as Score[];

    const configCalls = routes(calls).filter((r) => r.includes("/tracer/custom-eval-config/"));
    expect(configCalls).toEqual(["GET /tracer/custom-eval-config/", "POST /tracer/custom-eval-config/", "GET /tracer/custom-eval-config/"]);
    expect((calls.find((c) => c.method === "POST" && c.path === "/tracer/eval-task/")!.body as Json).evals).toEqual([CONFIG]);
    expect(scores[0].configId).toBe(CONFIG);
  });

  test("refuses a config of the same name bound to a different mapping, before creating a task", async () => {
    const { fetch, calls } = backend({ configs: [existing({ mapping: { text: "input.value" } })] });

    const error = await caught(() => scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", ...fast }));

    expect(error.name).toBe("ScoreTracesError");
    expect(error.message).toContain("is_json");
    expect(error.message).toContain("configName");
    expect(routes(calls)).not.toContain("POST /tracer/custom-eval-config/");
    expect(routes(calls)).not.toContain("POST /tracer/eval-task/");
    noSecrets(error);
  });

  test("waits: a pending readback is read again until the result lands", async () => {
    const { fetch, calls } = backend({ configs: [existing()], scores: { [T1]: [[], [row({ status: "running" })], [passed]] } });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", timeoutMs: 5000, pollIntervalMs: 1 })) as Score[];

    const task = routes(calls).indexOf("POST /tracer/eval-task/");
    expect(routes(calls.slice(task + 1)).filter((r) => r === `GET /tracer/trace/${T1}/`)).toHaveLength(3);
    expect(routes(calls.slice(task + 1))).toContain(`GET /tracer/eval-task/${TASK}/`);
    expect(scores).toEqual([
      { traceId: T1, spanId: ROOT[T1], evalName: "is_json", configId: CONFIG, taskId: TASK, status: "completed", result: "Passed", score: 100, passed: true, error: null },
    ]);
  });

  test("returns pending when the wait runs out of time, without throwing", async () => {
    const { fetch } = backend({ configs: [existing()], scores: { [T1]: [[]] } });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", timeoutMs: 30, pollIntervalMs: 5 })) as Score[];

    expect(scores).toEqual([
      { traceId: T1, spanId: ROOT[T1], evalName: "is_json", configId: CONFIG, taskId: TASK, status: "pending", result: null, score: null, passed: null, error: null },
    ]);
  });

  test("reports each trace in input order: passed, errored, pending, failed verdict", async () => {
    const { fetch } = backend({
      configs: [existing()],
      scores: {
        [T1]: [[passed]],
        [T2]: [[row({ result: null, status: "errored", error: true, explanation: "text is not valid JSON" })]],
        [T3]: [[]],
        [T4]: [[row({ result: false, score: 0 })]],
      },
    });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T2, T3, T1, T4], evalTemplate: "is_json", timeoutMs: 40, pollIntervalMs: 5 })) as Score[];

    expect(scores.map((s) => s.traceId)).toEqual([T2, T3, T1, T4]);
    expect(scores.map((s) => [s.status, s.result, s.score, s.passed, s.error])).toEqual([
      ["failed", null, null, null, "text is not valid JSON"],
      ["pending", null, null, null, null],
      ["completed", "Passed", 100, true, null],
      ["completed", false, 0, false, null],
    ]);
    expect(scores.map((s) => s.spanId)).toEqual([ROOT[T2], ROOT[T3], ROOT[T1], ROOT[T4]]);
  });

  test("a skipped row is a failed trace that names the reason", async () => {
    const { fetch } = backend({ configs: [existing()], scores: { [T1]: [[row({ status: "skipped", skipped: true, skipped_reason: "output.value is missing" })]] } });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", ...fast })) as Score[];

    expect(scores[0]).toMatchObject({ status: "failed", result: null, error: "skipped: output.value is missing" });
  });

  test("a failed task turns the traces still pending into failed ones", async () => {
    const { fetch } = backend({ configs: [existing()], taskStatus: ["failed"], scores: { [T1]: [[passed]], [T2]: [[]] } });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1, T2], evalTemplate: "is_json", timeoutMs: 5000, pollIntervalMs: 1 })) as Score[];

    expect(scores.map((s) => [s.traceId, s.status, s.error])).toEqual([
      [T1, "completed", null],
      [T2, "failed", "eval task failed"],
    ]);
  });

  test("wait: false returns the task handle without reading results; results() reads once", async () => {
    const { fetch, calls } = backend({ configs: [existing()], scores: { [T1]: [[passed]], [T2]: [[]] } });

    const handle = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [HEX1, T2], evalTemplate: "is_json", wait: false })) as Handle;

    expect(handle).toMatchObject({ taskId: TASK, configId: CONFIG, templateId: TEMPLATE, projectId: PROJECT, evalName: "is_json", traceIds: [T1, T2], spanIds: [ROOT[T1], ROOT[T2]] });
    expect(routes(calls)[routes(calls).length - 1]).toBe("POST /tracer/eval-task/");
    expect(routes(calls)).not.toContain(`GET /tracer/eval-task/${TASK}/`);

    const mark = calls.length;
    const scores = await handle.results();
    const read = routes(calls.slice(mark));
    expect(read.filter((r) => r.startsWith("GET /tracer/trace/"))).toEqual([`GET /tracer/trace/${T1}/`, `GET /tracer/trace/${T2}/`]);
    expect(scores.map((s) => s.status)).toEqual(["completed", "pending"]);

    const waited = await handle.wait({ timeoutMs: 20, pollIntervalMs: 5 });
    expect(waited.map((s) => s.status)).toEqual(["completed", "pending"]);
  });

  test.each([
    ["no trace ids", { traceIds: [] }, "traceIds"],
    ["a malformed trace id", { traceIds: [T1, "not-a-trace"] }, "not-a-trace"],
    ["an empty trace id", { traceIds: [""] }, "trace id"],
    ["an empty template", { evalTemplate: "" }, "evalTemplate"],
    ["an empty project", { project: " " }, "project"],
    ["a mapping value that is not a string", { mapping: { text: 3 } }, "mapping"],
    ["a non-positive timeout", { timeoutMs: 0 }, "timeoutMs"],
  ])("refuses %s before any request", async (_label, change, named) => {
    const { fetch, calls } = backend({ configs: [] });

    const error = await caught(() => scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", ...change }));

    expect(error.name).toBe("ScoreTracesError");
    expect(error.message).toContain(named);
    expect(calls).toHaveLength(0);
    noSecrets(error);
  });

  test("an unknown template stops before any config or task call", async () => {
    const { fetch, calls } = backend({ configs: [], templates: [{ id: TEMPLATE, name: "is_json_strict", owner: "system" }] });

    const error = await caught(() => scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", ...fast }));

    expect(error.name).toBe("ScoreTracesError");
    expect(error.message).toContain('"is_json"');
    expect(routes(calls)).toEqual(["POST /model-hub/eval-templates/list/"]);
    noSecrets(error);
  });

  test("a project name is looked up in the project list", async () => {
    const { fetch, calls } = backend({
      configs: [existing()],
      projects: [{ id: "88888888-8888-4888-8888-888888888888", name: "my-app-staging" }, { id: PROJECT, name: "my-app" }],
      scores: { [T1]: [[passed]] },
    });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: "my-app", traceIds: [T1], evalTemplate: "is_json", ...fast })) as Score[];

    expect(routes(calls)[0]).toBe("GET /tracer/project/");
    expect(calls[0].query).toMatchObject({ name: "my-app", project_type: "observe" });
    expect((calls.find((c) => c.method === "POST" && c.path === "/tracer/eval-task/")!.body as Json).project).toBe(PROJECT);
    expect(scores[0].status).toBe("completed");
  });

  test.each([
    [401, { detail: "Authentication credentials were not provided." }],
    [500, { status: false, message: "server error" }],
  ])("a %i from the backend propagates without credential or header values", async (status, body) => {
    const { fetch } = backend({ configs: [], fail: { "POST /model-hub/eval-templates/list/": { status, body } } });

    const error = await caught(() => scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", ...fast }));

    expect(error.name).not.toBe("ScoreTracesError");
    expect((error as Error & { status?: number }).status).toBe(status);
    noSecrets(error);
  });

  test("the error class is exported from the platform entry point", async () => {
    const { fetch } = backend({ configs: [] });

    const error = await caught(() => scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: ["xyz"], evalTemplate: "is_json" }));

    expect(error).toBeInstanceOf(ScoreTracesError);
  });

  test("an explicit mapping, config, model and configName go to the config as given", async () => {
    const { fetch, calls } = backend({ configs: [], scores: { [T1]: [[row({ eval_name: "json_reply" })]] } });

    const scores = (await scorer(client(fetch)).scoreTraces({
      project: PROJECT,
      traceIds: [T1],
      evalTemplate: "is_json",
      configName: "json_reply",
      mapping: { text: "input.value" },
      config: { strict: true },
      model: "turing_flash",
      ...fast,
    })) as Score[];

    // The mapping is checked against the inputs of the template.
    expect(routes(calls)).toContain(`GET /model-hub/eval-templates/${TEMPLATE}/detail/`);
    expect(calls.find((c) => c.path === "/tracer/custom-eval-config/")!.query.name).toBe("json_reply");
    expect(calls.find((c) => c.method === "POST" && c.path === "/tracer/custom-eval-config/")!.body).toEqual({
      eval_template: TEMPLATE,
      project: PROJECT,
      name: "json_reply",
      mapping: { text: "input.value" },
      config: { strict: true },
      model: "turing_flash",
    });
    expect(scores[0]).toMatchObject({ evalName: "json_reply", status: "completed" });
  });

  test("a required template input with no default path asks for a mapping before any config call", async () => {
    const { fetch, calls } = backend({ configs: [], requiredKeys: ["text", "context"] });

    const error = await caught(() => scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", ...fast }));

    expect(error).toBeInstanceOf(ScoreTracesError);
    expect(error.message).toContain("context");
    expect(error.message).toContain("mapping");
    expect(routes(calls).some((r) => r.includes("/tracer/custom-eval-config/"))).toBe(false);
  });

  test("a trace the project does not have is a ScoreTracesError and no task is created", async () => {
    const missing = "9a9a9a9a-9a9a-49a9-89a9-9a9a9a9a9a9a";
    const { fetch, calls } = backend({ configs: [existing()] });

    const error = await caught(() => scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1, missing], evalTemplate: "is_json", ...fast }));

    expect(error).toBeInstanceOf(ScoreTracesError);
    expect(error.message).toContain(missing);
    expect(error.message).toContain(PROJECT);
    expect(routes(calls)).not.toContain("POST /tracer/eval-task/");
    noSecrets(error);
  });

  test("a readback answered 503 counts as pending and is read again", async () => {
    const state: Backend = { configs: [existing()], scores: { [T1]: [[passed]] } };
    const inner = backend(state);
    let refused = 0;
    const fetch: FetchLike = async (url, init) => {
      const path = new URL(url).pathname;
      const afterTask = inner.calls.some((c) => c.path === "/tracer/eval-task/");
      if (afterTask && path === `/tracer/trace/${T1}/` && refused === 0) {
        refused += 1;
        return json(503, { detail: "unavailable" });
      }
      return inner.fetch(url, init);
    };

    const scores = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", timeoutMs: 5000, pollIntervalMs: 1 })) as Score[];

    expect(refused).toBe(1);
    expect(scores[0].status).toBe("completed");
  });

  test("a repeat run waits for its own row and sets aside the row an earlier run left", async () => {
    const earlierError = row({ status: "errored", error: true, explanation: "Required attribute output.value is missing" });
    const { fetch } = backend({
      configs: [existing()],
      earlier: { [T1]: [earlierError] },
      scores: { [T1]: [[], [row({ status: "pending" })], [passed]] },
    });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", timeoutMs: 5000, pollIntervalMs: 1 })) as Score[];

    expect(scores[0]).toMatchObject({ status: "completed", result: "Passed", passed: true, error: null, taskId: TASK });
  });

  test("a repeat run whose own row has not landed stays pending, even with an earlier completed row", async () => {
    const { fetch } = backend({ configs: [existing()], earlier: { [T1]: [passed] }, scores: { [T1]: [[]] } });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", ...fast })) as Score[];

    expect(scores[0].status).toBe("pending");
    expect(scores[0].result).toBeNull();
  });

  test("a repeat run with the same verdict as the earlier run counts its own second row", async () => {
    const { fetch } = backend({ configs: [existing()], earlier: { [T1]: [passed] }, scores: { [T1]: [[], [passed]] } });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", timeoutMs: 5000, pollIntervalMs: 1 })) as Score[];

    expect(scores[0]).toMatchObject({ status: "completed", passed: true });
  });

  test.each([
    ["model", { model: "turing_large" }, existing({ model: "turing_flash" })],
    ["config", { config: { threshold: 0.8 } }, existing({ config: { threshold: 0.5 } })],
  ])("refuses to reuse a config whose %s differs from the one given", async (what, given, stored) => {
    const { fetch, calls } = backend({ configs: [stored] });

    const error = await caught(() => scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", ...given, ...fast }));

    expect(error).toBeInstanceOf(ScoreTracesError);
    expect(error.message).toContain(`different ${what}`);
    expect(routes(calls)).not.toContain("POST /tracer/eval-task/");
    noSecrets(error);
  });

  test("reuses a config whose stored settings include the given ones plus server defaults", async () => {
    const { fetch, calls } = backend({ configs: [existing({ model: "turing_flash", config: { threshold: 0.5, params: {} } })], scores: { [T1]: [[passed]] } });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", model: "turing_flash", config: { threshold: 0.5 }, ...fast })) as Score[];

    expect(routes(calls)).not.toContain("POST /tracer/custom-eval-config/");
    expect(scores[0].status).toBe("completed");
  });

  test("a project name is found on a later page of substring matches", async () => {
    const others = Array.from({ length: 100 }, (_, i) => ({ id: `88888888-8888-4888-8888-${String(i).padStart(12, "0")}`, name: `my-app-pr-${i}` }));
    const { fetch, calls } = backend({ configs: [existing()], projectPages: [others, [{ id: PROJECT, name: "my-app" }]], scores: { [T1]: [[passed]] } });

    const scores = (await scorer(client(fetch)).scoreTraces({ project: "my-app", traceIds: [T1], evalTemplate: "is_json", ...fast })) as Score[];

    const lookups = calls.filter((c) => c.path === "/tracer/project/");
    expect(lookups.map((c) => [c.query.page_number, c.query.page_size])).toEqual([["0", "100"], ["1", "100"]]);
    expect(scores[0].status).toBe("completed");
  });

  describe("with a server that lists what a task has written", () => {
    const LIST = "GET /tracer/eval-task/get_usage/";
    const TRACE = `GET /tracer/trace/${T1}/`;
    const wrote = (id: string, detail: Json) => ({ span_id: ROOT[id], eval_name: "is_json", detail: { output_bool: null, output_float: null, output_str: "", ...detail } });
    const yes = { output_type: "pass_fail", output_bool: true };
    const params = { project: PROJECT, traceIds: [T1], evalTemplate: "is_json" };
    const run = async (state: Partial<Backend>, extra: Json = {}) => {
      const { fetch, calls } = backend({ configs: [existing()], replaces: true, ...state });
      const scores = (await scorer(client(fetch)).scoreTraces({ ...params, ...fast, ...extra })) as Score[];
      const after = routes(calls).slice(routes(calls).indexOf("POST /tracer/eval-task/") + 1);
      return { scores, after, calls };
    };
    /** Two reads of the results: right after the task, and 26 seconds later. */
    const twoReads = async (state: Partial<Backend>) => {
      const { fetch } = backend({ configs: [existing()], replaces: true, taskStatus: ["completed"], ...state });
      const handle = (await scorer(client(fetch)).scoreTraces({ ...params, wait: false })) as Handle;
      const first = await handle.results();
      const now = Date.now();
      const clock = jest.spyOn(Date.prototype, "getTime").mockImplementation(() => now + 26_000);
      try {
        return [first[0], (await handle.results())[0]];
      } finally {
        clock.mockRestore();
      }
    };

    test("the same score again is completed as soon as the task has written it", async () => {
      const old = row({ result: true, score: 100 });
      const { scores, after, calls } = await run({ earlier: { [T1]: [old] }, scores: { [T1]: [[old]] }, written: [[], [wrote(T1, yes)]] });
      expect(scores).toEqual([
        { traceId: T1, spanId: ROOT[T1], evalName: "is_json", configId: CONFIG, taskId: TASK, status: "completed", result: true, score: 100, passed: true, error: null },
      ]);
      expect(after.filter((r) => r === LIST)).toHaveLength(2);
      expect(calls.find((c) => c.path.endsWith("/get_usage/"))!.query).toMatchObject({ eval_task_id: TASK, eval_id: CONFIG });
    });

    test.each([
      [{ output_type: "percentage", output_float: 0.170525 }, { result: null, score: 17.05, passed: null }],
      [{ output_type: "pass_fail", output_bool: false }, { result: false, score: 0, passed: false }],
    ])("a new score is returned while the trace still shows the old one: %j", async (detail, score) => {
      const old = row({ result: true, score: 40.2 });
      const { scores, after } = await run({ earlier: { [T1]: [old] }, scores: { [T1]: [[old]] }, written: [[wrote(T1, detail)]] });
      expect(scores[0]).toMatchObject({ status: "completed", ...score });
      expect(after).toEqual([LIST]);
    });

    test("a score on the trace that this task has not written is not its result", async () => {
      const { scores } = await run({ scores: { [T1]: [[passed]] }, written: [[]] });
      expect(scores[0]).toMatchObject({ status: "pending", result: null });
    });

    test("a failed evaluation is read from the trace once the task has ended", async () => {
      const failed = row({ status: "errored", error: true, explanation: "boom" });
      const { scores } = await run({ taskStatus: ["running", "completed"], scores: { [T1]: [[failed]] }, written: [[]] });
      expect(scores[0]).toMatchObject({ status: "failed", error: "boom" });
    });

    test("a failure on the trace while the task runs, which can be that of another task, is not its result", async () => {
      const failed = row({ status: "errored", error: true, explanation: "boom of another task" });
      expect((await run({ scores: { [T1]: [[failed]] }, written: [[]] })).scores[0]).toMatchObject({ status: "pending", error: null });
      const { scores } = await run({ scores: { [T1]: [[failed]] }, written: [[], [], [wrote(T1, yes)]] });
      expect(scores[0]).toMatchObject({ status: "completed", result: true, error: null });
    });

    test("one that fails again in the same way is failed after the time that a trace may lag", async () => {
      const failed = row({ status: "errored", error: true, explanation: "boom" });
      const [first, later] = await twoReads({ earlier: { [T1]: [failed] }, scores: { [T1]: [[failed]] }, written: [[]] });
      expect(first.status).toBe("pending");
      expect(later).toMatchObject({ status: "failed", error: "boom" });
    });

    test("an old score is never the result of a task that wrote none", async () => {
      const [first, later] = await twoReads({ earlier: { [T1]: [passed] }, scores: { [T1]: [[passed]] }, written: [[]] });
      expect(first.status).toBe("pending");
      expect(later).toMatchObject({ status: "failed", result: null, score: null, error: "the evaluation gave no result" });
    });

    // Composite evaluators, and those of the form for custom evaluators, have no output type in the list.
    test.each([
      [{ output_float: 0.6000000000000001 }, { result: null, score: 60, passed: null }],
      [{ output_float: 0 }, { result: null, score: 0, passed: null }],
      [{ output_bool: true }, { result: true, score: 100, passed: true }],
      [{ output_bool: false }, { result: false, score: 0, passed: false }],
    ])("a value without an output type is the result, whatever the trace shows: %j", async (detail, score) => {
      const old = row({ result: null, score: 40 });
      const { scores, after } = await run({ scores: { [T1]: [[old]] }, written: [[wrote(T1, { output_type: null, ...detail })]] });
      expect(scores[0]).toMatchObject({ status: "completed", error: null, ...score });
      expect(after).toEqual([LIST]);
    });

    test.each([
      ["deterministic", '{"score": 0.0, "choice": "good"}'],
      [null, "good"],
      ["choices", '["good"]'],
    ])("a choice counts when the trace says the same as the task: %s %s", async (output_type, output_str) => {
      const written = [[wrote(T1, { output_type, output_str })]];
      const good = row({ result: ["good"], output_type: "choices" });
      // The row of another task, which can arrive after this one has started, is not its result.
      const bad = row({ result: ["bad"], output_type: "choices" });
      for (const earlier of [[], [bad], [good]]) {
        const { scores } = await run({ earlier: { [T1]: earlier }, scores: { [T1]: [[bad], [good]] }, written });
        expect(scores[0]).toMatchObject({ status: "completed", result: ["good"], score: null, error: null });
      }
      const [first] = await twoReads({ earlier: { [T1]: [good] }, scores: { [T1]: [[good]] }, written });
      expect(first).toMatchObject({ status: "completed", result: ["good"] });
    });

    test.each([
      ["deterministic", '{"score": 1.0, "choice": "good"}', ["good"]],
      ["deterministic", '{"score": 0.75, "choices": ["good", "fine", "good"]}', ["good", "fine"]],
      ["choices", '["good", "fine"]', ["good", "fine"]],
      ["choices", '[{"choice": "good"}, {"choices": ["fine", "good"]}]', ["good", "fine"]],
      ["choices", "good", ["good"]],
      ["choices", "42", ["42"]],
      ["choices", "None", ["None"]],
      [null, "good", ["good"]],
      [null, "None", ["None"]],
      [null, '{"score": 1.0, "choice": "good"}', ["good"]],
    ])("a choice is a list at once, whatever the trace shows: %s %s", async (output_type, output_str, result) => {
      // An evaluator of the form for custom evaluators has no output type in the list, but its template has.
      const template = { output_type: null, config: { output: "choices" } };
      const next = row({ result: ["bad"], output_type: "choices" });
      for (const rows of [[], [next]]) {
        const { scores, after } = await run({ template, earlier: { [T1]: rows }, scores: { [T1]: [rows] }, written: [[wrote(T1, { output_type, output_str })]] });
        expect(scores[0]).toMatchObject({ status: "completed", result, score: null, passed: null, error: null });
        expect(after).not.toContain(TRACE);
      }
    });

    // Evaluators of the form that have the choices only in the explanation, the text is empty: another LLM that may give
    // several (`data.result`), and Future AGI Agents, with one choice or several (`data`).
    test.each([
      ["another LLM, two choices", { data: { result: ["red", "blue"] }, reason: "x" }, ["red", "blue"]],
      ["another LLM, one choice", { data: { result: ["red"] }, reason: "x" }, ["red"]],
      ["another LLM, a long reason, which the server cuts", '{"data": {"result": ["red", "a ] \\"b\\""]}, "model": "m", "reason": "long [truncated]', ["red", 'a ] "b"']],
      ["Future AGI Agents, two choices", { data: ["red", "blue"], reason: "x" }, ["red", "blue"]],
      ["Future AGI Agents, one choice", { data: ["red"], reason: "x" }, ["red"]],
      [
        "Future AGI Agents, a long reason, which the server cuts",
        '{"data": ["red", "a ] \\"b\\""], "model": "m", "output": "choices", "reason": "{\\"data\\": [\\"green\\"]} [truncated]',
        ["red", 'a ] "b"'],
      ],
    ])("choices of the form are a list at once, whatever the trace shows: %s", async (_what, results_explanation, result) => {
      const next = row({ result: ["green"], output_type: "choices" });
      for (const rows of [[], [next]]) {
        const written = [[wrote(T1, { output_type: null, results_explanation })]];
        const { scores, after } = await run({ earlier: { [T1]: rows }, scores: { [T1]: [rows] }, written });
        expect(scores[0]).toMatchObject({ status: "completed", result, score: null, passed: null, error: null });
        expect(after).toEqual([LIST]);
      }
    });

    test("an explanation without choices is no result", async () => {
      // Of a list that is itself cut, no part is the result.
      const cut = ['{"data": {"result": ["red", "bl [truncated]', '{"data": ["red", "bl [truncated]', '{"data": ["red", [truncated]'];
      for (const results_explanation of [null, {}, { data: { result: [] } }, { data: { result: "red" } }, { data: [] }, { data: "red" }, "[truncated]", ...cut]) {
        const [first, later] = await twoReads({ written: [[wrote(T1, { output_type: null, results_explanation })]] });
        expect(first.status).toBe("pending");
        expect(later).toMatchObject({ status: "failed", result: null });
      }
      // A score or a verdict counts before it.
      for (const results_explanation of [{ data: { result: ["red"] } }, { data: ["red"] }]) {
        const number = await run({ written: [[wrote(T1, { output_type: null, output_float: 0.5, results_explanation })]] });
        expect(number.scores[0]).toMatchObject({ status: "completed", result: null, score: 50 });
        const verdict = await run({ written: [[wrote(T1, { output_type: null, output_bool: true, results_explanation })]] });
        expect(verdict.scores[0]).toMatchObject({ status: "completed", result: true, score: 100, passed: true });
      }
    });

    test("a score made from a choice has its text and its number, whatever the trace shows", async () => {
      const text = '{"score": 0.5, "choice": "fine"}';
      const next = row({ result: '{"score": 0.0, "choice": "bad"}', score: 0 });
      const written = [[wrote(T1, { output_type: "percentage", output_float: 0.5, output_str: text })]];
      for (const rows of [[], [next]]) {
        const { scores } = await run({ scores: { [T1]: [rows] }, written });
        expect(scores[0]).toMatchObject({ status: "completed", result: text, score: 50, passed: null, error: null });
      }
    });

    test("a choice that the task shows only in part is read from the trace", async () => {
      const written = [[wrote(T1, { output_type: "choices", output_str: "a long cho [truncated]" })]];
      const { scores } = await run({ scores: { [T1]: [[row({ result: ["bad"] })], [row({ result: ["a long choice"] })]] }, written });
      expect(scores[0]).toMatchObject({ status: "completed", result: ["a long choice"] });
    });

    test("without an answer about the template, a choice counts when the trace says the same", async () => {
      const path = `GET /model-hub/eval-templates/${TEMPLATE}/detail/`;
      const { scores } = await run(
        { fail: { [path]: { status: 503, body: { detail: "busy" } } }, scores: { [T1]: [[], [row({ result: ["good"] })]] }, written: [[wrote(T1, { output_type: null, output_str: "good" })]] },
        { mapping: { text: "output.value" } },
      );
      expect(scores[0]).toMatchObject({ status: "completed", result: ["good"] });
    });

    test("a text that the trace never shows is returned as the task has written it, also when it is cut", async () => {
      const other = row({ result: "other text" });
      const [first, later] = await twoReads({ scores: { [T1]: [[other]] }, written: [[wrote(T1, { output_type: null, output_str: "my text" })]] });
      expect(first.status).toBe("pending");
      expect(later).toMatchObject({ status: "completed", result: "my text", score: null });
      const long = row({ result: "my text and more" });
      const cut = await run({ scores: { [T1]: [[other], [long]] }, written: [[wrote(T1, { output_type: null, output_str: "my text [truncated]" })]] });
      expect(cut.scores[0]).toMatchObject({ status: "completed", result: "my text and more" });
    });

    test("a composite evaluator whose parts all failed is failed with the reason, and a choice named None is a result", async () => {
      const none = { ...wrote(T1, { output_type: null, output_str: "None" }), reason: "[part] (FAILED: boom)" };
      const composite = await run({ scores: { [T1]: [[row({ result: "None" })]] }, written: [[none]] });
      expect(composite.scores[0]).toMatchObject({ status: "failed", result: null, score: null, error: "the evaluation gave no result: [part] (FAILED: boom)" });
      const choice = await run({ scores: { [T1]: [[row({ result: ["None"] })]] }, written: [[none]] });
      expect(choice.scores[0]).toMatchObject({ status: "completed", result: ["None"], error: null });
    });

    test("an evaluation is never completed without a value", async () => {
      for (const rows of [[], [row({})]]) {
        const [first, later] = await twoReads({ scores: { [T1]: [rows] }, written: [[wrote(T1, { output_type: null })]] });
        expect(first.status).toBe("pending");
        expect(later).toMatchObject({ status: "failed", result: null, score: null, error: "the evaluation gave no result" });
      }
    });

    test("every page of the list is read, and a failed task ends the wait for the others", async () => {
      const { scores, after } = await run(
        { taskStatus: ["failed"], written: [[wrote(T1, yes), wrote(T2, yes), wrote(T3, yes)]] },
        { traceIds: [T1, T2, T3, T4] },
      );
      expect(scores.map((s) => [s.status, s.error])).toEqual([["completed", null], ["completed", null], ["completed", null], ["failed", "eval task failed"]]);
      expect(after.filter((r) => r === LIST)).toHaveLength(2);
    });

    test("a server without the list is asked for it once", async () => {
      const { scores, after } = await run({ scores: { [T1]: [[], [], [passed]] } }, { timeoutMs: 5000 });
      expect(scores[0]).toMatchObject({ status: "completed", result: "Passed" });
      expect(after.filter((r) => r === LIST)).toHaveLength(1);
      expect(after.filter((r) => r === TRACE)).toHaveLength(3);
    });
  });

  test("an empty mapping path is refused before any request", async () => {
    const { fetch, calls } = backend({ configs: [] });

    const error = await caught(() => scorer(client(fetch)).scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", mapping: { text: "output.value", context: "" } }));

    expect(error).toBeInstanceOf(ScoreTracesError);
    expect(error.message).toContain("mapping.context");
    expect(calls).toHaveLength(0);
  });

  test("a wait flag that is not a literal is typed as either the results or the task handle", () => {
    // Type-level only: tsc checks these lines; the function is not called.
    async function typed(c: Client, flag: boolean): Promise<void> {
      const params = { project: PROJECT, traceIds: [T1], evalTemplate: "is_json", wait: flag };
      const either: TraceScore[] | ScoreTracesTask = await c.evals.scoreTraces(params);
      // @ts-expect-error a non-literal wait can resolve to the task handle, so it is not typed as the results alone
      const list: TraceScore[] = await c.evals.scoreTraces(params);
      const waited: TraceScore[] = await c.evals.scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json" });
      const handle: ScoreTracesTask = await c.evals.scoreTraces({ project: PROJECT, traceIds: [T1], evalTemplate: "is_json", wait: false });
      void [either, list, waited, handle];
    }
    expect(typeof typed).toBe("function");
  });

  test("a project name that matches no project is a ScoreTracesError", async () => {
    const { fetch, calls } = backend({ configs: [], projects: [{ id: PROJECT, name: "my-app-staging" }] });

    const error = await caught(() => scorer(client(fetch)).scoreTraces({ project: "my-app", traceIds: [T1], evalTemplate: "is_json", ...fast }));

    expect(error).toBeInstanceOf(ScoreTracesError);
    expect(error.message).toContain('"my-app"');
    expect(routes(calls)).toEqual(["GET /tracer/project/"]);
  });
});
