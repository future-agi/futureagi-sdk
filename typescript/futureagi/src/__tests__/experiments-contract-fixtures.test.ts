import { a2aSource, evalMetric, Experiments } from "../experiments";

interface RecordedCall {
  method: string;
  path: string;
  query?: Record<string, unknown>;
  body?: Record<string, unknown>;
}

function makeFixtureTransport(
  handler: (method: string, path: string, opts: { query?: Record<string, unknown>; body?: Record<string, unknown> }) => unknown,
) {
  const calls: RecordedCall[] = [];
  const transport = {
    raw: async (
      method: string,
      path: string,
      opts: { query?: Record<string, unknown>; body?: Record<string, unknown> } = {},
    ) => {
      calls.push({ method, path, query: opts.query, body: opts.body });
      return handler(method, path, opts);
    },
  };
  return { calls, transport };
}

describe("Experiments contract-fixture regressions", () => {
  test.each([
    ["items", [{ row_id: "r-1", output: "hello" }], "uploadResults"],
    ["outputs", [], "uploadResults"],
    ["scores", [{ name: "accuracy", score: 0.95 }], "runEvaluations"],
    ["judgements", [{ winner: "a" }], "pairwisePreference"],
    ["status", "completed", "finished run"],
    ["metadata", { source: "ci" }, "uploadResults"],
    ["label", "nightly", "does not take it"],
  ])("recordRun refuses %s, which the server does not take, before any request", async (name, value, instead) => {
    const { calls, transport } = makeFixtureTransport(() => ({}));
    const error: any = await new Experiments(transport as never).recordRun("exp-1", "run-1", { [name]: value }).catch((e) => e);
    expect(error.message).toContain(`recordRun() cannot send '${name}'`);
    expect(error.message).toContain(instead);
    expect(calls).toEqual([]);
  });

  test("recordRun sends an empty body", async () => {
    const { calls, transport } = makeFixtureTransport((method, path) => {
      expect(method).toBe("POST");
      expect(path).toBe("/model-hub/experiments/v2/exp-1/runs/run-1/record/");
      return { status: true, result: { recorded: true, run_id: "run-1" } };
    });
    const exps = new Experiments(transport as never);
    expect((await exps.recordRun("exp-1", "run-1", { status: undefined })).recorded).toBe(true);
    await exps.recordRun("exp-1", "run-1");
    expect(calls.map((call) => call.body)).toEqual([{}, {}]);
  });

  test("pairwiseJudge enforces strict run_a/run_b/judge_version contract and createTraceRun refuses traceIds", async () => {
    const { calls, transport } = makeFixtureTransport((method, path) => {
      if (method === "GET" && path === "/model-hub/datasets/ds-1/versions/") {
        return { status: true, result: { versions: [{ id: "ver-1" }] } };
      }
      if (method === "POST" && path === "/model-hub/experiments/v2/exp-1/pairwise/judges/") {
        return { status: true, result: { job_id: "pj-1", status: "completed" } };
      }
      if (method === "POST" && path === "/model-hub/datasets/ds-1/trace-runs/") {
        return { status: true, result: { trace_run_id: "tr-1", status: "started" } };
      }
      throw new Error(`Unexpected call: ${method} ${path}`);
    });

    const exps = new Experiments(transport as never);
    const pj = await exps.pairwiseJudge("exp-1", {
      candidateA: "run-a",
      candidateB: "run-b",
      judgeTemplateId: "judge-v1",
      rowIds: ["r-1", "r-2"],
      traceIds: ["t-10", "t-11"],
    });
    expect(pj.job_id).toBe("pj-1");
    expect(calls[0]!.body).toEqual({
      run_a: "run-a",
      run_b: "run-b",
      judge_version: "judge-v1",
    });

    await exps.pairwiseJudge("exp-1", {
      runA: "run-a",
      runB: "run-b",
      judgeVersion: "judge-v2",
      row_ids: ["r-3"],
      trace_ids: ["t-12"],
    });
    expect(calls[1]!.body).toEqual({
      run_a: "run-a",
      run_b: "run-b",
      judge_version: "judge-v2",
    });

    const before = calls.length;
    for (const params of [{ traceIds: ["tr-a"] }, { traceIds: ["tr-a"], preview: true }]) {
      await expect(exps.createTraceRun("ds-1", params)).rejects.toThrow(/cannot send 'traceIds'.*projectId.*matchKey/);
      await expect(exps.runOnTraces("ds-1", params)).rejects.toThrow("cannot send 'traceIds'");
    }
    expect(calls).toHaveLength(before);
    const tr = await exps.createTraceRun("ds-1", { projectId: "proj-1" });
    expect(tr.trace_run_id).toBe("tr-1");
    const trCall = calls.find((c) => c.path === "/model-hub/datasets/ds-1/trace-runs/")!;
    expect(trCall.body).toEqual({ dataset_version_id: "ver-1", project_id: "proj-1", match_key: "example_id" });
  });

  test("a2aSource allows card_url-only construction in camelCase and snake_case, and quickTest derives a2a config", async () => {
    const srcCamel = a2aSource({ cardUrl: "https://agent.example.invalid/.well-known/agent.json" });
    const srcSnake = a2aSource({ card_url: "https://agent2.example.invalid/.well-known/agent.json" });

    expect(() => a2aSource({})).toThrow(/cardUrl.*card/i);
    expect(() => a2aSource({ cardUrl: "   " })).toThrow(/cardUrl.*card/i);

    const { calls, transport } = makeFixtureTransport((method, path) => {
      if (method === "POST" && path === "/model-hub/experiments/v2/") {
        return { status: true, result: { experiment_id: "exp-a2a", run_id: "run-a2a", status: "STARTED" } };
      }
      if (method === "POST" && path === "/model-hub/datasets/ds-1/quick-tests/") {
        return { status: true, result: { experiment_id: "exp-qt", run_id: "run-qt", status: "STARTED" } };
      }
      throw new Error(`Unexpected call: ${method} ${path}`);
    });

    const exps = new Experiments(transport as never);
    const handle = await exps.run({
      name: "a2a-card-url-only",
      datasetId: "ds-1",
      sources: [srcCamel, srcSnake, { card_url: "https://agent3.example.invalid/.well-known/agent.json" }],
      evaluations: [evalMetric({ templateId: "tpl-1", name: "quality" })],
    });
    expect(handle.experimentId).toBe("exp-a2a");
    expect(handle.runId).toBe("run-a2a");
    expect(calls[0]!.body?.prompt_config).toEqual([
      { target_type: "a2a", a2a: { card_url: "https://agent.example.invalid/.well-known/agent.json" } },
      { target_type: "a2a", a2a: { card_url: "https://agent2.example.invalid/.well-known/agent.json" } },
      { target_type: "a2a", a2a: { card_url: "https://agent3.example.invalid/.well-known/agent.json" } },
    ]);

    const qt = await exps.quickTest("ds-1", { sources: [srcCamel], rowId: "row-1" });
    expect(qt.experimentId).toBe("exp-qt");
    expect(qt.runId).toBe("run-qt");
    expect(calls[1]!.body?.config).toEqual({
      kind: "a2a",
      a2a: { card_url: "https://agent.example.invalid/.well-known/agent.json" },
    });
  });

  test("setSchedule enforces non-negative integer thresholds", async () => {
    const { calls, transport } = makeFixtureTransport((method, path, opts) => {
      expect(method).toBe("PUT");
      expect(path).toBe("/model-hub/experiments/v2/exp-sched/schedule/");
      return { status: true, result: opts.body };
    });

    const exps = new Experiments(transport as never);
    const outZero = await exps.setSchedule("exp-sched", { frequency: "daily", threshold: 0 });
    expect(outZero.threshold).toBe(0);
    expect(calls[0]!.body?.threshold).toBe(0);

    const outInt = await exps.setSchedule("exp-sched", { frequency: "weekly", weekday: 3, threshold: 80 });
    expect(outInt.threshold).toBe(80);
    expect(calls[1]!.body?.weekday).toBe(3);
    expect(calls[1]!.body?.threshold).toBe(80);

    for (const bad of [0.75, 0.925, -1, Number.NaN, Number.POSITIVE_INFINITY]) {
      await expect(
        exps.setSchedule("exp-sched", { frequency: "daily", threshold: bad }),
      ).rejects.toThrow(/non-negative integer/i);
    }
    expect(calls).toHaveLength(2);
  });

  test("start, wait, fetch (rows/stats), and open preserve experimentId and distinct runId", async () => {
    let polls = 0;
    const { calls, transport } = makeFixtureTransport((method, path) => {
      if (method === "POST" && path === "/model-hub/experiments/v2/") {
        return {
          status: true,
          result: {
            experiment_id: "exp-handle-42",
            run_id: "run-handle-99",
            name: "fixture-exp",
            status: "STARTED",
            dataset_id: "ds-1",
          },
        };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-handle-42/") {
        polls += 1;
        return {
          status: true,
          result: { id: "exp-handle-42", status: polls >= 2 ? "COMPLETED" : "RUNNING" },
        };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-handle-42/rows/") {
        return { status: true, result: { rows: [{ id: "row-1", output: "ok" }], total: 1 } };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-handle-42/stats/") {
        return { status: true, result: { pass_rate: 1.0 } };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-no-run/") {
        return { status: true, result: { id: "exp-no-run", status: "COMPLETED" } };
      }
      throw new Error(`Unexpected call: ${method} ${path}`);
    });

    const exps = new Experiments(transport as never);
    const handle = await exps.run({
      name: "fixture-exp",
      datasetId: "ds-1",
      sources: [a2aSource({ cardUrl: "https://agent.example.invalid/.well-known/agent.json" })],
      evaluations: [evalMetric({ templateId: "tpl-1", name: "acc" })],
    });
    expect(handle.experimentId).toBe("exp-handle-42");
    expect(handle.id).toBe("exp-handle-42");
    expect(handle.runId).toBe("run-handle-99");

    await handle.wait({ timeoutMs: 5_000, pollIntervalMs: 1, sleep: async () => {} });
    expect(handle.status).toBe("COMPLETED");
    expect(handle.experimentId).toBe("exp-handle-42");
    expect(handle.runId).toBe("run-handle-99");

    const rows = await handle.rows({ page: 1, pageSize: 25 });
    expect(rows.total).toBe(1);
    // The backend's table endpoint uses a zero-based current_page_index.
    // The public SDK page option remains one-based for compatibility.
    expect(calls.find((call) => call.path.endsWith("/rows/"))?.query).toEqual({
      current_page_index: 0,
      page_size: 25,
    });
    expect((await handle.stats()).pass_rate).toBe(1.0);

    const opened = await exps.open("exp-no-run");
    expect(opened.experimentId).toBe("exp-no-run");
    expect(opened.runId).toBe("");
  });
});
