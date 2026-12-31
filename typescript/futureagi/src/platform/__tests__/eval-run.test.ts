import { expect, test } from "@jest/globals";
import { Client } from "../client";

const dataset = "11111111-1111-1111-1111-111111111111";
const attached = {
  id: "attached", name: "quality", template_id: "t", column_id: "q", status: "Completed",
  run_config: { pass_threshold: 0.5 }, // synthetic default, not a user override
};
const page = { metadata: { total_rows: 1, is_exact: true }, table: [{ row_id: "r", q: { cell_value: "0.8" } }] };

function fixture(responses: unknown[]) {
  const calls: Array<{ url: URL; body: unknown }> = [];
  const client = new Client({
    apiKey: "k", secretKey: "s", baseUrl: "https://backend.test", maxRetries: 0,
    fetch: async (url, init) => {
      calls.push({ url: new URL(url), body: init.body ? JSON.parse(String(init.body)) : null });
      const result = responses.length > 1 ? responses.shift() : responses[0];
      return new Response(JSON.stringify({ status: true, result }), {
        headers: { "content-type": "application/json" },
      });
    },
  });
  return { client, calls };
}

test("combine an existing binding with a new one, then score a complete cursor snapshot", async () => {
  const metric = { ...attached, name: "groundedness", id: "g", template_id: "gt", column_id: "g-col" };
  const first = { row_id: "a", q: { cell_value: "{'score': 0.8, 'choice': 'correct'}" }, "g-col": { cell_value: "Passed" } };
  const last = { row_id: "b", q: { cell_value: "0.7" }, "g-col": { cell_value: 1, status: "error" } };
  const { client, calls } = fixture([
    { datasets: [{ id: dataset, name: "cases" }], total_pages: 1 },
    { evals: [attached] },
    { id: "t", pass_threshold: 0.8 },
    { items: [{ id: "gt", name: "groundedness" }] },
    { id: "gt", required_keys: ["output", "input", "context"], config: { optional_keys: ["input"] } },
    { column_config: [{ name: "output", id: "o" }, { name: "context", id: "c" }] },
    "success",
    { evals: [attached, { ...metric, status: "Inactive" }] },
    "Successfully updated 2 eval(s) status",
    { evals: [attached, { ...metric, status: "Running" }] },
    { evals: [attached, metric] },
    { metadata: { is_exact: true, total_rows: 2, has_more: true, next_cursor: "next", next_page_index: 1 }, table: [first] },
    { metadata: { is_exact: true, total_rows: 2, has_more: false }, table: [last] },
  ]);
  const result = await client.evals.run({
    dataset: "cases", evalTemplates: ["quality", "groundedness", "groundedness"], pollIntervalMs: 1,
  });
  expect(calls[1].url.searchParams.get("eval_type")).toBe("user");
  expect(calls[6].body).toEqual({
    name: "groundedness", template_id: "gt", config: { mapping: { output: "o", context: "c" } }, run: false,
  });
  expect(calls[8].body).toEqual({ user_eval_ids: ["attached", "g"] });
  expect(calls[12].url.searchParams.get("cursor")).toBe("next");
  expect(calls[12].url.searchParams.get("current_page_index")).toBe("1");
  expect(result.datasetId).toBe(dataset);
  expect(result.status).toBe("partial");
  expect(result.error).toBe("Some rows have no result: 'groundedness' for 1 of 2 rows (b). The others are in the result.");
  expect(result.rows[0].passed).toEqual({ quality: true, groundedness: true });
  expect(result.rows[1].scores).toEqual({ quality: 0.7, groundedness: null });
  expect(result.rows[1].passed).toEqual({ quality: false, groundedness: null });
  expect(result.summary).toMatchObject({ totalRows: 2, passed: 1, failed: 1, noResult: 0, passRate: 0.5 });
  expect(result.summary.perEval.groundedness).toMatchObject({ passed: 1, failed: 0, noResult: 1, passRate: 1 });
  expect(result.summary.perEval.quality.averageScore).toBe(0.75);
});

