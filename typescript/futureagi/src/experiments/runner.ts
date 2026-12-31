import * as fs from "node:fs";
import * as path from "node:path";
import type { Experiments } from "../platform/resources/experiments";
import type { Datasets } from "../platform/resources/datasets";
import { asList } from "../utils/lists";
import { readScore, type VerdictWord } from "./verdict";

export type ExperimentDatasetRow = Record<string, unknown>;

/** Needs a `score` or `passed`: without either there is no result, which counts as an error of the evaluator. */
export interface EvaluatorOutput {
  /** Without it, `passed` counts as 1 or 0. */
  score?: number;
  passed?: boolean | VerdictWord;
  reason?: string;
  metadata?: Record<string, unknown>;
}

/** A score, a verdict, or both. `Passed` and `Failed`, as `client.evals.test` answers, are 1 and 0. */
export type EvaluatorResult = number | boolean | VerdictWord | EvaluatorOutput;

export type EvaluatorFn<TOutput = unknown> = (ctx: {
  row: ExperimentDatasetRow;
  output: TOutput;
  index: number;
}) => EvaluatorResult | Promise<EvaluatorResult>;

export interface NamedEvaluator<TOutput = unknown> {
  name: string;
  evaluate: EvaluatorFn<TOutput>;
}

export type ExperimentEvaluator<TOutput = unknown> =
  | NamedEvaluator<TOutput>
  | Record<string, EvaluatorFn<TOutput>>;

export interface RunExperimentParams<TOutput = unknown> {
  /** In-memory dataset rows or path to a local JSON/JSONL file. Without any row the run is an error. */
  dataset?: ReadonlyArray<ExperimentDatasetRow> | string;
  /**
   * Task function invoked once per row. What it returns is the output of the row. A row has failed when the task threw or
   * returned an Error, and also when it returned an object with an `error` that is not empty, or with a `status` such as
   * "failed", "timeout" or "in_progress" beside its `output`. With the status "completed" it has not failed, also with an
   * `error`. There are no skipped rows: the status "skipped" is judged like every other answer. A `status` without `output`
   * or `error` is a part of the answer: `{ status: "pending", orderId: 5 }` is given to the evaluators as usual. Do not
   * return the `error` or `status` of the input row beside `output`: it would be read as the one of the result.
   */
  task: (row: ExperimentDatasetRow, index: number) => TOutput | Promise<TOutput>;
  /** Evaluators applied to each task output. */
  evaluators?: ReadonlyArray<NamedEvaluator<TOutput>> | Record<string, EvaluatorFn<TOutput>>;
  /** Optional experiment name (required when upload is true). */
  name?: string;
  /** Platform dataset ID (required when upload is true). */
  datasetId?: string;
  /** Optional explicit dataset version ID; omit to let the backend auto-snapshot current live rows. */
  datasetVersionId?: string;
  /** Optional platform client or experiments resource used when upload is true. */
  client?: {
    experiments?: Pick<Experiments, "uploadResults">;
    datasets?: Pick<Datasets, "getExamples">;
  };
  /**
   * Upload task outputs and errors via client.experiments.uploadResults(). The scores of `evaluators` stay local.
   * To score the rows on the platform, call uploadResults() yourself with `evaluatorMetricIds`, then evaluateExternalRun()
   * with the `evaluatorVersionId` that getExternalRun() gives in `evaluator_bindings` and a `mapping`.
   * Every row needs its platform dataset row UUID in `row_id` (or `id`); omit `dataset` to run the platform rows.
   */
  upload?: boolean;
  /** Preview / dry-run mode: executes locally without uploading or issuing any POST requests. */
  dryRun?: boolean;
  /** Explicit no-upload flag that suppresses upload even if `upload: true` is set. */
  noUpload?: boolean;
  /** Alias for dryRun / noUpload preview mode. */
  preview?: boolean;
  /** Optional concurrency limit (default: 4). */
  concurrency?: number;
  /** Minimum mean score required for `passed` to be true. Failed rows have no score; see `maxErrorRate`. */
  failUnder?: number;
  /**
   * Maximum fraction of rows (0.0 to 1.0) whose task failed, or on which an evaluator threw or gave no score,
   * for `passed` to be true. Without it, any such row makes `passed` false.
   */
  maxErrorRate?: number;
}

