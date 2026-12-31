import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import {
  clearExperimentAttachments,
  createJestExperimentReporter,
  createVitestExperimentReporter,
  evalMetric,
  Experiments,
  ExperimentTestReporter,
  promptSource,
  recordExperimentResult,
  runExperiment,
} from "../experiments";

interface RecordedRequest {
  method: string;
  path: string;
  body?: Record<string, unknown>;
}

function makeStubTransport(
  handler: (method: string, reqPath: string, body?: Record<string, unknown>) => unknown,
) {
  const calls: RecordedRequest[] = [];
  const transport = {
    raw: async (
      method: string,
      reqPath: string,
      opts: { query?: Record<string, unknown>; body?: Record<string, unknown> } = {},
    ) => {
      calls.push({ method, path: reqPath, body: opts.body });
      return handler(method, reqPath, opts.body);
    },
  };
  return { calls, transport };
}

describe("TypeScript dry-run / preview short-circuit", () => {
  test("createTraceRun preview/dryRun/noUpload makes zero HTTP requests and returns preview payload", async () => {
    const { calls, transport } = makeStubTransport((method, reqPath) => {
      if (method === "GET" && reqPath === "/model-hub/datasets/ds-1/versions/") {
        return { result: { versions: [{ id: "ver-latest" }] } };
      }
      if (method === "POST" && reqPath === "/model-hub/datasets/ds-1/trace-runs/") {
        return { result: { trace_run_id: "tr-live-1", status: "started" } };
      }
      throw new Error(`Unexpected request: ${method} ${reqPath}`);
    });

    const exps = new Experiments(transport as never);

    const previewRes = await exps.createTraceRun("ds-1", {
      datasetVersionId: "ver-1",
      projectId: "proj-1",
      preview: true,
    });
    expect(calls).toHaveLength(0);
    expect(previewRes).toMatchObject({
      preview: true,
      dry_run: true,
      uploaded: false,
      dataset_id: "ds-1",
      endpoint: "/model-hub/datasets/ds-1/trace-runs/",
      method: "POST",
    });
    expect(previewRes.payload).toMatchObject({
      dataset_version_id: "ver-1",
      project_id: "proj-1",
      match_key: "example_id",
      preview: true,
    });

    // dryRun and noUpload without datasetVersionId also issue zero requests (no GET, no POST).
    const dryRes = await exps.createTraceRun("ds-1", { dryRun: true });
    expect(calls).toHaveLength(0);
    expect(dryRes.uploaded).toBe(false);
    expect(dryRes.preview).toBe(true);

    const noUploadRes = await exps.runOnTraces("ds-1", { noUpload: true });
    expect(calls).toHaveLength(0);
    expect(noUploadRes.uploaded).toBe(false);

    // Normal invocation retains version resolution + POST behavior.
    const liveRes = await exps.createTraceRun("ds-1", { projectId: "proj-1" });
    expect(liveRes.trace_run_id).toBe("tr-live-1");
    expect(calls.map((c) => `${c.method} ${c.path}`)).toEqual([
      "GET /model-hub/datasets/ds-1/versions/",
      "POST /model-hub/datasets/ds-1/trace-runs/",
    ]);
  });

  test("Experiments.run dryRun/preview/noUpload makes zero POSTs while normal run POSTs", async () => {
    const { calls, transport } = makeStubTransport((method, reqPath) => {
      if (method === "POST" && reqPath === "/model-hub/experiments/v2/") {
        return {
          result: {
            experiment_id: "exp-live-1",
            run_id: "run-live-1",
            status: "STARTED",
          },
        };
      }
      throw new Error(`Unexpected request: ${method} ${reqPath}`);
    });

    const exps = new Experiments(transport as never);
    const common = {
      name: "dry-run-exp",
      datasetId: "ds-1",
      sources: [promptSource({ promptId: "p-1", promptVersion: "v1", model: "gpt-4o-mini" })],
      evaluations: [evalMetric({ templateId: "tpl-1", name: "accuracy" })],
    };

    const previewRun = await exps.run({ ...common, preview: true, wait: true });
    expect(calls).toHaveLength(0);
    expect(previewRun.status).toBe("PREVIEW");
    expect(previewRun.experimentId).toBe("");
    expect(previewRun.raw).toMatchObject({
      preview: true,
      dry_run: true,
      uploaded: false,
      endpoint: "/model-hub/experiments/v2/",
      method: "POST",
    });
    expect((previewRun.raw.payload as Record<string, unknown>).dataset_id).toBe("ds-1");

    const noUploadRun = await exps.run({ ...common, noUpload: true });
    expect(calls).toHaveLength(0);
    expect(noUploadRun.status).toBe("PREVIEW");

    const liveRun = await exps.run(common);
    expect(calls).toHaveLength(1);
    expect(calls[0]!.method).toBe("POST");
    expect(calls[0]!.path).toBe("/model-hub/experiments/v2/");
    expect(liveRun.experimentId).toBe("exp-live-1");
    expect(liveRun.runId).toBe("run-live-1");
  });

  test("runExperiment suppresses uploadResults when dryRun/noUpload/preview is set", async () => {
    let uploadCalls = 0;
    const res = await runExperiment({
      name: "local-preview",
      datasetId: "00000000-0000-4000-8000-0000000000d1",
      dataset: [{ id: "r1", q: "hi" }],
      task: (row) => `reply:${String(row.q)}`,
      evaluators: { nonEmpty: ({ output }) => Boolean(output) },
      upload: true,
      dryRun: true,
      client: {
        experiments: {
          uploadResults: async () => {
            uploadCalls += 1;
            return { run_id: "should-not-run" };
          },
        },
      },
    });

    expect(uploadCalls).toBe(0);
    expect(res.summary).toMatchObject({ succeededRows: 1, meanScore: 1, passed: null });
    expect(res.uploadResult).toEqual({
      preview: true,
      dry_run: true,
      uploaded: false,
      dataset_id: "00000000-0000-4000-8000-0000000000d1",
      name: "local-preview",
      item_count: 1,
    });
  });
});

