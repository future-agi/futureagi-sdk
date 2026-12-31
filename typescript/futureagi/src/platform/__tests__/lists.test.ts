// A list argument given as one value (no backend): it is sent as a list of one, or refused.

import { runExperiment } from "../../experiments";
import { asList, oneList } from "../../utils/lists";
import { Client } from "../client";

const U = "11111111-1111-4111-8111-111111111111";
const V = "22222222-2222-4222-8222-222222222222";
const source = { promptId: U, promptVersion: U, name: "p", model: "m" };
const metric = { templateId: V, name: "e" };
const message = { role: "user", content: "hi" };

/** What `call` sends. */
async function sent(call: (client: Client, value: any) => Promise<unknown>, value: unknown): Promise<string[]> {
  const requests: string[] = [];
  const fetch = async (url: string, init: RequestInit) => {
    if (init.method !== "GET") requests.push(`${init.method} ${url} ${init.body}`);
    return new Response(JSON.stringify({ status: true, result: { id: U, run_id: U, experiment_id: U } }), { status: 200 });
  };
  await call(new Client({ apiKey: "k", secretKey: "s", baseUrl: "https://backend.test", fetch, maxRetries: 0 }), value);
  return requests;
}

const run = (c: Client, given: object) => c.experiments.run({ name: "n", datasetId: U, sources: [source], evaluations: [metric], ...given });
const traceRun = (c: Client, given: object) => c.experiments.createTraceRun(U, { datasetVersionId: U, ...given });
const upload = (c: Client, given: object) => c.experiments.uploadResults([{ example_id: V }], { runId: U, datasetVersionId: U, ...given });