test.each([
  { config: {}, pin: "old", passThreshold: undefined, passed: false },
  { config: {}, pin: "deleted", passThreshold: undefined, passed: true },
  { config: { pass_threshold: 0.9 }, pin: null, passThreshold: undefined, passed: false },
  { config: { run_config: { pass_threshold: 0.7 }, pass_threshold: 1 }, pin: "old", passThreshold: undefined, passed: true },
  { config: { pass_threshold: 0.9 }, pin: "old", passThreshold: 0, passed: true },
])("threshold precedence: pin=$pin config=$config override=$passThreshold", async ({ config, pin, passThreshold, passed }) => {
  const metric = { ...attached, config, pinned_version_id: pin };
  const versions = { template_id: "t", versions: [
    { id: "deleted", version_number: 3, is_default: false, deleted: true, pass_threshold: 0.99 },
    { id: "new", version_number: 2, is_default: true, pass_threshold: 0.5 },
    { id: "old", version_number: 1, is_default: false, pass_threshold: 0.9 },
  ] };
  const needsVersion = pin && !Object.keys(config).length && passThreshold == null;
  const { client, calls } = fixture([
    { evals: [metric] }, { id: "t", pass_threshold: 0.5 }, "started", { evals: [metric] },
    ...(needsVersion ? [versions] : []), page,
  ]);
  const result = await client.evals.run({ dataset, evalTemplates: "quality", passThreshold });
  expect(result.rows[0].passed.quality).toBe(passed);
  expect(result.summary.passed).toBe(Number(passed));
  if (needsVersion) expect(calls[4].url.pathname).toBe("/model-hub/eval-templates/t/versions/");
});

test.each(["Failed", "Cancelled", "Queued"])("no stale score on failure or timeout: %s", async status => {
  const { client } = fixture([{ evals: [attached] }, { id: "t" }, "started", { evals: [{ ...attached, status }] }]);
  const result = await client.evals.run({ dataset, evalTemplates: "quality", timeoutMs: 2 });
  expect(result.status).toBe(status === "Queued" ? "pending" : "failed");
  expect(result.rows).toEqual([]);
});

test.each([
  [[{ row_id: "a", q: { status: "pass", cell_value: "1" } }, { row_id: "b", q: { status: "error", cell_value: "error", value_infos: { reason: "Rate limit reached." } } }], "The run failed: 'quality' is Failed (Rate limit reached.)"],
  [[{ row_id: "a", q: { status: "error", cell_value: "error" } }], "The run failed: 'quality' is Failed"],
  [undefined, "The run failed: 'quality' is Failed"],
])("a failed run says why: %j", async (table, error) => {
  const { client } = fixture([
    { evals: [attached] }, { id: "t" }, "started", { evals: [{ ...attached, status: "Failed" }] }, { column_config: [{ id: "q", status: "Failed" }] }, { table },
  ]);
  const result = await client.evals.run({ dataset, evalTemplates: "quality" });
  expect(result).toMatchObject({ status: "failed", rows: [], error });
});

const PASS = { status: "pass", cell_value: "Passed" };
const FAIL = { status: "pass", cell_value: "Failed" };
const NOT_APPLICABLE = { status: "pass", cell_value: "N/A" };
const BROKEN = { status: "error", cell_value: "error" };
const STOPPED = { status: "error", cell_value: "Passed" };
const STILL_RUNNING = { status: "running", cell_value: "Passed" };

/** A run that has ended with these cells, as the list and the table of the platform say it. */
function ended(cells: unknown[], { state = "Completed", more = [] as unknown[] } = {}) {
  const rows = cells.map((q, i) => ({ row_id: `r${i}`, q, "g-col": more[i] }));
  const metrics = [{ ...attached, status: state }];
  if (more.length) metrics.push({ ...attached, id: "g", name: "tone", template_id: "g", column_id: "g-col", status: state });
  const names = metrics.map(metric => metric.name);
  return fixture([
    { evals: metrics }, ...metrics.map(metric => ({ id: metric.template_id, name: metric.name })), "started", { evals: metrics },
    ...(state === "Completed" ? [] : [{ column_config: metrics.map(metric => ({ id: metric.column_id, status: state })) }]),
    { metadata: { total_rows: rows.length, is_exact: true }, table: rows },
  ]).client.evals.run({ dataset, evalTemplates: names });
}