const ROW_ID = "11111111-1111-4111-8111-111111111111";

describe("TypeScript experiment test reporters (Vitest & Jest)", () => {
  afterEach(() => {
    clearExperimentAttachments();
  });

  test("VitestExperimentReporter preserves test identity, inputs, outputs, scores, and run provenance", async () => {
    const outFile = path.join(os.tmpdir(), `fi-vitest-rep-${Date.now()}.json`);
    try {
      recordExperimentResult("qa.spec.ts::qa > answers capital", {
        rowId: "row-42",
        inputs: { question: "Capital of France?" },
        output: "Paris",
        expected: "Paris",
        scores: { exact: 1.0, concise: true },
        metadata: { model: "gpt-4o-mini" },
      });

      const reporter = createVitestExperimentReporter({
        name: "vitest-qa-suite",
        runId: "run-vitest-1",
        frameworkVersion: "2.1.0",
        outputFile: outFile,
        dryRun: true,
        provenance: { gitSha: "abc1234", gitBranch: "dev" },
      });

      reporter.onInit({});
      const report = await reporter.onFinished([
        {
          name: "qa.spec.ts",
          type: "suite",
          file: { filepath: "qa.spec.ts" },
          tasks: [
            {
              id: "qa.spec.ts::qa > answers capital",
              name: "answers capital",
              fullName: "qa > answers capital",
              type: "test",
              suite: { name: "qa" },
              location: { line: 12 },
              result: { state: "pass", duration: 14 },
            },
            {
              id: "qa.spec.ts::qa > handles failure",
              name: "handles failure",
              fullName: "qa > handles failure",
              type: "test",
              suite: { name: "qa" },
              meta: {
                futureagi: {
                  inputs: { question: "Capital of Spain?" },
                  output: "Lisbon",
                  expected: "Madrid",
                  scores: { exact: { score: 0.0, passed: false, reason: "mismatch" } },
                },
              },
              result: { state: "fail", duration: 9, errors: [{ message: "expected Madrid" }] },
            },
          ],
        },
      ]);

      expect(report.runId).toBe("run-vitest-1");
      expect(report.framework).toBe("vitest");
      expect(report.provenance.frameworkVersion).toBe("2.1.0");
      expect(report.provenance.gitSha).toBe("abc1234");
      expect(report.summary.total).toBe(2);
      expect(report.summary.passed).toBe(1);
      expect(report.summary.failed).toBe(1);
      expect(report.summary.perEvaluator.exact).toEqual({ meanScore: 0.5, count: 2 });

      const first = report.results[0]!;
      expect(first.testId).toBe("qa.spec.ts::qa > answers capital");
      expect(first.rowId).toBe("row-42");
      expect(first.inputs).toEqual({ question: "Capital of France?" });
      expect(first.output).toBe("Paris");
      expect(first.scores.exact!.score).toBe(1.0);
      expect(first.provenance).toMatchObject({ framework: "vitest", suite: "qa", file: "qa.spec.ts", line: 12 });

      const second = report.results[1]!;
      expect(second.status).toBe("failed");
      expect(second.error).toBe("expected Madrid");
      expect(second.output).toBe("Lisbon");

      const written = JSON.parse(fs.readFileSync(outFile, "utf8"));
      expect(written.runId).toBe("run-vitest-1");
      expect(written.results).toHaveLength(2);
      expect(written.uploadResult.uploaded).toBe(false);

      const uploadItems = reporter.reporter.toUploadItems();
      expect(uploadItems[0]).toMatchObject({
        example_id: "row-42",
        status: "completed",
        output: "Paris",
      });
      expect(uploadItems[0]).not.toHaveProperty("scores");
    } finally {
      if (fs.existsSync(outFile)) fs.unlinkSync(outFile);
    }
  });

  test.each([
    ["1", { filepath: "/repo/qa.spec.ts" }, { name: "" }],
    ["2", { filepath: "/repo/qa.spec.ts", name: "qa.spec.ts" }, undefined],
  ])("the tasks of Vitest %s have the names of all their suites, and tests that did not run are skipped", async (_version, file, root) => {
    const pass = { state: "pass", duration: 1 };
    const names = ["top", "a > b > deep", "a > one"];
    for (const name of names) recordExperimentResult(`qa.spec.ts::${name}`, { output: `from ${name}`, scores: { s: 1 } });
    const of = (id: string, name: string, more: object) => ({ id, name, type: "test", file, suite: root, ...more });
    const report = await createVitestExperimentReporter().onFinished([
      {
        name: "qa.spec.ts",
        type: "suite",
        file,
        tasks: [
          of("1", "top", { mode: "run", result: pass }),
          of("2", "off", { mode: "skip" }),
          of("3", "later", { mode: "todo" }),
          of("4", "skips itself", { mode: "skip", result: { state: "skip" } }),
          of("5", "a", {
            type: "suite",
            mode: "run",
            result: pass,
            tasks: [
              of("6", "one", { mode: "run", suite: { name: "a" }, result: pass }),
              of("7", "b", { type: "suite", suite: { name: "a" }, tasks: [of("8", "deep", { suite: { name: "b" }, result: pass })] }),
            ],
          }),
          of("9", "broken", {
            type: "suite",
            result: { state: "fail" },
            tasks: [of("10", "after a failed beforeAll", { mode: "run", suite: { name: "broken" } })],
          }),
        ],
      },
    ]);
    expect(report.results.map((r) => [r.name, r.status, r.output, r.provenance.suite])).toEqual([
      ["top", "passed", "from top", undefined],
      ["off", "skipped", undefined, undefined],
      ["later", "skipped", undefined, undefined],
      ["skips itself", "skipped", undefined, undefined],
      ["a > one", "passed", "from a > one", "a"],
      ["a > b > deep", "passed", "from a > b > deep", "b"],
      ["broken > after a failed beforeAll", "skipped", undefined, "broken"],
    ]);
    expect(report.results.every((r) => r.provenance.file === "/repo/qa.spec.ts")).toBe(true);
    expect(report.summary).toMatchObject({ total: 7, passed: 3, skipped: 4, failed: 0, meanScore: 1 });
  });

  test("VitestExperimentReporter supports Vitest v3 onTestCaseResult + onTestRunEnd", async () => {
    const reporter = createVitestExperimentReporter({ name: "vitest-v3" });
    reporter.onTestCaseResult({
      id: "case-1",
      name: "checks greeting",
      fullName: "greeting > checks greeting",
      module: { moduleId: "greeting.test.ts" },
      location: { line: 7 },
      meta: () => ({ inputs: { name: "Ada" }, output: "Hello Ada", scores: { quality: 0.9 } }),
      result: () => ({ state: "passed" }),
      diagnostic: () => ({ duration: 11 }),
    });
    const report = await reporter.onTestRunEnd();
    expect(report.results).toHaveLength(1);
    expect(report.results[0]!.output).toBe("Hello Ada");
    expect(report.results[0]!.scores.quality!.score).toBe(0.9);
  });

  test("JestExperimentReporter preserves identity, attachments, and supports upload", async () => {
    const uploaded: unknown[] = [];
    recordExperimentResult("math.test.ts::math adds", {
      rowId: ROW_ID,
      inputs: { a: 3, b: 4 },
      output: 7,
      scores: { accuracy: 1.0 },
    });

    const reporter = createJestExperimentReporter({
      name: "jest-math-suite",
      datasetId: "ds-math",
      upload: true,
      client: {
        experiments: {
          uploadResults: async (items, opts) => {
            uploaded.push({ items, opts });
            return { run_id: "ext-jest-1", count: items.length };
          },
        },
      },
    });

    reporter.onRunStart();
    reporter.onTestResult(
      {},
      {
        testFilePath: "math.test.ts",
        testResults: [
          {
            fullName: "math adds",
            title: "adds",
            ancestorTitles: ["math"],
            status: "passed",
            duration: 6,
            location: { line: 5 },
          },
        ],
      },
    );
    const report = await reporter.onRunComplete();
    expect(report.framework).toBe("jest");
    expect(report.results[0]!.rowId).toBe(ROW_ID);
    expect(report.results[0]!.inputs).toEqual({ a: 3, b: 4 });
    expect(report.results[0]!.output).toBe(7);
    expect(report.uploadResult).toEqual({ run_id: "ext-jest-1", count: 1 });
    expect(uploaded).toHaveLength(1);
  });

  test("a run that Vitest ends with both of its calls is finalized once, and a second run again", async () => {
    let uploads = 0;
    const reporter = createVitestExperimentReporter({
      datasetId: "ds",
      upload: true,
      client: { experiments: { uploadResults: async () => ({ run: ++uploads }) } },
    });
    const testCase = { id: "c1", name: "t", meta: () => ({ rowId: ROW_ID }), result: () => ({ state: "passed" }) };
    for (const run of [1, 2]) {
      reporter.onTestCaseResult(testCase);
      const ended = await reporter.onTestRunEnd();
      expect(await reporter.onFinished([])).toBe(ended);
      expect(uploads).toBe(run);
    }
  });

  test.each([
    ["qa.spec.ts::math > adds", "a file name"],
    ["src/qa.spec.ts::math > adds", "a relative path"],
    ["math > adds", "only the name"],
  ])("what a test in another process records under %s reaches the report", async (key) => {
    const reporter = createVitestExperimentReporter();
    // A module registry of its own stands for the other process: it shares only the environment.
    const shared = Symbol.for("futureagi.experiments.testAttachments");
    const globals = globalThis as { [shared]?: unknown };
    const own = globals[shared];
    globals[shared] = undefined;
    jest.isolateModules(() => {
      // eslint-disable-next-line @typescript-eslint/no-var-requires
      require("../experiments/reporter").recordExperimentResult(key, { output: 4, scores: { s: 1 } });
    });
    globals[shared] = own;
    const parent = { type: "suite", name: "math" };
    reporter.onTestCaseResult({ id: "x_0", name: "adds", fullName: "math > adds", parent, module: { moduleId: "/repo/src/qa.spec.ts" } });
    reporter.onTestCaseResult({ id: "x_1", name: "adds", fullName: "math > adds more", module: { moduleId: "/repo/src/qa.spec.ts" } });
    const [adds, other] = (await reporter.onTestRunEnd()).results;
    expect(adds.output).toBe(4);
    expect(adds.provenance.suite).toBe("math");
    expect(other.output).toBeUndefined();
  });

  describe("values that JSON cannot hold", () => {
    // Runs in a process of its own, as the tests of Vitest and Jest do.
    const recordElsewhere = (key: string, data: () => unknown, env = process.env) => {
      const shared = Symbol.for("futureagi.experiments.testAttachments");
      const globals = globalThis as { [shared]?: unknown };
      const own = globals[shared];
      const ownEnv = process.env;
      globals[shared] = undefined;
      process.env = env;
      try {
        jest.isolateModules(() => {
          // eslint-disable-next-line @typescript-eslint/no-var-requires
          require("../experiments/reporter").recordExperimentResult(key, data());
        });
      } finally {
        globals[shared] = own;
        process.env = ownEnv;
      }
    };
    const loop = () => {
      const value: Record<string, unknown> = { a: 1 };
      return { ...value, twice: [value, value], self: Object.assign(value, { value }) };
    };

    test("a recorded score without a result is null and not in the means, as in one process", async () => {
      const reporter = createVitestExperimentReporter();
      const scores = {
        nan: NaN, infinite: Infinity, nothing: null, inside: { score: NaN, reason: "r" }, good: 0.5,
        silent: { passed: null, reason: "the judge did not answer" }, running: { status: "running" }, skipped: "N/A",
        failed: "Failed", verdict: { passed: "Failed" }, passed: { passed: true }, unsure: { score: 0.5, passed: "N/A" },
        divided: { score: 0 / 0, passed: false, reason: "r" }, lenient: { score: NaN, passed: true }, endless: { score: Infinity, passed: "Passed" },
        word: { score: "N/A", passed: true }, both: { score: 0.5, passed: true },
      };
      recordElsewhere("t", () => ({ scores }));
      reporter.onTestCaseResult({ id: "x", name: "t" });
      const [elsewhere] = (await reporter.onTestRunEnd()).results;
      const here = new ExperimentTestReporter().record({ testId: "t", scores: scores as never });
      expect(elsewhere.scores).toEqual(here.scores);
      expect(elsewhere.scores).toEqual({
        nan: { score: null },
        infinite: { score: null },
        nothing: { score: null },
        inside: { score: null, reason: "r" },
        good: { score: 0.5 },
        silent: { score: null, reason: "the judge did not answer" },
        running: { score: null },
        skipped: { score: null },
        failed: { score: 0, passed: false },
        verdict: { score: 0, passed: false },
        passed: { score: 1, passed: true },
        unsure: { score: 0.5 },
        // A broken score is no result, whatever verdict was made from it.
        divided: { score: null, reason: "r" },
        lenient: { score: null },
        endless: { score: null },
        word: { score: null },
        both: { score: 0.5, passed: true },
      });
      const { summary } = reporter.getReport();
      expect(summary.meanScore).toBeCloseTo((0.5 + 0 + 0 + 1 + 0.5 + 0.5) / 6);
      expect(summary.perEvaluator).toMatchObject({ divided: { meanScore: null, count: 0 }, lenient: { meanScore: null, count: 0 } });
      expect(summary.perEvaluator).toMatchObject({ nothing: { meanScore: null, count: 0 }, failed: { meanScore: 0, count: 1 } });
    });

    test("a test without a result counts neither as passed nor as failed", async () => {
      const vitest = createVitestExperimentReporter();
      const states = ["passed", "pass", "Failed", "fail", undefined, "run", "running", "queued", "pending", "skipped"];
      states.forEach((state, i) => vitest.onTestCaseResult({ id: `t${i}`, name: `t${i}`, result: () => ({ state }) }));
      vitest.onTestCaseResult({ id: "none", name: "none" });
      expect((await vitest.onTestRunEnd()).summary).toMatchObject({ total: 11, passed: 2, failed: 2, skipped: 7, errorRate: 2 / 11 });

      const reporter = new ExperimentTestReporter();
      const statusOf = (status: unknown) => reporter.record({ testId: "t", status: status as never }).status;
      expect(["Passed", "N/A", "running", null, "Failed", "error", "broken"].map(statusOf)).toEqual([
        "passed", "skipped", "skipped", "skipped", "failed", "error", "failed",
      ]);
      // Without a status the test was recorded because it ran.
      expect(statusOf(undefined)).toBe("passed");

      const jestReporter = createJestExperimentReporter({});
      jestReporter.onTestResult({}, { testFilePath: "a.test.ts", testResults: [{ fullName: "a", title: "a", status: undefined as never }] });
      expect((await jestReporter.onRunComplete()).summary).toMatchObject({ passed: 0, failed: 0, skipped: 1 });
    });

    test("BigInt and circular values are written as text", async () => {
      const reporter = createVitestExperimentReporter();
      recordElsewhere("t", () => ({ output: { big: BigInt(10),...loop() } }));
      reporter.onTestCaseResult({ id: "x", name: "t" });
      const [record] = (await reporter.onTestRunEnd()).results;
      const inner = { a: 1, value: "[Circular]" };
      expect(record.output).toEqual({ big: "10", a: 1, twice: [inner, inner], self: inner });

      const outputFile = path.join(os.tmpdir(), `fi-rep-${Date.now()}-${Math.random()}.json`);
      try {
        const local = new ExperimentTestReporter({ outputFile });
        local.record({ testId: "t", output: { big: BigInt(10),...loop() } });
        await local.finalize();
        expect(JSON.parse(fs.readFileSync(outputFile, "utf8")).results[0].output).toEqual(record.output);
      } finally {
        fs.rmSync(outputFile, { force: true });
      }
    });

    test("what cannot be handed over is a warning, not an error in the test", () => {
      createVitestExperimentReporter();
      const warn = jest.spyOn(console, "warn").mockImplementation(() => {});
      try {
        const gone = { ...process.env, FI_EXPERIMENT_ATTACHMENTS_DIR: path.join(os.tmpdir(), "fi-no-such-folder", "x") };
        recordElsewhere("t", () => ({ output: 1 }), gone);
        expect(warn).toHaveBeenCalledTimes(1);
        const refuses = { toJSON: () => { throw new Error("no JSON"); } };
        recordElsewhere("t", () => ({ output: refuses }));
        expect(warn).toHaveBeenLastCalledWith(expect.stringContaining("no JSON"));
      } finally {
        warn.mockRestore();
      }
    });
  });

  test("a name that contains :: is found as a name", () => {
    recordExperimentResult("colon A::b", { output: 7 });
    recordExperimentResult("qa.spec.ts::colon C::d", { output: 8 });
    const reporter = createVitestExperimentReporter();
    for (const name of ["colon A::b", "colon C::d"]) {
      reporter.onTestCaseResult({ id: name.slice(0, 7), name, module: { moduleId: "/repo/qa.spec.ts" } });
    }
    expect(reporter.getReport().results.map((result) => result.output)).toEqual([7, 8]);
  });

  test("an upload refuses tests without a row UUID before any request, and the report file stays", async () => {
    const outputFile = path.join(os.tmpdir(), `fi-rep-${Date.now()}-${Math.random()}.json`);
    const uploadResults = jest.fn(async (_items: ReadonlyArray<Record<string, unknown>>) => ({}));
    const reporter = new ExperimentTestReporter({ outputFile, upload: true, datasetId: "ds", client: { experiments: { uploadResults } } });
    try {
      reporter.record({ testId: "has row", rowId: ROW_ID });
      reporter.record({ testId: "skipped", status: "skipped" });
      reporter.record({ testId: "no row" });
      await expect(reporter.finalize()).rejects.toThrow("1 of 3 tests have no platform row UUID (first: no row)");
      expect(uploadResults).not.toHaveBeenCalled();
      expect(JSON.parse(fs.readFileSync(outputFile, "utf8")).results).toHaveLength(3);

      reporter.record({ testId: "no row", rowId: ROW_ID.replace(/1/g, "2") });
      await reporter.finalize();
      expect(uploadResults.mock.calls[0][0].map((item) => item.metadata)).toEqual([
        expect.objectContaining({ test_id: "has row" }),
        expect.objectContaining({ test_id: "no row" }),
      ]);
    } finally {
      fs.rmSync(outputFile, { force: true });
    }
  });

  test("ExperimentTestReporter validates non-empty testId", () => {
    const rep = new ExperimentTestReporter();
    expect(() => rep.record({ testId: "   " })).toThrow(/non-empty testId/i);
    expect(() => recordExperimentResult(" ", {})).toThrow(/non-empty testId/i);
  });
});
