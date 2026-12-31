import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { ExperimentRun, Experiments, runExperiment } from "../experiments";

describe("runExperiment local code-first runner and Experiments aliases", () => {
  test("runExperiment executes task & evaluators over rows and enforces failUnder/maxErrorRate", async () => {
    const res = await runExperiment({
      name: "greeting-eval",
      dataset: [
        { id: "r1", prompt: "hello" },
        { id: "r2", prompt: "world" },
      ],
      task: async (row) => `echo:${String(row.prompt)}`,
      evaluators: {
        hasPrefix: ({ output }) => String(output).startsWith("echo:"),
        lengthScore: ({ output }) => (String(output).length >= 10 ? 1.0 : 0.5),
      },
      failUnder: 0.9,
      maxErrorRate: 0.0,
    });

    expect(res.name).toBe("greeting-eval");
    expect(res.rows).toHaveLength(2);
    expect(res.summary.succeededRows).toBe(2);
    expect(res.summary.failedRows).toBe(0);
    expect(res.summary.meanScore).toBe(1.0);
    expect(res.summary.passed).toBe(true);
  });

  test("runExperiment captures task errors and respects maxErrorRate + optional upload", async () => {
    const uploaded: unknown[] = [];
    const res = await runExperiment({
      name: "upload-eval",
      datasetId: "00000000-0000-4000-8000-0000000000d1",
      dataset: [
        { id: "00000000-0000-4000-8000-000000000001", ok: true },
        { id: "00000000-0000-4000-8000-000000000002", ok: false },
      ],
      task: async (row) => {
        if (!row.ok) throw new Error("boom");
        return "good";
      },
      evaluators: [{ name: "exact", evaluate: ({ output }) => output === "good" }],
      maxErrorRate: 0.25,
      upload: true,
      client: {
        experiments: {
          uploadResults: async (items, opts) => {
            uploaded.push({ items, opts });
            return { run_id: "ext-run-1", uploaded: items.length };
          },
        },
      },
    });

    expect(res.summary.failedRows).toBe(1);
    expect(res.summary.errorRate).toBe(0.5);
    expect(res.summary.passed).toBe(false);
    expect(res.uploadResult).toEqual({ run_id: "ext-run-1", uploaded: 2 });
    expect(uploaded).toHaveLength(1);
    expect(
      (uploaded[0] as { items: Array<Record<string, unknown>> }).items.every(
        (item) => !("scores" in item),
      ),
    ).toBe(true);
  });

  test("Experiments.runOnTraces, rescore, and download({ format, filePath }) work end-to-end", async () => {
    const calls: Array<{ method: string; path: string; query?: Record<string, unknown> }> = [];
    const stubTransport = {
      raw: async (method: string, reqPath: string, opts?: { query?: Record<string, unknown> }) => {
        calls.push({ method, path: reqPath, query: opts?.query });
        if (reqPath.endsWith("/versions/")) {
          return { result: { versions: [{ id: "ver-ts-1" }] } };
        }
        if (reqPath.endsWith("/trace-runs/")) {
          return { result: { experiment_id: "exp-ts-1", run_id: "run-ts-1", status: "running" } };
        }
        if (reqPath.endsWith("/run-evaluations/")) {
          return { result: { queued: true } };
        }
        if (reqPath.endsWith("/download/")) {
          return new TextEncoder().encode("id,output\n1,ts-ok\n");
        }
        return { result: {} };
      },
    };

    const exps = new Experiments(stubTransport as never);
    const traceRes = await exps.runOnTraces("ds-ts", { name: "trace-ts", projectId: "proj-ts" });
    expect(traceRes.experiment_id).toBe("exp-ts-1");
    expect(calls[calls.length - 1].path).toBe("/model-hub/datasets/ds-ts/trace-runs/");

    const run = new ExperimentRun(exps, {
      id: "exp-ts-1",
      experimentId: "exp-ts-1",
      runId: "run-ts-1",
      name: "trace-ts",
      datasetId: "ds-ts",
      snapshotDatasetId: null,
      experimentType: "llm",
      status: "running",
      workflowId: null,
      message: "",
      raw: {},
    });
    const rescoreRes = await run.rescore({ evaluationIds: ["eval-ts-1"] });
    expect(rescoreRes).toEqual({ queued: true });
    expect(calls[calls.length - 1].path).toBe("/model-hub/experiments/exp-ts-1/run-evaluations/");

    const tmpFile = path.join(os.tmpdir(), `fi-exp-dl-${Date.now()}.csv`);
    try {
      const bytes = await run.download({ format: "csv", filePath: tmpFile });
      expect(new TextDecoder().decode(bytes)).toBe("id,output\n1,ts-ok\n");
      expect(fs.readFileSync(tmpFile, "utf8")).toBe("id,output\n1,ts-ok\n");
      expect(calls[calls.length - 1].query).toEqual({ format: "csv" });
    } finally {
      if (fs.existsSync(tmpFile)) fs.unlinkSync(tmpFile);
    }
  });
});