export interface LocalExperimentRowResult<TOutput = unknown> {
  index: number;
  rowId?: string;
  input: ExperimentDatasetRow;
  output?: TOutput;
  /** Why the row failed: what the task threw, or the error that it returned. No evaluator runs on such a row. */
  error?: string;
  scores: Record<string, { score: number; passed?: boolean; reason?: string }>;
  /** Message of each evaluator that threw, by evaluator name. The row keeps its `output`. */
  evaluatorErrors?: Record<string, string>;
  latencyMs: number;
}

export interface LocalExperimentSummary {
  totalRows: number;
  succeededRows: number;
  failedRows: number;
  errorRate: number;
  /** Rows on which at least one evaluator threw. They count in the `passed` gate, not in `failedRows`. */
  evaluatorErrorRows: number;
  meanScore: number | null;
  perEvaluator: Record<string, { meanScore: number | null; count: number }>;
  /**
   * Whether the run meets `failUnder` and `maxErrorRate`. Null when neither is given: no gate was set, whatever the
   * scores are. A failed row, or an evaluator that threw or gave no score, still
   * makes it false then.
   */
  passed: boolean | null;
}

export interface LocalExperimentResult<TOutput = unknown> {
  name: string;
  rows: LocalExperimentRowResult<TOutput>[];
  summary: LocalExperimentSummary;
  uploadResult?: Record<string, unknown>;
}

function loadDatasetRows(dataset: ReadonlyArray<ExperimentDatasetRow> | string): ExperimentDatasetRow[] {
  if (typeof dataset !== "string") {
    return asList(dataset);
  }
  const abs = path.resolve(dataset);
  const raw = fs.readFileSync(abs, "utf8").trim();
  if (!raw) return [];
  const parseLines = () =>
    raw
      .split(/\r?\n/)
      .filter((l) => l.trim().length > 0)
      .map((l) => JSON.parse(l) as ExperimentDatasetRow);
  if (abs.endsWith(".jsonl")) return parseLines();
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch (err) {
    if (raw.startsWith("[") || !raw.includes("\n")) throw err;
    return parseLines(); // JSON lines under another file name
  }
  if (Array.isArray(parsed)) return parsed as ExperimentDatasetRow[];
  if (parsed && typeof parsed === "object" && Array.isArray((parsed as { rows?: unknown }).rows)) {
    return (parsed as { rows: ExperimentDatasetRow[] }).rows;
  }
  throw new Error(`Unsupported dataset file format at ${dataset}`);
}

function normalizeEvaluators<TOutput>(
  evaluators?: ReadonlyArray<NamedEvaluator<TOutput>> | Record<string, EvaluatorFn<TOutput>>,
): NamedEvaluator<TOutput>[] {
  if (!evaluators) return [];
  // One named evaluator on its own is told from an object of functions by its name, a text.
  if (Symbol.iterator in evaluators || typeof evaluators.name === "string") {
    return asList(evaluators as Iterable<NamedEvaluator<TOutput>>);
  }
  return Object.entries(evaluators).map(([name, evaluate]) => ({ name, evaluate }));
}

/** The result of an evaluator. Without a finite score it is an error: a mean that leaves the row out would pass the gate. */
function normalizeScore(raw: EvaluatorResult): {
  score: number;
  passed?: boolean;
  reason?: string;
} {
  const { score, passed } = readScore(raw);
  const result = typeof raw === "object" && raw !== null ? raw : undefined;
  if (score === null) {
    throw new Error(`The evaluator returned no finite score, got ${String(result ? result.score ?? result.passed : raw)}`);
  }
  return { score, passed, ...(result ? { reason: result.reason } : {}) };
}

