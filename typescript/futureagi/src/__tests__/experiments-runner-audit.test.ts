import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { runExperiment, type LocalExperimentResult, type RunExperimentParams } from "../index";
import { Datasets } from "../platform/resources/datasets";
import { Experiments } from "../platform/resources/experiments";

const ROW_1 = "00000000-0000-4000-8000-000000000001";
const ROW_2 = "00000000-0000-4000-8000-000000000002";
const DATASET_ID = "00000000-0000-4000-8000-0000000000d1";

type UploadItems = ReadonlyArray<Record<string, unknown>>;

function recordingClient() {
  const uploads: UploadItems[] = [];
  const client = {
    experiments: {
      uploadResults: async (items: UploadItems) => {
        uploads.push(items);
        return { run_id: "run-1" };
      },
    },
  };
  return { uploads, client };
}

describe("runExperiment rows and gates", () => {
  test("an evaluator that throws keeps the output and the other scores", async () => {
    const { uploads, client } = recordingClient();
    const params: RunExperimentParams<string> = {
      dataset: [{ row_id: ROW_1 }],
      datasetId: DATASET_ID,
      task: () => "answer",
      evaluators: {
        broken: () => {
          throw new Error("judge is down");
        },
        exact: ({ output }) => output === "answer",
      },
      upload: true,
      client,
    };
    const res: LocalExperimentResult<string> = await runExperiment(params);

    const row = res.rows[0]!;
    expect(row.output).toBe("answer");
    expect(row.error).toBeUndefined();
    expect(row.scores).toEqual({ exact: { score: 1, passed: true } });
    expect(row.evaluatorErrors).toEqual({ broken: "judge is down" });
    expect(res.summary).toMatchObject({
      succeededRows: 1,
      failedRows: 0,
      errorRate: 0,
      evaluatorErrorRows: 1,
      meanScore: 1,
      passed: false,
    });
    expect(uploads[0]![0]).toMatchObject({ row_id: ROW_1, output: "answer" });
    expect(uploads[0]![0]!.error).toBeUndefined();
    expect((await runExperiment({ ...params, maxErrorRate: 1 })).summary.passed).toBe(true);
  });

  test.each([
    ["NaN", NaN],
    ["text", "0.2"],
    ["N/A", "N/A"],
    ["running", "running"],
    ["null", null],
    ["an object without a score", { reason: "the judge did not answer" }],
    ["an object without a verdict", { passed: null }],
    ["a verdict that is none", { passed: "N/A" }],
    ["a score that is none, with a verdict", { score: NaN, passed: true }],
    ["nothing", undefined],
  ])("an evaluator that returns %s is an evaluator error, not a row left out of the mean", async (_name, result) => {
    const params: RunExperimentParams<number> = {
      dataset: [{}, {}],
      task: (_row, index) => index,
      evaluators: { judge: ({ index }) => (index === 0 ? 1 : (result as number)) },
      failUnder: 0.9,
    };
    const res = await runExperiment(params);
    expect(res.summary).toMatchObject({ evaluatorErrorRows: 1, meanScore: 1, passed: false });
    expect(res.rows[1]!.evaluatorErrors!.judge).toContain("no finite score");
  });

  test.each<[unknown, unknown]>([
    ["Passed", { score: 1, passed: true }],
    [" pass ", { score: 1, passed: true }],
    ["Failed", { score: 0, passed: false }],
    ["FAIL", { score: 0, passed: false }],
    [{ passed: "Failed", reason: "r" }, { score: 0, passed: false, reason: "r" }],
    [{ passed: true }, { score: 1, passed: true }],
    [{ score: 0.7, passed: "Passed" }, { score: 0.7, passed: true }],
    [{ score: 0.7, passed: "running" }, { score: 0.7 }],
    [{ score: "Failed" }, { score: 0, passed: false }],
  ])("the words of the platform are a verdict: %j", async (result, score) => {
    const res = await runExperiment({ dataset: [{}], task: () => 1, evaluators: { judge: () => result as number }, failUnder: 0.5 });
    expect(JSON.parse(JSON.stringify(res.rows[0]!.scores.judge))).toEqual(score);
    expect(res.summary).toMatchObject({ evaluatorErrorRows: 0, passed: (score as { score: number }).score >= 0.5 });
  });

  test.each(["concurrency", "failUnder", "maxErrorRate"])("%s that is not a number is refused before any task", async (name) => {
    const task = jest.fn();
    for (const value of [Number("x"), "x", "", " "]) {
      await expect(runExperiment({ dataset: [{}], task, [name]: value })).rejects.toThrow(`\`${name}\` must be a number`);
    }
    expect(task).not.toHaveBeenCalled();
  });

  test("a gate that is given as text works as a number", async () => {
    const params = { dataset: [{}], task: () => 1, evaluators: { judge: () => 0.5 }, concurrency: "2" as any };
    expect((await runExperiment({ ...params, failUnder: "0.4" as any })).summary.passed).toBe(true);
    expect((await runExperiment({ ...params, failUnder: "0.6" as any })).summary.passed).toBe(false);
  });

  test.each([
    ["rows.json", JSON.stringify({ rows: [{ q: 1 }, { q: 2 }] }, null, 2)],
    ["list.json", JSON.stringify([{ q: 1 }, { q: 2 }], null, 2)],
    ["lines.txt", '{"q":1}\n{"q":2}\n'],
    ["lines.jsonl", '{"q":1}\r\n{"q":2}\r\n'],
  ])("reads the rows of %s", async (name, text) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "fi-rows-"));
    try {
      fs.writeFileSync(path.join(dir, name), text);
      const res = await runExperiment({ dataset: path.join(dir, name), task: (row) => row.q });
      expect(res.rows.map((row) => row.output)).toEqual([1, 2]);
    } finally {
      fs.rmSync(dir, { recursive: true });
    }
  });

  test("failUnder does not hide failed rows", async () => {
    const params = {
      dataset: [{ ok: true }, { ok: false }],
      task: (row: Record<string, unknown>) => {
        if (!row.ok) throw new Error("boom");
        return "good";
      },
      evaluators: { exact: () => 1 },
      failUnder: 0.9,
    };
    expect((await runExperiment(params)).summary).toMatchObject({ failedRows: 1, meanScore: 1, passed: false });
    expect((await runExperiment({ ...params, maxErrorRate: 0.5 })).summary.passed).toBe(true);
    expect((await runExperiment({ ...params, maxErrorRate: 0.4 })).summary.passed).toBe(false);
  });

  const circular: Record<string, unknown> = {};
  circular.self = circular;
  test.each<[unknown, string]>([
    [{ output: null, error: "model is down" }, "model is down"],
    [{ error: new Error("timed out") }, "Error: timed out"],
    [{ error: new Error() }, "Error"],
    [{ error: { code: 7 } }, '{"code":7}'],
    [{ error: true }, "true"],
    [{ error: circular }, "[object Object]"],
    [{ status: 500, error: "server" }, "server"],
    [{ status: "failed", error: "no answer" }, "no answer"],
    [{ status: " Failed ", output: null }, 'The task returned the status " Failed ".'],
    [{ status: "timeout", output: "half" }, 'The task returned the status "timeout".'],
    [{ status: "running", output: undefined }, 'The task returned the status "running".'],
  ])("a task that returns %p has failed", async (returned, error) => {
    const { uploads, client } = recordingClient();
    const judge = jest.fn(() => 1);
    const params = { dataset: [{ row_id: ROW_1 }, { row_id: ROW_2 }], datasetId: DATASET_ID, evaluators: { judge }, upload: true, client };
    const { rows, summary } = await runExperiment({ ...params, task: (_row, i) => (i === 0 ? returned : "answer"), maxErrorRate: 0 });
    expect(rows[0]).toMatchObject({ error, scores: {} });
    expect(rows[0]!.output).toBe(returned);
    expect(summary).toMatchObject({ failedRows: 1, succeededRows: 1, errorRate: 0.5, meanScore: 1, passed: false });
    expect(judge).toHaveBeenCalledTimes(1);
    expect(uploads[0]![0]).toMatchObject({ row_id: ROW_1, error });
    expect(uploads[0]![1]!.error).toBeUndefined();
  });

  test.each<[unknown]>([
    [{ output: "x", error: null }],
    [{ output: "x", error: undefined }],
    [{ output: "x", error: "" }],
    [{ output: "x", error: false }],
    [{ status: "completed", error: "a warning" }],
    [{ status: 200 }],
    [{ status: "refunded" }],
    [{ status: "skipped", output: "x" }],
    [{ status: "pending", orderId: 5 }],
    [{ status: "cancelled" }],
    [{ status: "failed", reason: "card declined", error: null }],
    [["error"]],
    ["error"],
    [null],
  ])("a task that returns %p has an answer", async (returned) => {
    const { rows, summary } = await runExperiment({ dataset: [{}], task: () => returned, evaluators: { judge: () => 1 }, maxErrorRate: 0 });
    expect(rows[0]!.error).toBeUndefined();
    expect(rows[0]!.output).toBe(returned);
    expect(summary).toMatchObject({ failedRows: 0, meanScore: 1, passed: true });
  });

  // The same table as python/tests/test_experiments_run_local.py. A tag stands for what JSON cannot hold.
  type Case = { returned: unknown; is: "answer" | "failed" | "skipped"; typescript?: "answer"; error?: string };
  const { cases } = JSON.parse(
    fs.readFileSync(path.join(__dirname, "../../../../python/tests/fixtures/returned_answers.json"), "utf8"),
  ) as { cases: Case[] };
  const untag = (value: unknown): unknown => {
    if (typeof value !== "object" || value === null || Array.isArray(value)) return value;
    const { $error, $value } = value as { $error?: [string, string]; $value?: string };
    if ($error) return Object.assign(new Error($error[1]), { name: $error[0] });
    if ($value) return $value === "NaN" ? NaN : undefined;
    return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, untag(item)]));
  };

  test.each(cases.map((item) => [JSON.stringify(item.returned), item] as const))("reads what a task returned: %s", async (_name, item) => {
    const { uploads, client } = recordingClient();
    const returned = untag(item.returned);
    const judge = jest.fn(() => 1);
    const { rows } = await runExperiment({
      dataset: [{ row_id: ROW_1 }], datasetId: DATASET_ID, client, upload: true, task: () => returned, evaluators: { judge },
    });
    const isAnswer = (item.typescript ?? item.is) === "answer";
    expect(rows[0]!.error).toBe(isAnswer ? undefined : item.error);
    expect(rows[0]!.output).toBe(returned instanceof Error ? undefined : returned);
    expect(judge).toHaveBeenCalledTimes(isAnswer ? 1 : 0);
    expect(uploads[0]![0]!.error).toBe(isAnswer ? undefined : item.error);
  });

  test("a method called error is no error, and a getter that throws fails only its row", async () => {
    class Reply {
      error() {
        return "none";
      }
    }
    class Broken {
      get status(): string {
        throw new Error("no status yet");
      }
    }
    const returned = [new Reply(), new Broken(), "x"];
    const { rows, summary } = await runExperiment({ dataset: [{}, {}, {}], task: (_row, i) => returned[i], evaluators: { judge: () => 1 } });
    expect(rows.map((row) => row.error)).toEqual([undefined, "no status yet", undefined]);
    expect("output" in rows[1]!).toBe(false);
    expect(summary).toMatchObject({ failedRows: 1, succeededRows: 2 });
  });

  test("without a gate, a run whose rows all have a result has neither passed nor failed", async () => {
    const run = (params: Partial<RunExperimentParams<string>>) =>
      runExperiment({ dataset: [{}, {}], task: () => "answer", ...params } as RunExperimentParams<string>);
    const isBad = { judge: () => "Failed" as const };
    const isGood = { judge: () => "Passed" as const };
    const breaks = () => {
      throw new Error("down");
    };
    const failed = await run({ evaluators: isBad });
    expect(failed.rows.map((row) => row.scores.judge!.passed)).toEqual([false, false]);
    expect(failed.summary).toMatchObject({ meanScore: 0, evaluatorErrorRows: 0, passed: null });
    expect((await run({ evaluators: isGood })).summary.passed).toBeNull();
    expect((await run({})).summary.passed).toBeNull();
    expect((await run({ evaluators: isGood, failUnder: undefined, maxErrorRate: undefined })).summary.passed).toBeNull();
    // With a gate, and when something broke, there is an answer.
    expect((await run({ evaluators: isBad, failUnder: 0.5 })).summary.passed).toBe(false);
    expect((await run({ evaluators: isGood, failUnder: 0.5 })).summary.passed).toBe(true);
    expect((await run({ evaluators: isGood, maxErrorRate: 0 })).summary.passed).toBe(true);
    expect((await run({ evaluators: { judge: breaks } })).summary.passed).toBe(false);
    expect((await run({ task: breaks })).summary.passed).toBe(false);
  });

  test.each([
    ["no id", [{ row_id: ROW_1 }, { q: "a" }], "row 2: no row_id"],
    ["text id", [{ id: "ex-1" }], 'row 1: "ex-1"'],
  ])("upload refuses rows without a platform UUID before running (%s)", async (_name, dataset, named) => {
    const { uploads, client } = recordingClient();
    const task = jest.fn(() => "x");
    const params = { dataset, datasetId: DATASET_ID, task, upload: true, client };

    await expect(runExperiment(params)).rejects.toThrow(named);
    expect(task).not.toHaveBeenCalled();
    expect(uploads).toHaveLength(0);

    await expect(runExperiment({ ...params, dryRun: true })).resolves.toBeDefined();
  });

  test.each([
    ["datasetId", "not-a-uuid"],
    ["datasetId", "   "],
    ["datasetId", DATASET_ID.replace(/-/g, "")],
    ["datasetVersionId", "ver-1"],
  ])("a malformed %s (%j) is refused before any task or request", async (name, value) => {
    const { uploads, client } = recordingClient();
    const getExamples = jest.fn(async () => ({ examples: [], total: 0, has_more: false }));
    const task = jest.fn(() => "x");
    const params = { datasetId: DATASET_ID, [name]: value, task, client: { ...client, datasets: { getExamples } } };
    const refusal = `\`${name}\` must be a platform UUID`;

    // Platform rows, local rows with an upload, and a preview.
    await expect(runExperiment({ ...params, upload: true })).rejects.toThrow(refusal);
    await expect(runExperiment({ ...params, dataset: [{ row_id: ROW_1 }], upload: true })).rejects.toThrow(refusal);
    await expect(runExperiment({ ...params, dataset: [{ q: "a" }], dryRun: true })).rejects.toThrow(refusal);
    expect(getExamples).not.toHaveBeenCalled();
    expect(task).not.toHaveBeenCalled();
    expect(uploads).toHaveLength(0);
  });

  test("a datasetId in upper case with spaces around it is sent as the server takes it", async () => {
    const getExamples = jest.fn(async () => ({ examples: [{ row_id: ROW_1, values: {} }], total: 1, has_more: false }));
    await runExperiment({ datasetId: ` ${DATASET_ID.toUpperCase()} `, task: () => "x", client: { datasets: { getExamples } } });
    expect(getExamples).toHaveBeenCalledWith(DATASET_ID);
  });

  test("uploads each row's latency", async () => {
    const { uploads, client } = recordingClient();
    const res = await runExperiment({
      dataset: [{ row_id: ROW_1 }, { row_id: ROW_2 }],
      datasetId: DATASET_ID,
      task: () => "x",
      upload: true,
      client,
    });
    expect(uploads[0]!.map((item) => item.latency_ms)).toEqual(res.rows.map((row) => row.latencyMs));
    expect(typeof uploads[0]![0]!.latency_ms).toBe("number");
  });
});

