import * as fs from "node:fs";
import * as path from "node:path";
import type { Experiments } from "../platform/resources/experiments";
import type { Datasets } from "../platform/resources/datasets";

export type ExperimentDatasetRow = Record<string, unknown>;

export interface EvaluatorOutput {
  score: number;
  passed?: boolean;
  reason?: string;
  metadata?: Record<string, unknown>;
}

export type EvaluatorFn<TOutput = unknown> = (ctx: {
  row: ExperimentDatasetRow;
  output: TOutput;
  index: number;
}) => number | boolean | EvaluatorOutput | Promise<number | boolean | EvaluatorOutput>;

export interface NamedEvaluator<TOutput = unknown> {
  name: string;
  evaluate: EvaluatorFn<TOutput>;
}

export type ExperimentEvaluator<TOutput = unknown> =
  | NamedEvaluator<TOutput>
  | Record<string, EvaluatorFn<TOutput>>;

export interface RunExperimentParams<TOutput = unknown> {
  /** In-memory dataset rows or path to a local JSON/JSONL file. */
  dataset?: ReadonlyArray<ExperimentDatasetRow> | string;
  /** Task function invoked once per row. */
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
  /** Upload task outputs and errors via client.experiments.uploadResults() (local evaluator scores stay local). */
  upload?: boolean;
  /** Preview / dry-run mode: executes locally without uploading or issuing any POST requests. */
  dryRun?: boolean;
  /** Explicit no-upload flag that suppresses upload even if `upload: true` is set. */
  noUpload?: boolean;
  /** Alias for dryRun / noUpload preview mode. */
  preview?: boolean;
  /** Optional concurrency limit (default: 4). */
  concurrency?: number;
  /** Minimum mean score required for `passed` to be true. */
  failUnder?: number;
  /** Maximum error fraction allowed (0.0 to 1.0) for `passed` to be true. */
  maxErrorRate?: number;
}

export interface LocalExperimentRowResult<TOutput = unknown> {
  index: number;
  rowId?: string;
  input: ExperimentDatasetRow;
  output?: TOutput;
  error?: string;
  scores: Record<string, { score: number; passed?: boolean; reason?: string }>;
  latencyMs: number;
}

export interface LocalExperimentSummary {
  totalRows: number;
  succeededRows: number;
  failedRows: number;
  errorRate: number;
  meanScore: number | null;
  perEvaluator: Record<string, { meanScore: number | null; count: number }>;
  passed: boolean;
}

export interface LocalExperimentResult<TOutput = unknown> {
  name: string;
  rows: LocalExperimentRowResult<TOutput>[];
  summary: LocalExperimentSummary;
  uploadResult?: Record<string, unknown>;
}

function loadDatasetRows(dataset: ReadonlyArray<ExperimentDatasetRow> | string): ExperimentDatasetRow[] {
  if (typeof dataset !== "string") {
    return Array.from(dataset);
  }
  const abs = path.resolve(dataset);
  const raw = fs.readFileSync(abs, "utf8").trim();
  if (!raw) return [];
  if (abs.endsWith(".jsonl") || (!raw.startsWith("[") && raw.includes("\n"))) {
    return raw
      .split(/\r?\n/)
      .filter((l) => l.trim().length > 0)
      .map((l) => JSON.parse(l) as ExperimentDatasetRow);
  }
  const parsed = JSON.parse(raw);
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
  if (Array.isArray(evaluators)) return Array.from(evaluators);
  return Object.entries(evaluators).map(([name, evaluate]) => ({ name, evaluate }));
}

function normalizeScore(raw: number | boolean | EvaluatorOutput): {
  score: number;
  passed?: boolean;
  reason?: string;
} {
  if (typeof raw === "number") return { score: raw };
  if (typeof raw === "boolean") return { score: raw ? 1 : 0, passed: raw };
  return { score: raw.score, passed: raw.passed, reason: raw.reason };
}

/**
 * Run a code-first experiment over local dataset rows with evaluators and optional platform upload.
 */
export async function runExperiment<TOutput = unknown>(
  params: RunExperimentParams<TOutput>,
): Promise<LocalExperimentResult<TOutput>> {
  let rows: ExperimentDatasetRow[];
  let fetchedRowIds: Array<string | undefined> | undefined;
  if (params.dataset !== undefined) {
    rows = loadDatasetRows(params.dataset);
  } else if (params.datasetId && params.client?.datasets?.getExamples) {
    const fetched = await params.client.datasets.getExamples(params.datasetId);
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
  const evaluators = normalizeEvaluators(params.evaluators);
  const concurrency = Math.max(1, Math.floor(params.concurrency ?? 4));
  const results: LocalExperimentRowResult<TOutput>[] = new Array(rows.length);

  let cursor = 0;
  async function worker(): Promise<void> {
    while (true) {
      const idx = cursor++;
      if (idx >= rows.length) break;
      const row = rows[idx];
      const rowId =
        fetchedRowIds?.[idx] ??
        (typeof row.row_id === "string"
          ? row.row_id
          : typeof row.id === "string"
            ? row.id
            : undefined);
      const start = Date.now();
      const scores: Record<string, { score: number; passed?: boolean; reason?: string }> = {};
      try {
        const output = await params.task(row, idx);
        for (const ev of evaluators) {
          const rawScore = await ev.evaluate({ row, output, index: idx });
          scores[ev.name] = normalizeScore(rawScore);
        }
        results[idx] = {
          index: idx,
          rowId,
          input: row,
          output,
          scores,
          latencyMs: Date.now() - start,
        };
      } catch (err) {
        results[idx] = {
          index: idx,
          rowId,
          input: row,
          error: err instanceof Error ? err.message : String(err),
          scores,
          latencyMs: Date.now() - start,
        };
      }
    }
  }

  const workerCount = Math.min(concurrency, Math.max(1, rows.length));
  await Promise.all(Array.from({ length: workerCount }, () => worker()));

  const totalRows = results.length;
  const failedRows = results.filter((r) => r.error !== undefined).length;
  const succeededRows = totalRows - failedRows;
  const errorRate = totalRows > 0 ? failedRows / totalRows : 0;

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

  let passed = true;
  if (params.failUnder !== undefined && (meanScore === null || meanScore < params.failUnder)) {
    passed = false;
  }
  if (params.maxErrorRate !== undefined && errorRate > params.maxErrorRate) {
    passed = false;
  }

  const isDryRun = Boolean(params.dryRun || params.noUpload || params.preview);
  let uploadResult: Record<string, unknown> | undefined;
  if (isDryRun) {
    uploadResult = {
      preview: true,
      dry_run: true,
      uploaded: false,
      dataset_id: params.datasetId ?? null,
      name: params.name ?? "sdk-local-experiment",
      item_count: results.length,
    };
  } else if (params.upload) {
    if (!params.client?.experiments || !params.datasetId) {
      throw new Error("runExperiment upload requires both `client` and `datasetId`");
    }
    uploadResult = await params.client.experiments.uploadResults(
      results.map((r) => ({
        row_id: r.rowId ?? String(r.index),
        output: r.output,
        error: r.error,
        scores: r.scores,
      })),
      {
        datasetId: params.datasetId,
        ...(params.datasetVersionId !== undefined ? { datasetVersionId: params.datasetVersionId } : {}),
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
      meanScore,
      perEvaluator,
      passed,
    },
    uploadResult,
  };
}
