import { ExperimentRun, Experiments } from "../platform/resources/experiments";

describe("ExperimentRun traceUrl, traces, openTrace, open, and uploadResults trace metadata", () => {
  const originalAppUrl = process.env.FI_APP_URL;
  const originalBaseUrl = process.env.FI_BASE_URL;

  beforeEach(() => {
    delete process.env.FI_APP_URL;
    delete process.env.FI_BASE_URL;
  });

  afterAll(() => {
    if (originalAppUrl !== undefined) process.env.FI_APP_URL = originalAppUrl;
    else delete process.env.FI_APP_URL;
    if (originalBaseUrl !== undefined) process.env.FI_BASE_URL = originalBaseUrl;
    else delete process.env.FI_BASE_URL;
  });

  test("traceUrl builds experiment traces URL, external run URL, and per-trace Observe URL", () => {
    const stubTransport = {
      config: { baseUrl: "https://selfhost.example.com" },
      raw: async () => ({ result: {} }),
    };
    const exps = new Experiments(stubTransport as never);

    const run = new ExperimentRun(exps, {
      id: "exp-1",
      experimentId: "exp-1",
      runId: "run-1",
      name: "prompt-exp",
      status: "completed",
      datasetId: "ds-1",
      snapshotDatasetId: null,
      experimentType: "llm",
      workflowId: null,
      message: "",
      raw: {},
    });

    expect(run.traceUrl()).toBe(
      "https://selfhost.example.com/dashboard/develop/experiment/exp-1/traces?datasetId=ds-1&run=run-1",
    );
    expect(run.traceUrl("trace-abc")).toBe(
      "https://selfhost.example.com/dashboard/observe/traces/trace-abc",
    );
    expect(run.traceUrl({ traceId: "trace-abc", projectId: "proj-42" })).toBe(
      "https://selfhost.example.com/dashboard/observe/proj-42/trace/trace-abc",
    );

    const externalRun = new ExperimentRun(exps, {
      id: "",
      experimentId: "",
      runId: "ext-run-7",
      name: "sdk-upload",
      status: "completed",
      datasetId: "ds-7",
      snapshotDatasetId: null,
      experimentType: "llm",
      workflowId: null,
      message: "",
      raw: {},
    });
    expect(externalRun.traceUrl()).toBe(
      "https://selfhost.example.com/dashboard/develop/ds-7?tab=experiments&run=ext-run-7",
    );

    const emptyRun = new ExperimentRun(exps, {
      id: "",
      experimentId: "",
      runId: "",
      name: "empty",
      status: "pending",
      datasetId: "",
      snapshotDatasetId: null,
      experimentType: "llm",
      workflowId: null,
      message: "",
      raw: {},
    });
    expect(emptyRun.traceUrl()).toBeNull();
  });

  test("traces() queries GET /model-hub/experiment-runs/:runId/traces/", async () => {
    const calls: Array<{ method: string; path: string; query?: Record<string, unknown> }> = [];
    const stubTransport = {
      config: { baseUrl: "https://app.futureagi.com" },
      raw: async (method: string, reqPath: string, opts?: { query?: Record<string, unknown> }) => {
        calls.push({ method, path: reqPath, query: opts?.query });
        return {
          result: {
            items_with_trace: 2,
            traces: [
              { trace_id: "t1", example_id: "r1" },
              { trace_id: "t2", example_id: "r2" },
            ],
            not_joined: [],
          },
        };
      },
    };
    const exps = new Experiments(stubTransport as never);
    const run = new ExperimentRun(exps, {
      id: "exp-2",
      experimentId: "exp-2",
      runId: "run-2",
      name: "traced",
      status: "completed",
      datasetId: "ds-2",
      snapshotDatasetId: null,
      experimentType: "llm",
      workflowId: null,
      message: "",
      raw: {},
    });

    const page = await run.traces({ limit: 20, offset: 5 });
    expect(page.items_with_trace).toBe(2);
    expect(calls).toHaveLength(1);
    expect(calls[0]).toEqual({
      method: "GET",
      path: "/model-hub/experiment-runs/run-2/traces/",
      query: { limit: 20, offset: 5 },
    });
  });

  test("openTrace() and open() invoke opener with validated http(s) URL and reject unsafe schemes", async () => {
    const stubTransport = {
      config: { baseUrl: "https://app.futureagi.com" },
      raw: async () => ({ result: {} }),
    };
    const exps = new Experiments(stubTransport as never);
    const run = new ExperimentRun(exps, {
      id: "exp-3",
      experimentId: "exp-3",
      runId: "run-3",
      name: "open-test",
      status: "completed",
      datasetId: "ds-3",
      snapshotDatasetId: null,
      experimentType: "llm",
      workflowId: null,
      message: "",
      raw: {},
    });

    const opened: string[] = [];
    const url = await run.open({
      opener: (u) => {
        opened.push(u);
      },
    });
    expect(url).toBe(
      "https://app.futureagi.com/dashboard/develop/experiment/exp-3/traces?datasetId=ds-3&run=run-3",
    );
    expect(opened).toEqual([url]);

    const rowUrl = await run.openTrace({
      traceId: "deadbeef",
      projectId: "proj-1",
      opener: (u) => {
        opened.push(u);
      },
    });
    expect(rowUrl).toBe("https://app.futureagi.com/dashboard/observe/proj-1/trace/deadbeef");
    expect(opened[1]).toBe(rowUrl);

    await expect(
      run.openTrace({ baseUrl: "javascript:alert(1)", opener: () => undefined }),
    ).rejects.toThrow(/non-http/i);

    const emptyRun = new ExperimentRun(exps, {
      id: "",
      experimentId: "",
      runId: "",
      name: "empty",
      status: "pending",
      datasetId: "",
      snapshotDatasetId: null,
      experimentType: "llm",
      workflowId: null,
      message: "",
      raw: {},
    });
    await expect(emptyRun.open({ opener: () => undefined })).rejects.toThrow(
      /Cannot build trace URL/,
    );
  });

  test("uploadResults preserves app_url, trace_url, and uploaded trace_ids", async () => {
    const stubTransport = {
      config: { baseUrl: "https://app.futureagi.com" },
      raw: async (_method: string, reqPath: string) => {
        if (reqPath === "/model-hub/experiment-runs/") {
          return {
            result: {
              run_id: "run-up-1",
              app_url: "https://app.futureagi.com/dashboard/develop/ds-9?tab=experiments&run=run-up-1",
            },
          };
        }
        return { result: { accepted: 2 } };
      },
    };
    const exps = new Experiments(stubTransport as never);
    const out = await exps.uploadResults(
      [
        { row_id: "r1", output: "a", trace_id: "11111111111111111111111111111111" },
        { row_id: "r2", output: "b", trace_id: "22222222222222222222222222222222" },
      ],
      { datasetVersionId: "ver-9" },
    );
    expect(out.app_url).toBe(
      "https://app.futureagi.com/dashboard/develop/ds-9?tab=experiments&run=run-up-1",
    );
    expect(out.trace_ids).toEqual([
      "11111111111111111111111111111111",
      "22222222222222222222222222222222",
    ]);
  });
});
