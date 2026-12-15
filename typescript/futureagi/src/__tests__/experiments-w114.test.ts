import { Experiments } from "../platform/resources/experiments";

class FakeTransport {
  public calls: Array<{ method: string; path: string; body?: unknown; query?: unknown }> = [];
  constructor(
    private readonly handler: (method: string, path: string, opts: { body?: unknown; query?: unknown }) => unknown,
  ) {}

  async raw(method: string, path: string, opts: { body?: unknown; query?: unknown } = {}): Promise<unknown> {
    this.calls.push({ method, path, body: opts.body, query: opts.query });
    return this.handler(method, path, opts);
  }
}

describe("Experiments uploadResults, external runs, pairwiseJudge, and result reviews", () => {
  it("uploads per-row results with automatic <=100 batching and strict external run schema", async () => {
    let pollRun = 0;
    const transport = new FakeTransport((method, path, opts) => {
      if (method === "GET" && path === "/model-hub/datasets/ds-1/versions/") {
        return { status: true, result: { versions: [{ id: "dv-ts-1", version_number: 1 }] } };
      }
      if (method === "POST" && path === "/model-hub/experiment-runs/") {
        const body = opts.body as Record<string, any>;
        expect(body.dataset_version_id).toBe("dv-ts-1");
        expect(body.metadata).toEqual({ name: "ts-upload" });
        expect(body.expected_items).toHaveLength(125);
        expect(body.expected_items[0]).toEqual({ example_id: "r-0", trial_number: 1 });
        return { status: true, result: { run_id: "run-ts-1", experiment_id: "exp-ts-1" } };
      }
      if (method === "POST" && path === "/model-hub/experiment-runs/run-ts-1/results/") {
        const items = (opts.body as { items: Array<Record<string, any>> }).items;
        expect(items[0]!.example_id).toBe(items[0]!.receipt_key.split(":")[1]);
        expect(items[0]!.status).toBe("completed");
        return { status: true, result: { accepted: items.length } };
      }
      if (method === "GET" && path === "/model-hub/experiment-runs/run-ts-1/") {
        pollRun += 1;
        return { status: true, result: { run_id: "run-ts-1", status: pollRun >= 2 ? "completed" : "running" } };
      }
      if (method === "POST" && path === "/model-hub/experiment-runs/run-ts-1/evaluate/") {
        const body = opts.body as Record<string, any>;
        expect(body.evaluator_metric_id).toBe("metric-1");
        expect(typeof body.run_id).toBe("string");
        return { status: true, result: { eval_run_id: body.run_id, status: "started" } };
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });
    const exps = new Experiments(transport as never);
    const rows = Array.from({ length: 125 }, (_, i) => ({ row_id: `r-${i}`, output: `out-${i}` }));
    const res = await exps.uploadResults(rows, { datasetId: "ds-1", name: "ts-upload" });
    expect(res.run_id).toBe("run-ts-1");
    expect(res.uploaded_count).toBe(125);
    expect(res.batch_count).toBe(2);
    const batchSizes = transport.calls
      .filter((c) => c.path.endsWith("/results/"))
      .map((c) => ((c.body as { items: unknown[] }).items).length);
    expect(batchSizes).toEqual([100, 25]);

    expect((await exps.getExternalRun("run-ts-1")).run_id).toBe("run-ts-1");
    expect((await exps.evaluateExternalRun("run-ts-1", { evaluatorMetricId: "metric-1" })).status).toBe("started");
  });

  it("supports pairwiseJudge with wait polling, listPairwiseJudges, pairwisePreference, summary, cancel, and result reviews", async () => {
    const transport = new FakeTransport((method, path, opts) => {
      if (method === "POST" && path === "/model-hub/experiments/v2/exp-1/pairwise/judges/") {
        expect(opts.body).toEqual({ run_a: "v1", run_b: "v2" });
        return { status: true, result: { job_id: "pj-ts-1", status: "running" } };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-1/pairwise/judges/") {
        expect(opts.query).toEqual({ run_a: "v1", run_b: "v2", offset: 0, limit: 50 });
        return { status: true, result: { results: [{ job_id: "pj-ts-1" }] } };
      }
      if (method === "POST" && path === "/model-hub/experiments/v2/exp-1/pairwise/") {
        expect(opts.body).toEqual({ run_a: "v1", run_b: "v2", row_id: "r1", winner: "b", note: "better" });
        return { status: true, result: { saved: true } };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-1/pairwise/judges/pj-ts-1/") {
        return { status: true, result: { job_id: "pj-ts-1", status: "completed", winner: "candidate_b" } };
      }
      if (method === "GET" && path === "/model-hub/experiments/v2/exp-1/pairwise/summary/") {
        return { status: true, result: { wins_b: 9 } };
      }
      if (method === "POST" && path === "/model-hub/experiments/v2/exp-1/pairwise/judges/pj-ts-1/cancel/") {
        return { status: true, result: { job_id: "pj-ts-1", status: "canceled" } };
      }
      if (method === "POST" && path === "/model-hub/datasets/ds-1/result-reviews/") {
        const b = opts.body as Record<string, any>;
        expect(b.mode).toBe("rubric");
        expect(b.experiment_id).toBeUndefined();
        expect(b.row_ids).toBeUndefined();
        return { status: true, result: { id: "rev-ts-1", name: b.name } };
      }
      if (method === "GET" && path === "/model-hub/datasets/ds-1/result-reviews/") {
        expect(opts.query).toBeUndefined();
        return { status: true, result: [{ id: "rev-ts-1", name: "review-1" }] };
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });

    const exps = new Experiments(transport as never);
    const pj = await exps.pairwiseJudge("exp-1", {
      candidateA: "v1",
      candidateB: "v2",
      wait: true,
      pollIntervalMs: 1,
      sleep: async () => {},
    });
    expect(pj.status).toBe("completed");
    expect(pj.winner).toBe("candidate_b");
    expect((await exps.listPairwiseJudges("exp-1", { runA: "v1", runB: "v2" })).results).toEqual([{ job_id: "pj-ts-1" }]);
    expect((await exps.pairwisePreference("exp-1", { runA: "v1", runB: "v2", rowId: "r1", winner: "b", note: "better" })).saved).toBe(true);
    expect((await exps.pairwiseSummary("exp-1")).wins_b).toBe(9);
    expect((await exps.cancelPairwiseJudge("exp-1", "pj-ts-1")).status).toBe("canceled");

    const rev = await exps.startReview("ds-1", { name: "review-1", experimentId: "exp-1", rowIds: ["r1"] });
    expect(rev.id).toBe("rev-ts-1");
    const listed = await exps.listReviews("ds-1", { experimentId: "exp-1" });
    expect(listed).toHaveLength(1);
    expect(listed[0]!.id).toBe("rev-ts-1");
  });
});
