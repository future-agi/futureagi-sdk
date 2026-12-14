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

describe("Experiments uploadResults, pairwiseJudge, and result reviews", () => {
  it("uploads per-row results with automatic <=100 batching", async () => {
    const transport = new FakeTransport((method, path, opts) => {
      if (method === "POST" && path === "/model-hub/experiment-runs/") {
        return { status: true, result: { run_id: "run-ts-1", experiment_id: "exp-ts-1" } };
      }
      if (method === "POST" && path === "/model-hub/experiment-runs/run-ts-1/results/") {
        const items = (opts.body as { items: unknown[] }).items;
        return { status: true, result: { accepted: items.length } };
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
  });

  it("supports pairwiseJudge with wait polling, summary, cancel, and result reviews", async () => {
    const transport = new FakeTransport((method, path, opts) => {
      if (method === "POST" && path === "/model-hub/experiments/v2/exp-1/pairwise/judges/") {
        return { status: true, result: { job_id: "pj-ts-1", status: "running" } };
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
        return { status: true, result: { id: "rev-ts-1", name: (opts.body as { name: string }).name } };
      }
      if (method === "GET" && path === "/model-hub/datasets/ds-1/result-reviews/") {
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
    });
    expect(pj.status).toBe("completed");
    expect(pj.winner).toBe("candidate_b");
    expect((await exps.pairwiseSummary("exp-1")).wins_b).toBe(9);
    expect((await exps.cancelPairwiseJudge("exp-1", "pj-ts-1")).status).toBe("canceled");

    const rev = await exps.startReview("ds-1", { name: "review-1", experimentId: "exp-1" });
    expect(rev.id).toBe("rev-ts-1");
    const listed = await exps.listReviews("ds-1", { experimentId: "exp-1" });
    expect(listed).toHaveLength(1);
    expect(listed[0].id).toBe("rev-ts-1");
  });
});