test.each(["Completed", "PartialCompleted"])("rows without a result are neither passed nor failed, and the run is partial: %s", async state => {
  const unreadable = { status: "pass", cell_value: "excellent" };
  const { status, error, rows, summary } = await ended([PASS, FAIL, BROKEN, STOPPED, STILL_RUNNING, NOT_APPLICABLE, unreadable, undefined, PASS, BROKEN], { state });
  expect(status).toBe("partial");
  expect(error).toBe("Some rows have no result: 'quality' for 6 of 10 rows (r2, r3, r4, r6, r7 and 1 more). The others are in the result.");
  expect(rows.map(row => row.passed.quality)).toEqual([true, false, null, null, null, null, null, null, true, null]);
  expect(rows.map(row => row.scores.quality)).toEqual([1, 0, null, null, null, null, null, null, 1, null]);
  expect(rows.map(row => row.errors.quality !== null)).toEqual([false, false, true, true, true, false, true, true, false, true]);
  const counts = { passed: 2, failed: 1, noResult: 6, skipped: 1, pending: 0, passRate: 0.6667 };
  expect(summary).toEqual({ totalRows: 10, ...counts, perEval: { quality: { ...counts, averageScore: 0.6667 } } });
});

test.each([
  ["85", "The result is 85, but evals.run needs a score between 0 and 1"],
  [-1, "The result is -1, but evals.run needs a score between 0 and 1"],
  ["{'score': 7, 'choice': 'good'}", "The result is 7, but evals.run needs a score between 0 and 1"],
  ["excellent", "Unscorable evaluation result"],
])("a number that is no score is named in the error: %p", async (cell_value, text) => {
  const { rows, summary } = await ended([{ status: "pass", cell_value }]);
  expect(rows[0]!.errors).toEqual({ quality: text });
  expect(summary.noResult).toBe(1);
});

test("a skipped row does not make a run partial, and is not in its rate", async () => {
  expect(await ended([PASS, NOT_APPLICABLE])).toMatchObject({ status: "completed", error: null, summary: { passed: 1, skipped: 1, passRate: 1 } });
  const nothing = await ended([NOT_APPLICABLE, NOT_APPLICABLE]);
  expect(nothing).toMatchObject({ status: "completed", summary: { passed: 0, failed: 0, skipped: 2, passRate: null } });
});

test.each(["Completed", "PartialCompleted"])("a run without any result has failed, with its rows: %s", async state => {
  const { status, error, rows, summary } = await ended([BROKEN, NOT_APPLICABLE], { state });
  expect({ status, error }).toEqual({ status: "failed", error: "No row has a result: 'quality' for 1 of 2 rows (r0)." });
  expect(rows).toHaveLength(2);
  expect(summary).toMatchObject({ passed: 0, failed: 0, noResult: 1, skipped: 1, passRate: null });
});

test("the error names each evaluation with missing results", async () => {
  const { status, error } = await ended([PASS, BROKEN], { more: [BROKEN, PASS] });
  expect({ status, error }).toEqual({
    status: "partial", error: "Some rows have no result: 'quality' for 1 of 2 rows (r1), 'tone' for 1 of 2 rows (r0). The others are in the result.",
  });
});

test("a row with several evaluations", async () => {
  const { error, summary } = await ended([PASS, PASS, PASS, NOT_APPLICABLE, FAIL], { more: [PASS, BROKEN, NOT_APPLICABLE, NOT_APPLICABLE, BROKEN] });
  expect(summary).toMatchObject({ passed: 2, failed: 1, noResult: 1, skipped: 1, passRate: 0.6667 });
  expect(summary.perEval.tone).toMatchObject({ passed: 1, failed: 0, noResult: 2, skipped: 2, passRate: 1 });
  expect(error).toBe("Some rows have no result: 'tone' for 2 of 5 rows (r1, r4). The others are in the result.");
});