describe("one value for a list argument is a list of one", () => {
  test.each<[string, (c: Client, x: any) => Promise<unknown>, unknown]>([
    ["experiments.run sources", (c, x) => run(c, { sources: x }), source],
    ["experiments.run evaluations", (c, x) => run(c, { evaluations: x }), metric],
    ["experiments.run rowIds", (c, x) => run(c, { rowIds: x }), V],
    ["experiments.run splitIds", (c, x) => run(c, { splitIds: x }), V],
    ["messages of a source", (c, x) => run(c, { experimentType: "tts", sources: [{ messages: x, model: "m" }] }), message],
    ["dataColumns of a source", (c, x) => run(c, { sources: [{ cardUrl: "https://a.test", dataColumns: x }] }), "answer"],
    ["experiments.delete", (c, x) => c.experiments.delete(x), V],
    ["experiments.rerun experimentIds", (c, x) => c.experiments.rerun(U, { experimentIds: x }), V],
    ["experiments.rerunCells sourceIds", (c, x) => c.experiments.rerunCells(U, { sourceIds: x }), V],
    ["experiments.rerunCells cells", (c, x) => c.experiments.rerunCells(U, { cells: x }), { column_id: U, row_id: V }],
    ["experiments.rerunCells rows of a column", (c, x) => c.experiments.rerunCells(U, { cells: { [U]: x } }), V],
    ["experiments.rerunCells userEvalMetricIds", (c, x) => c.experiments.rerunCells(U, { userEvalMetricIds: x }), V],
    ["experiments.compare evalTemplateIds", (c, x) => c.experiments.compare(U, { evalTemplateIds: x }), V],
    ["experiments.runEvaluations", (c, x) => c.experiments.runEvaluations(U, x), V],
    ["experiments.runEvaluations evalTemplateIds", (c, x) => c.experiments.runEvaluations(U, { evalTemplateIds: x }), V],
    ["experiments.runEvaluations evaluationIds", (c, x) => c.experiments.runEvaluations(U, { evaluationIds: x }), V],
    ["experiments.createTraceRun filters", (c, x) => traceRun(c, { filters: x }), { column_id: V }],
    ["experiments.createTraceRun evaluatorMetricIds", (c, x) => traceRun(c, { evaluatorMetricIds: x }), V],
    ["experiments.createTraceRun evaluations", (c, x) => traceRun(c, { evaluations: x }), metric],
    ["experiments.createTraceRun evaluations (id)", (c, x) => traceRun(c, { evaluations: x }), V],
    ["experiments.quickTest sources", (c, x) => c.experiments.quickTest(U, { sources: x }), source],
    ["experiments.carryOverPreview sources", (c, x) => c.experiments.carryOverPreview({ carryOverFromExperimentId: U, datasetId: U, sources: x }), source],
    ["experiments.carryOverPreview evaluations", (c, x) => c.experiments.carryOverPreview({ carryOverFromExperimentId: U, datasetId: U, sources: [source], evaluations: x }), metric],
    ["experiments.addVariant sources", (c, x) => c.experiments.addVariant(U, { sources: x }), source],
    ["experiments.addVariant evaluations", (c, x) => c.experiments.addVariant(U, { sources: [source], evaluations: x }), metric],
    ["experiments.createRun changes", (c, x) => c.experiments.createRun(U, { changes: x }), { axis: "model", field: "id", value: V }],
    ["experiments.createRun sources", (c, x) => c.experiments.createRun(U, { sources: x }), { ...source, model: V }],
    ["experiments.setSchedule notificationEmails", (c, x) => c.experiments.setSchedule(U, { frequency: "daily", notificationEmails: x }), "a@b.test"],
    ["experiments.evaluateExternalRun itemIds", (c, x) => c.experiments.evaluateExternalRun(U, { evaluatorMetricId: U, evalRunId: U, itemIds: x, mapping: { output: "output" } }), V],
    ["experiments.uploadResults items", (c, x) => c.experiments.uploadResults(x, { runId: U }), { example_id: V }],
    ["experiments.uploadResults expectedItems", (c, x) => upload(c, { expectedItems: x }), { example_id: "planned" }],
    ["experiments.uploadResults evaluatorMetricIds", (c, x) => upload(c, { evaluatorMetricIds: x }), "metric"],
    ["experiments.startReview exampleIds", (c, x) => c.experiments.startReview(U, { name: "n", exampleIds: x }), V],
    ["experiments.startReview rowIds", (c, x) => c.experiments.startReview(U, { name: "n", rowIds: x }), V],
    ["experiments.startReview labelIds", (c, x) => c.experiments.startReview(U, { name: "n", labelIds: x }), V],
    ["datasets.runClassifyColumn labels", (c, x) => c.datasets.runClassifyColumn(U, { columnId: U, labels: x }), "spam"],
    ["datasets.runConditionalColumn conditions", (c, x) => c.datasets.runConditionalColumn(U, { newColumnName: "n", conditions: x }), { if: "a" }],
    ["datasets.runConditionalColumn config", (c, x) => c.datasets.runConditionalColumn(U, { newColumnName: "n", config: x }), { if: "a" }],
    ["datasets.runExtractEntities entities", (c, x) => c.datasets.runExtractEntities(U, { columnId: U, entities: x }), "person"],
    ["datasets.runPrompt messages", (c, x) => c.datasets.runPrompt(U, { name: "n", model: "m", messages: x }), message],
    ["datasets.runPromptForRows runPromptIds", (c, x) => c.datasets.runPromptForRows(U, { runPromptIds: x, rowIds: [U] }), V],
    ["datasets.runPromptForRows rowIds", (c, x) => c.datasets.runPromptForRows(U, { runPromptIds: [U], rowIds: x }), V],
    ["datasets.evaluateRows userEvalMetricIds", (c, x) => c.datasets.evaluateRows(U, { userEvalMetricIds: x, rowIds: [U] }), V],
    ["datasets.evaluateRows evalIds", (c, x) => c.datasets.evaluateRows(U, { evalIds: x, rowIds: [U] }), V],
    ["datasets.evaluateRows rowIds", (c, x) => c.datasets.evaluateRows(U, { evalIds: [U], rowIds: x }), V],
    ["datasets.startEvals userEvalIds", (c, x) => c.datasets.startEvals(U, { userEvalIds: x }), V],
    ["datasets.startEvals evalIds", (c, x) => c.datasets.startEvals(U, { evalIds: x }), V],
    ["datasets.runOptimization messages", (c, x) => c.datasets.runOptimization(U, { messages: x }), message],
    ["datasets.runOptimization userEvalTemplateIds", (c, x) => c.datasets.runOptimization(U, { userEvalTemplateIds: x }), V],
    ["datasets.runOptimization evalIds", (c, x) => c.datasets.runOptimization(U, { optimizerAlgorithm: "a", columnId: U, evalIds: x }), V],
    ["datasets.runExpressionColumn reads", (c, x) => c.datasets.runExpressionColumn(U, { name: "n", expr: "e", reads: x }), "question"],
    ["datasets.compare datasetIds", (c, x) => c.datasets.compare(U, { baseColumnName: "b", datasetIds: x }), V],
    ["datasets.compare commonColumnNames", (c, x) => c.datasets.compare(U, { baseColumnName: "b", datasetIds: [U], commonColumnNames: x }), "question"],
    ["datasets.runAgentGraph rowIds", (c, x) => c.datasets.runAgentGraph(U, { rowIds: x }), V],
    ["datasets.scoreRunRemote rowIds", (c, x) => c.datasets.scoreRunRemote(U, { runId: U, rowIds: x }), V],
    ["spans.ingest", (c, x) => c.spans.ingest(x), { name: "root" }],
  ])("%s", async (_name, call, value) => {
    const list = await sent(call, [value]);
    expect(await sent(call, value)).toEqual(list);
    expect(await sent(call, new Set([value]))).toEqual(list);
    const text = typeof value === "string" ? value : Object.values(value as object).at(-1);
    expect(list.join()).toContain(text);
  });
});

