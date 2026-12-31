import { BadRequestError, ConflictError } from "../platform/errors";
import { evalMetric, Experiments, inlineMessagesSource } from "../platform/resources/experiments";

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
  it.each(["score", "scores", "passed"])("rejects inline %s fields before upload", async (field) => {
    const transport = new FakeTransport(() => {
      throw new Error("network should not be called");
    });
    await expect(
      new Experiments(transport as never).uploadResults(
        [{ example_id: "row-1", [field]: false }],
        { runId: "run-1", create: false },
      ),
    ).rejects.toThrow(
      /does not accept inline.*evaluatorMetricIds.*evaluateExternalRun\(\).*evaluatorVersionId.*mapping.*score_refs/,
    );
    expect(transport.calls).toHaveLength(0);
  });

  it("does not replace all sources of an experiment by none", async () => {
    const transport = new FakeTransport(() => ({ result: { appended: false } }));
    const exps = new Experiments(transport as never);
    const source = { prompt_id: "p-1", prompt_version: "v-1", model: "gpt-4o" };
    for (const appendOnly of [false, true, undefined, null]) {
      await expect(exps.addVariant("exp-1", { sources: [], appendOnly: appendOnly as never })).rejects.toThrow(
        /sources is empty.*nothing was sent/,
      );
    }
    for (const appendOnly of ["false", "0", "", "true", 0, 1, {}, []]) {
      for (const sources of [[], [source as never]]) {
        await expect(exps.addVariant("exp-1", { sources, appendOnly: appendOnly as never })).rejects.toThrow(
          /appendOnly must be true or false.*Nothing was sent/,
        );
      }
    }
    expect(transport.calls).toHaveLength(0);
    await exps.addVariant("exp-1", { sources: [source as never], appendOnly: false });
    expect(transport.calls[0]!.body).toMatchObject({ append_only: false, prompt_config: [source] });
  });

  it.each([null, "abc", 7])("names the missing example_id for the row %p", async (row) => {
    const transport = new FakeTransport(() => {
      throw new Error("network should not be called");
    });
    await expect(
      new Experiments(transport as never).uploadResults([row as never], { datasetId: "ds-1" }),
    ).rejects.toThrow("Each uploaded result item requires example_id (or row_id).");
    expect(transport.calls).toHaveLength(0);
  });

  it.each([
    ["undefined", undefined],
    ["null", null],
    ["empty", []],
    ["filled", [{ role: "user", content: "hi" }]],
  ])("sends a saved prompt whose messages are %s", async (_name, messages) => {
    const transport = new FakeTransport(() => ({
      status: true,
      result: { experiment_id: "exp-1", run_id: "run-1", status: "started" },
    }));
    const source = { prompt_id: "p-1", prompt_version: "v-1", model: "m", messages };
    await new Experiments(transport as never).run({
      name: "saved-prompt",
      datasetId: "ds-1",
      sources: [source],
      evaluations: [evalMetric({ templateId: "metric-1", name: "quality" })],
    });
    expect((transport.calls[0]!.body as Record<string, any>).prompt_config).toEqual([source]);
  });

  it.each(["tts", "image"] as const)("sends the messages of a %s source without its prompt_id", async (experimentType) => {
    const transport = new FakeTransport(() => ({
      status: true,
      result: { experiment_id: "exp-1", run_id: "run-1", status: "started" },
    }));
    const messages = [{ role: "user", content: "hi" }];
    await new Experiments(transport as never).run({
      name: "messages",
      datasetId: "ds-1",
      experimentType,
      sources: [{ prompt_id: "p-1", prompt_version: "v-1", model: "m", messages, modelParams: { speed: 1 } }],
      evaluations: [evalMetric({ templateId: "metric-1", name: "quality" })],
    });
    const [sent] = (transport.calls[0]!.body as Record<string, any>).prompt_config;
    expect(sent).toMatchObject({ messages, model: "m", model_params: { speed: 1 } });
    expect(sent).not.toHaveProperty("prompt_id");
  });

  it("requires itemIds and mapping when evaluatorVersionId is omitted", async () => {
    const transport = new FakeTransport(() => ({ status: true, result: { status: "started" } }));
    const exps = new Experiments(transport as never);
    await expect(exps.evaluateExternalRun("run-1", { evaluatorMetricId: "metric-1" })).rejects.toThrow(
      /evaluatorVersionId.*itemIds.*mapping/,
    );
    expect(transport.calls).toHaveLength(0);
    await exps.evaluateExternalRun("run-1", {
      evaluatorMetricId: "metric-1",
      itemIds: ["row-1"],
      mapping: { output: "output" },
    });
    expect((transport.calls[0]!.body as Record<string, unknown>).item_ids).toEqual(["row-1"]);
  });

  it("rejects inline messages for llm and keeps them valid for tts", async () => {
    const transport = new FakeTransport(() => ({
      status: true,
      result: { experiment_id: "exp-1", run_id: "run-1", status: "started" },
    }));
    const exps = new Experiments(transport as never);
    const args = {
      name: "inline-source",
      datasetId: "ds-1",
      sources: [inlineMessagesSource({ messages: [{ role: "user", content: "hi" }], model: "m" })],
      evaluations: [evalMetric({ templateId: "metric-1", name: "quality" })],
    };
    await expect(exps.run(args)).rejects.toThrow(/inlineMessagesSource.*llm/);
    const run = await exps.run({ ...args, experimentType: "tts" });
    expect(run.experimentId).toBe("exp-1");
  });

  it("uploads per-row results with automatic <=100 batching and dataset_id auto-snapshot", async () => {
    let pollRun = 0;
    const transport = new FakeTransport((method, path, opts) => {
      if (method === "GET" && path === "/model-hub/datasets/ds-1/versions/") {
        throw new Error("GET /versions/ must not be called when datasetVersionId is omitted");
      }
      if (method === "POST" && path === "/model-hub/experiment-runs/") {
        const body = opts.body as Record<string, any>;
        expect(body.dataset_id).toBe("ds-1");
        expect(body.dataset_version_id).toBeUndefined();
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
    expect(
      (await exps.evaluateExternalRun("run-ts-1", {
        evaluatorMetricId: "metric-1",
        itemIds: ["r-0"],
        mapping: { output: "output" },
      })).status,
    ).toBe("started");
  });

  it.each([
    [
      "400 missing dataset_version_id",
      () =>
        new BadRequestError("400 HTTP 400", 400, {
          status: false,
          result: { dataset_version_id: ["This field is required."], dataset_id: ["Unknown field."] },
        }),
    ],
    [
      "409 outside dataset version",
      () =>
        new ConflictError("409 run plan contains an example outside the dataset version", 409, {
          status: false,
          message: "run plan contains an example outside the dataset version",
        }),
    ],
  ])("falls back to live-row capture snapshot on older backend (%s)", async (_label, makeError) => {
    const row1 = "11111111-1111-4111-8111-111111111111";
    const row2 = "22222222-2222-4222-8222-222222222222";
    let createAttempts = 0;
    const transport = new FakeTransport((method, path, opts) => {
      if (method === "POST" && path === "/model-hub/experiment-runs/") {
        createAttempts += 1;
        const body = opts.body as Record<string, any>;
        if (createAttempts === 1) {
          expect(body.dataset_id).toBe("ds-1");
          expect(body.dataset_version_id).toBeUndefined();
          throw makeError();
        }
        expect(body.dataset_version_id).toBe("ver-snap-1");
        expect(body.dataset_id).toBeUndefined();
        return { status: true, result: { run_id: "run-fallback-1" } };
      }
      if (method === "GET" && path === "/model-hub/develops/ds-1/get-dataset-table/") {
        const page = Number((opts.query as Record<string, unknown> | undefined)?.current_page_index ?? 0);
        if (page === 0) {
          return {
            result: {
              column_config: [{ id: "c1", name: "question" }],
              table: [{ row_id: row1, c1: { cell_value: "q1" } }],
              metadata: { has_more: true },
            },
          };
        }
        return {
          result: {
            column_config: [{ id: "c1", name: "question" }],
            table: [{ row_id: row2, c1: { cell_value: "q2" } }],
            metadata: { has_more: false },
          },
        };
      }
      if (method === "POST" && path === "/model-hub/datasets/ds-1/versions/") {
        const body = opts.body as { items: Array<Record<string, unknown>> };
        expect(body.items).toEqual([
          { input: { values: { question: "q1" } }, legacy_row_id: row1 },
          { input: { values: { question: "q2" } }, legacy_row_id: row2 },
        ]);
        return { status: true, result: { id: "ver-snap-1" } };
      }
      if (method === "POST" && path === "/model-hub/experiment-runs/run-fallback-1/results/") {
        return { status: true, result: { accepted: 2 } };
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });

    const exps = new Experiments(transport as never);
    const out = await exps.uploadResults(
      [
        { row_id: row1, output: "a1" },
        { row_id: row2, output: "a2" },
      ],
      { datasetId: "ds-1", name: "ts-fallback" },
    );
    expect(out.run_id).toBe("run-fallback-1");
    expect(createAttempts).toBe(2);
    expect(transport.calls.map((c) => `${c.method} ${c.path}`)).toEqual([
      "POST /model-hub/experiment-runs/",
      "GET /model-hub/develops/ds-1/get-dataset-table/",
      "GET /model-hub/develops/ds-1/get-dataset-table/",
      "POST /model-hub/datasets/ds-1/versions/",
      "POST /model-hub/experiment-runs/",
      "POST /model-hub/experiment-runs/run-fallback-1/results/",
    ]);
  });

  it("does not fall back on unrelated 400 or explicit datasetVersionId", async () => {
    const unrelatedTransport = new FakeTransport((method, path) => {
      if (method === "POST" && path === "/model-hub/experiment-runs/") {
        throw new BadRequestError("400 invalid expected_items", 400, { expected_items: ["bad"] });
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });
    const exps = new Experiments(unrelatedTransport as never);
    await expect(
      exps.uploadResults([{ row_id: "r-1", output: "ok" }], { datasetId: "ds-1" }),
    ).rejects.toBeInstanceOf(BadRequestError);

    const explicitTransport = new FakeTransport((method, path, opts) => {
      if (method === "POST" && path === "/model-hub/experiment-runs/") {
        const body = opts.body as Record<string, unknown>;
        expect(body.dataset_version_id).toBe("ver-pinned");
        expect(body.dataset_id).toBeUndefined();
        throw new ConflictError("409 outside the dataset version", 409, {
          message: "run plan contains an example outside the dataset version",
        });
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });
    const expsExplicit = new Experiments(explicitTransport as never);
    await expect(
      expsExplicit.uploadResults([{ row_id: "r-1", output: "ok" }], {
        datasetId: "ds-1",
        datasetVersionId: "ver-pinned",
      }),
    ).rejects.toBeInstanceOf(ConflictError);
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