test("a run without rows has no rate", async () => {
  const { client } = fixture([{ evals: [attached] }, { id: "t" }, "started"]);
  const counts = { passed: 0, failed: 0, noResult: 0, skipped: 0, pending: 0, passRate: null };
  const { summary } = await client.evals.run({ dataset, evalTemplates: "quality", wait: false });
  expect(summary).toEqual({ totalRows: 0, ...counts, perEval: { quality: { ...counts, averageScore: null } } });
});

test("an attached evaluation is not run in place of another evaluator that has its name", async () => {
  const check = { ...attached, id: "attached-2", name: "check" };
  const text =
    "The evaluation 'check' attached to this dataset uses the evaluator 'check_v1', not the evaluator named 'check'. Nothing was run or changed. " +
    "To run the evaluator named 'check', attach it to the dataset under another name (client.datasets.evals.add) and pass that name. " +
    "To run the attached evaluation, start it by its ID 'attached-2' (client.datasets.evals.run).";
  const other = [{ id: "t", name: "check_v1" }, { items: [{ id: "other", name: "check", owner: "user" }] }];

  const alone = fixture([{ evals: [check] }, ...other]);
  await expect(alone.client.evals.run({ dataset, evalTemplates: "check", mapping: { output: "c" }, wait: false })).rejects.toThrow(text);
  expect(alone.calls).toHaveLength(3);
  expect(alone.calls[2].body).toMatchObject({ filters: { names: ["check"] } });

  // The evaluation before it in the list is not run or changed either.
  const second = fixture([{ evals: [attached, check] }, { id: "t", name: "quality" }, ...other]);
  await expect(second.client.evals.run({ dataset, evalTemplates: ["quality", "check"], wait: false })).rejects.toThrow(text);
  expect(second.calls).toHaveLength(4);
});

test("an attached evaluation is chosen by its own name when no evaluator has that name, and without a search when its evaluator has it", async () => {
  const own = fixture([{ evals: [attached] }, { id: "t", name: "check_v1" }, { items: [{ id: "t", name: "check_v1" }, { id: "x", name: "quality-2" }] }, "started"]);
  expect(await own.client.evals.run({ dataset, evalTemplates: "quality", wait: false })).toMatchObject({ userEvalIds: ["attached"] });
  expect(own.calls).toHaveLength(4);

  const same = fixture([{ evals: [attached] }, { id: "t", name: "quality" }, "started"]);
  expect(await same.client.evals.run({ dataset, evalTemplates: "quality", wait: false })).toMatchObject({ userEvalIds: ["attached"] });
  expect(same.calls).toHaveLength(3);
});

test("a run that has not ended in time, or is no longer attached, says so", async () => {
  const run = (evals: unknown[]) => fixture([{ evals: [attached] }, { id: "t" }, "started", { evals }]).client.evals.run({ dataset, evalTemplates: "quality", timeoutMs: 2 });
  expect(await run([{ ...attached, status: "Running" }])).toMatchObject({
    status: "pending", rows: [],
    error: "No result after 0.002 seconds: 'quality' is Running. The platform may still finish the run; its scores are then in the dataset. Pass a longer timeoutMs to wait for them.",
  });
  expect(await run([])).toMatchObject({ status: "failed", rows: [], error: "The run failed: 'quality' is no longer attached" });
});

test("a no-wait submission returns attachment IDs without inspecting previous scores", async () => {
  const { client, calls } = fixture([{ evals: [attached] }, { id: "t" }, "started"]);
  const result = await client.evals.run({ dataset, evalTemplates: "quality", wait: false });
  expect(result).toMatchObject({ status: "pending", userEvalIds: ["attached"], rows: [] });
  expect(calls).toHaveLength(3);
});

test("an incomplete final snapshot cannot yield a passing summary", async () => {
  const { client } = fixture([
    { evals: [attached] }, { id: "t" }, "started", { evals: [attached] },
    { ...page, metadata: { is_exact: true, total_rows: 2 } },
  ]);
  await expect(client.evals.run({ dataset, evalTemplates: "quality" })).rejects.toThrow("Incomplete dataset row count");
});