describe("a list that cannot be sent is refused", () => {
  test.each<[string, (c: Client) => Promise<unknown>, RegExp]>([
    ["two names for one list", (c) => c.experiments.runEvaluations(U, { evalTemplateIds: [U], evaluationIds: [V] }), /only one of evalTemplateIds and evaluationIds/],
    ["an id and a list of ids", (c) => c.datasets.evaluateRows(U, { evalIds: [U], evalId: V, rowIds: [V] }), /only one of evalIds and evalId/],
    ["ids and evaluations", (c) => traceRun(c, { evaluatorMetricIds: [U], evaluations: [V] }), /only one of evaluatorMetricIds and evaluations/],
    ["an evaluation without an id", (c) => traceRun(c, { evaluations: [{ name: "e" }] }), /needs the id of a saved evaluator/],
    ["more than one source, quickTest", (c) => c.experiments.quickTest(U, { sources: [source, source] }), /takes one source, not 2/],
    ["config and sources, quickTest", (c) => c.experiments.quickTest(U, { config: { kind: "prompt" }, sources: [source] }), /config or sources/],
    ["evaluations, quickTest", (c) => c.experiments.quickTest(U, { sources: [source], evaluations: [metric] }), /cannot send 'evaluations'/],
    ["more than one source, createRun", (c) => c.experiments.createRun(U, { sources: [source, source] }), /takes one source, not 2/],
    ["changes and sources, createRun", (c) => c.experiments.createRun(U, { changes: [], sources: [source] }), /changes or sources/],
    ["compareExperimentIds", (c) => c.experiments.compare(U, { compareExperimentIds: [V] }), /cannot send 'compareExperimentIds'/],
    ["reviewer ids", (c) => c.experiments.startReview(U, { name: "n", reviewer_ids: [V] }), /cannot send reviewer ids/],
    ["cells as text", (c) => c.experiments.rerunCells(U, { cells: V as any }), /cells must be/],
    ["entities and an instruction", (c) => c.datasets.runExtractEntities(U, { columnId: U, instruction: "i", entities: ["person"] }), /instruction or entities/],
    ["messages for an optimizer", (c) => c.datasets.runOptimization(U, { optimizerAlgorithm: "a", columnId: U, messages: [message] }), /messages cannot be sent/],
  ])("%s", async (_name, call, reason) => {
    await expect(sent(call, undefined)).rejects.toThrow(reason);
  });
});

test("spans.ingest takes an empty text as an empty batch", async () => {
  const ingest = (c: Client, x: any) => c.spans.ingest(x);
  expect(await sent(ingest, "")).toEqual(await sent(ingest, []));
});

describe("runExperiment", () => {
  const row = { question: "q", length: 3 };
  const evaluator = { name: "fails", evaluate: () => false };

  test.each<[string, any]>([["one row", row], ["a list", [row]], ["a Set", new Set([row])]])("runs %s", async (_name, dataset) => {
    const { rows, summary } = await runExperiment({ dataset, task: (given) => given.question });
    expect(rows.map((r) => [r.input, r.output])).toEqual([[row, "q"]]);
    expect(summary).toMatchObject({ totalRows: 1, succeededRows: 1, passed: null });
  });

  test.each<[string, any]>([["one evaluator", evaluator], ["a list", [evaluator]], ["a Set", new Set([evaluator])], ["functions by name", { fails: evaluator.evaluate }]])(
    "uses %s",
    async (_name, evaluators) => {
      const { summary } = await runExperiment({ dataset: [row], task: () => "a", evaluators, failUnder: 1 });
      expect(summary).toMatchObject({ meanScore: 0, evaluatorErrorRows: 0, passed: false });
    },
  );

  test("without a row is an error, not a pass", async () => {
    await expect(runExperiment({ dataset: [], task: () => "a" })).rejects.toThrow("the dataset has no rows");
  });
});

test("asList and oneList", () => {
  expect([asList("ab"), asList(["ab"]), asList(new Set(["ab"])), asList([])]).toEqual([["ab"], ["ab"], ["ab"], []]);
  expect(() => asList(undefined)).toThrow("A list is needed, not undefined.");
  expect(() => asList(null)).toThrow("A list is needed, not null.");
  expect(oneList({ a: undefined, b: null })).toBeUndefined();
  expect(oneList({ a: undefined, b: "x" })).toEqual(["x"]);
});