describe("dataset table reads", () => {
  const columns = [{ id: "c1", name: "prompt" }, { id: "c2", name: "answer" }];

  test("getExamples reads metadata.total_rows", async () => {
    const transport = {
      raw: async () => ({
        result: {
          column_config: columns,
          table: [{ row_id: ROW_1, c1: { cell_value: "hi" } }],
          metadata: { total_rows: 7, total_pages: 7 },
        },
      }),
    };
    const res = await new Datasets(transport as never).getExamples("ds-1", { limit: 1, pageSize: 1 });
    expect(res.total).toBe(7);
    expect(res.has_more).toBe(true);
  });

  test.each([
    ["flat", { c1: { cell_value: "hi" }, c2: { cell_value: null } }],
    ["flat, undefined", { c1: { cell_value: "hi" }, c2: { cell_value: undefined } }],
    ["keyed", { cells: { c1: { cell_value: "hi" }, c2: { cell_value: null } } }],
  ])("an empty cell stays null in examples and live snapshots (%s)", async (_name, cells) => {
    const bodies: Array<Record<string, unknown>> = [];
    const transport = {
      raw: async (method: string, path: string, args?: { body?: Record<string, unknown> }) => {
        if (method === "GET") {
          return {
            result: {
              column_config: columns,
              table: [{ row_id: ROW_1, ...cells }],
              metadata: { has_more: false },
            },
          };
        }
        bodies.push(args!.body!);
        if (path === "/model-hub/experiment-runs/" && !args!.body!.dataset_version_id) {
          throw Object.assign(new Error("dataset_version_id is required"), { status: 400 });
        }
        return { result: { id: "11111111-1111-4111-8111-111111111111" } };
      },
    };
    const values = { prompt: "hi", answer: null };

    const res = await new Datasets(transport as never).getExamples("ds-1");
    expect(res.examples).toStrictEqual([{ row_id: ROW_1, values }]);

    await new Experiments(transport as never).uploadResults([{ row_id: ROW_1, output: "x" }], { datasetId: "ds-1" });
    const snapshot = bodies.find((body) => Array.isArray(body.items) && "input" in (body.items[0] as object))!;
    expect(snapshot.items).toStrictEqual([{ input: { values }, legacy_row_id: ROW_1 }]);
  });
});