function assertNumber(name: string, value: number | undefined): void {
  // A number as text, for example from an environment variable, works as a number.
  if (value !== undefined && (Number.isNaN(Number(value)) || String(value).trim() === "")) {
    throw new Error(`runExperiment \`${name}\` must be a number, got ${String(value)}`);
  }
}

export const UUID_RE = /^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$/i;

function errorMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/**
 * The states without an answer that a task returns beside its `output` or `error`, in lower case and without blanks, "_"
 * and "-". Every other status, such as 200, and every status alone, is a part of its answer. The Python runners have the
 * same words; both tests read python/tests/fixtures/returned_answers.json.
 */
const FAILED_STATUS = new Set([
  "failed", "fail", "failure", "error", "errored", "stopped", "cancelled", "canceled", "cancelling", "timeout",
  "timedout", "aborted", "expired", "incomplete",
  "running", "inprogress", "pending", "queued", "processing", "notstarted", "requiresaction",
]);

function isError(value: unknown): value is Error {
  return value instanceof Error || Object.prototype.toString.call(value) === "[object Error]";
}

/** No error: null, undefined, false, 0, NaN, a blank text, an empty array or object, and a function, such as a method. */
function isEmptyError(error: unknown): boolean {
  if (!error || typeof error === "function") return true;
  if (typeof error === "string") return error.trim() === "";
  if (Array.isArray(error)) return error.length === 0;
  if (typeof error !== "object") return false;
  const prototype: unknown = Object.getPrototypeOf(error);
  const isPlain = prototype === null || Object.getPrototypeOf(prototype) === null;
  return isPlain && !isError(error) && Object.keys(error).length === 0;
}

/** The text of an error that a task returned. */
function returnedErrorText(error: unknown): string {
  if (isError(error)) return [error.name || "Error", error.message].filter(Boolean).join(": ");
  if (typeof error !== "object" || error === null) return String(error);
  const { message } = error as { message?: unknown };
  if (typeof message === "string" && message) return message;
  try {
    return JSON.stringify(error) ?? String(error);
  } catch {
    return String(error);
  }
}

/**
 * The error in what a task returned: an Error, its `error`, or a `status` such as "failed" beside `output`. Undefined
 * for an answer, also for one with the status "completed" and an `error`.
 */
function returnedError(output: unknown): string | undefined {
  if (isError(output)) return returnedErrorText(output);
  if (typeof output !== "object" || output === null || Array.isArray(output)) return undefined;
  const { error, status } = output as { error?: unknown; status?: unknown };
  const word = typeof status === "string" ? status.toLowerCase().replace(/[\s_-]+/g, "") : "";
  if (word === "completed") return undefined;
  if (!isEmptyError(error)) return returnedErrorText(error);
  return "output" in output && FAILED_STATUS.has(word) ? `The task returned the status ${JSON.stringify(status)}.` : undefined;
}

/**
 * The server accepts only row UUIDs, and an upload refused half-way leaves an unused
 * dataset version behind, so this runs before any task or request.
 */
function assertUploadableRowIds(rowIds: ReadonlyArray<string | undefined>): void {
  const bad: string[] = [];
  rowIds.forEach((id, idx) => {
    if (id === undefined || !UUID_RE.test(id.trim())) {
      bad.push(`row ${idx + 1}: ${id === undefined ? "no row_id" : JSON.stringify(id)}`);
    }
  });
  if (bad.length === 0) return;
  const shown = bad.slice(0, 3).join(", ") + (bad.length > 3 ? ", ..." : "");
  throw new Error(
    `${bad.length} of ${rowIds.length} rows have no platform row UUID (${shown}). Uploaded results are attached ` +
      "to platform dataset rows: set each row's `row_id` to its row UUID in the dataset, or omit `dataset` to run " +
      "the rows of `datasetId`, or run without `upload`.",
  );
}

/** `value` as the server takes it in a URL (lower case, with hyphens), or an error before any task or request. */
function platformId(name: string, value: string | undefined): string | undefined {
  if (value === undefined || value === null || value === "") return undefined;
  const id = String(value).trim().toLowerCase();
  if (!UUID_RE.test(id) || id.length !== 36) {
    throw new Error(
      `runExperiment \`${name}\` must be a platform UUID such as 123e4567-e89b-12d3-a456-426614174000, ` +
        `got ${JSON.stringify(value)}`,
    );
  }
  return id;
}

/**
 * Run a code-first experiment over local dataset rows with evaluators and optional platform upload.
 */
export async function runExperiment<TOutput = unknown>(
  params: RunExperimentParams<TOutput>,
): Promise<LocalExperimentResult<TOutput>> {
  assertNumber("concurrency", params.concurrency);
  assertNumber("failUnder", params.failUnder);
  assertNumber("maxErrorRate", params.maxErrorRate);
  const datasetId = platformId("datasetId", params.datasetId);
  const datasetVersionId = platformId("datasetVersionId", params.datasetVersionId);
  let rows: ExperimentDatasetRow[];
  let fetchedRowIds: Array<string | undefined> | undefined;
  if (params.dataset !== undefined) {
    rows = loadDatasetRows(params.dataset);
  } else if (datasetId && params.client?.datasets?.getExamples) {
    const fetched = await params.client.datasets.getExamples(datasetId);
    fetchedRowIds = [];
    rows = fetched.examples.map((entry) => {
      if (entry && typeof entry === "object" && "values" in entry && entry.values && typeof entry.values === "object") {
        const values = { ...(entry.values as ExperimentDatasetRow) };
        const rowId = "row_id" in entry && typeof entry.row_id === "string" ? entry.row_id : undefined;
        fetchedRowIds!.push(rowId);
        return values;
      }
      fetchedRowIds!.push(undefined);
      return { ...(entry as unknown as ExperimentDatasetRow) };
    });
  } else {
    throw new Error("runExperiment requires `dataset`, or `datasetId` with a client that provides datasets.getExamples");
  }
  if (rows.length === 0) {
    throw new Error("runExperiment has nothing to run: the dataset has no rows");
  }
  const evaluators = normalizeEvaluators(params.evaluators);
  const rowIds = rows.map(
    (row, idx) =>
      fetchedRowIds?.[idx] ??
      (typeof row.row_id === "string" ? row.row_id : typeof row.id === "string" ? row.id : undefined),
  );
  const isDryRun = Boolean(params.dryRun || params.noUpload || params.preview);
  if (params.upload && !isDryRun) {
    if (!params.client?.experiments || !datasetId) {
      throw new Error("runExperiment upload requires both `client` and `datasetId`");
    }
    assertUploadableRowIds(rowIds);
  }
  const concurrency = Math.max(1, Math.floor(params.concurrency ?? 4));
  const results: LocalExperimentRowResult<TOutput>[] = new Array(rows.length);

  let cursor = 0;
  async function worker(): Promise<void> {
    while (true) {
      const idx = cursor++;
      if (idx >= rows.length) break;
      const row = rows[idx];
      const rowId = rowIds[idx];
      const start = Date.now();
      const scores: Record<string, { score: number; passed?: boolean; reason?: string }> = {};
      let output: TOutput;
      try {
        output = await params.task(row, idx);
      } catch (err) {
        results[idx] = {
          index: idx,
          rowId,
          input: row,
          error: errorMessage(err),
          scores,
          latencyMs: Date.now() - start,
        };
        continue;
      }
      // The task's own time: `latency_ms` of the uploaded result.
      const latencyMs = Date.now() - start;
      let error: string | undefined;
      let hasOutput = !isError(output);
      try {
        error = returnedError(output);
      } catch (err) {
        // A getter of the output threw: an error of this row and not of the run.
        error = errorMessage(err);
        hasOutput = false;
      }
      if (error !== undefined) {
        results[idx] = { index: idx, rowId, input: row, ...(hasOutput ? { output } : {}), error, scores, latencyMs };
        continue;
      }
      const evaluatorErrors: Record<string, string> = {};
      for (const ev of evaluators) {
        try {
          scores[ev.name] = normalizeScore(await ev.evaluate({ row, output, index: idx }));
        } catch (err) {
          evaluatorErrors[ev.name] = errorMessage(err);
        }
      }
      results[idx] = {
        index: idx,
        rowId,
        input: row,
        output,
        scores,
        ...(Object.keys(evaluatorErrors).length > 0 ? { evaluatorErrors } : {}),
        latencyMs,
      };
    }
  }

  const workerCount = Math.min(concurrency, Math.max(1, rows.length));
  await Promise.all(Array.from({ length: workerCount }, () => worker()));

  const totalRows = results.length;
  const failedRows = results.filter((r) => r.error !== undefined).length;
  const succeededRows = totalRows - failedRows;
  const errorRate = totalRows > 0 ? failedRows / totalRows : 0;
  const evaluatorErrorRows = results.filter((r) => r.evaluatorErrors !== undefined).length;
  // A row is in at most one of the two groups: evaluators run only after the task succeeds.
  const erroredRows = failedRows + evaluatorErrorRows;
  const erroredRate = totalRows > 0 ? erroredRows / totalRows : 0;

  const perEvaluator: Record<string, { meanScore: number | null; count: number }> = {};
  const allScores: number[] = [];
  for (const ev of evaluators) {
    const vals: number[] = [];
    for (const r of results) {
      const s = r.scores[ev.name];
      if (s && Number.isFinite(s.score)) {
        vals.push(s.score);
        allScores.push(s.score);
      }
    }
    perEvaluator[ev.name] = {
      count: vals.length,
      meanScore: vals.length > 0 ? vals.reduce((a, b) => a + b, 0) / vals.length : null,
    };
  }
  const meanScore =
    allScores.length > 0 ? allScores.reduce((a, b) => a + b, 0) / allScores.length : null;

  const hasGate = params.failUnder != null || params.maxErrorRate != null;
  let passed: boolean | null = hasGate ? true : null;
  if (params.failUnder != null && (meanScore === null || meanScore < params.failUnder)) {
    passed = false;
  }
  if (erroredRate > (params.maxErrorRate ?? 0)) {
    // Errored rows have no score, so the `failUnder` mean does not show them.
    passed = false;
  }

  let uploadResult: Record<string, unknown> | undefined;
  if (isDryRun) {
    uploadResult = {
      preview: true,
      dry_run: true,
      uploaded: false,
      dataset_id: datasetId ?? null,
      name: params.name ?? "sdk-local-experiment",
      item_count: results.length,
    };
  } else if (params.upload) {
    if (!params.client?.experiments || !datasetId) {
      throw new Error("runExperiment upload requires both `client` and `datasetId`");
    }
    uploadResult = await params.client.experiments.uploadResults(
      results.map((r) => ({
        row_id: r.rowId,
        output: r.output,
        error: r.error,
        latency_ms: r.latencyMs,
      })),
      {
        datasetId,
        ...(datasetVersionId !== undefined ? { datasetVersionId } : {}),
        name: params.name ?? "sdk-local-experiment",
      },
    );
  }

  return {
    name: params.name ?? "sdk-local-experiment",
    rows: results,
    summary: {
      totalRows,
      succeededRows,
      failedRows,
      errorRate,
      evaluatorErrorRows,
      meanScore,
      perEvaluator,
      passed,
    },
    uploadResult,
  };
}
