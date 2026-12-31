import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import type { Experiments } from "../platform/resources/experiments";
import { UUID_RE } from "./runner";
import { readScore, type VerdictWord } from "./verdict";

export type ExperimentTestStatus = "passed" | "failed" | "skipped" | "error";

export interface ExperimentTestScore {
  /** Null when there is no result, for example of a judge that did not answer. It is not in the means of the report. */
  score: number | null;
  passed?: boolean;
  reason?: string;
  metadata?: Record<string, unknown>;
}

/** A score, a verdict, or an object with either. `Passed` and `Failed`, as `client.evals.test` answers, are 1 and 0. */
export type ExperimentScoreInput =
  | number
  | boolean
  | VerdictWord
  | null
  | (Omit<ExperimentTestScore, "score" | "passed"> & { score?: number | null; passed?: boolean | VerdictWord | null });

export interface ExperimentTestProvenance {
  framework: string;
  suite?: string;
  file?: string;
  line?: number;
  timestamp: string;
}

export interface ExperimentTestRecord {
  testId: string;
  rowId?: string;
  name: string;
  status: ExperimentTestStatus;
  inputs: Record<string, unknown>;
  output?: unknown;
  expected?: unknown;
  scores: Record<string, ExperimentTestScore>;
  error?: string;
  durationMs: number;
  metadata: Record<string, unknown>;
  provenance: ExperimentTestProvenance;
}

export interface ExperimentAttachment {
  rowId?: string;
  inputs?: Record<string, unknown>;
  output?: unknown;
  expected?: unknown;
  scores?: Record<string, ExperimentScoreInput>;
  metadata?: Record<string, unknown>;
  provenance?: Partial<ExperimentTestProvenance>;
}

export interface ExperimentRunProvenance {
  runId: string;
  framework: string;
  frameworkVersion?: string;
  runtime: string;
  runtimeVersion: string;
  cwd: string;
  startedAt: string;
  finishedAt: string;
  durationMs: number;
  gitSha?: string;
  gitBranch?: string;
  metadata: Record<string, unknown>;
}

export interface ExperimentReportSummary {
  total: number;
  passed: number;
  failed: number;
  skipped: number;
  errorRate: number;
  meanScore: number | null;
  perEvaluator: Record<string, { meanScore: number | null; count: number }>;
}

export interface ExperimentReport {
  schemaVersion: "1.0";
  runId: string;
  name: string;
  framework: string;
  provenance: ExperimentRunProvenance;
  results: ExperimentTestRecord[];
  summary: ExperimentReportSummary;
  uploadResult?: Record<string, unknown>;
}

export interface ExperimentReporterOptions {
  name?: string;
  runId?: string;
  framework?: string;
  frameworkVersion?: string;
  outputFile?: string;
  datasetId?: string;
  upload?: boolean;
  dryRun?: boolean;
  noUpload?: boolean;
  client?: { experiments: Pick<Experiments, "uploadResults"> };
  provenance?: Partial<ExperimentRunProvenance>;
  metadata?: Record<string, unknown>;
  onReport?: (report: ExperimentReport) => void | Promise<void>;
}

export interface RecordTestInput {
  testId: string;
  name?: string;
  rowId?: string;
  suite?: string;
  file?: string;
  line?: number;
  status?: ExperimentTestStatus;
  inputs?: Record<string, unknown>;
  output?: unknown;
  expected?: unknown;
  scores?: Record<string, ExperimentScoreInput>;
  error?: string;
  durationMs?: number;
  metadata?: Record<string, unknown>;
  provenance?: Partial<ExperimentTestProvenance>;
}

const ATTACHMENT_SYMBOL = Symbol.for("futureagi.experiments.testAttachments");

type GlobalWithAttachments = typeof globalThis & {
  [ATTACHMENT_SYMBOL]?: Map<string, ExperimentAttachment>;
};

function attachmentStore(): Map<string, ExperimentAttachment> {
  const g = globalThis as GlobalWithAttachments;
  if (!g[ATTACHMENT_SYMBOL]) {
    g[ATTACHMENT_SYMBOL] = new Map<string, ExperimentAttachment>();
  }
  return g[ATTACHMENT_SYMBOL]!;
}

/**
 * Attach experiment inputs, outputs, scores, and metadata to a test by identity
 * (e.g., full test name or test ID) so Vitest/Jest reporters preserve them.
 */
export function recordExperimentResult(testId: string, data: ExperimentAttachment): void {
  const key = String(testId).trim();
  if (!key) {
    throw new Error("recordExperimentResult requires a non-empty testId.");
  }
  mergeAttachment(key, data);
  sendAttachment(key, data);
}

function mergeAttachment(key: string, data: ExperimentAttachment): void {
  const store = attachmentStore();
  const prev = store.get(key);
  store.set(key, {
    rowId: data.rowId ?? prev?.rowId,
    inputs: { ...(prev?.inputs ?? {}), ...(data.inputs ?? {}) },
    output: data.output !== undefined ? data.output : prev?.output,
    expected: data.expected !== undefined ? data.expected : prev?.expected,
    scores: { ...(prev?.scores ?? {}), ...(data.scores ?? {}) },
    metadata: { ...(prev?.metadata ?? {}), ...(data.metadata ?? {}) },
    provenance: { ...(prev?.provenance ?? {}), ...(data.provenance ?? {}) },
  });
}

export function getExperimentAttachment(testId: string): ExperimentAttachment | undefined {
  return attachmentStore().get(String(testId).trim());
}

// Vitest and Jest run test files in other processes, or with globals of their own, so what a test records reaches the
// reporter through a private folder that the reporter names in the environment of the test run.
const ATTACHMENTS_DIR_ENV = "FI_EXPERIMENT_ATTACHMENTS_DIR";
let ownAttachmentsFile: string | undefined;
let receivedDir: string | undefined;
const receivedBytes = new Map<string, number>();

let handOverWarned = false;

/** JSON of any value: a BigInt is written as text, and a reference to an object it is part of as "[Circular]". */
function toJson(value: unknown, indent?: number): string {
  const parents: unknown[] = [];
  return JSON.stringify(
    value,
    function (this: unknown, _key, item: unknown) {
      if (typeof item === "bigint") return item.toString();
      if (typeof item !== "object" || item === null) return item;
      while (parents.length > 0 && parents[parents.length - 1] !== this) parents.pop();
      if (parents.includes(item)) return "[Circular]";
      parents.push(item);
      return item;
    },
    indent,
  );
}

/** Run a step of the hand-over. It never fails a test or the test run: what is lost is a part of the report. */
function handOver(step: () => void): void {
  try {
    step();
  } catch (error) {
    if (handOverWarned) return;
    handOverWarned = true;
    console.warn(`The experiment report misses results recorded by tests: ${error instanceof Error ? error.message : error}`);
  }
}

function sendAttachment(key: string, data: ExperimentAttachment): void {
  const dir = process.env[ATTACHMENTS_DIR_ENV];
  if (!dir || dir === receivedDir) return;
  handOver(() => {
    ownAttachmentsFile ??= `${defaultRunId()}.jsonl`;
    // JSON has no NaN and no Infinity: the scores are normalized before they are written.
    const line = toJson([key, { ...data, scores: normalizeScores(data.scores) }]);
    fs.appendFileSync(path.join(dir, ownAttachmentsFile), `${line}\n`, { mode: 0o600 });
  });
}

function openAttachmentsDir(): void {
  if (receivedDir) return;
  handOver(() => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "futureagi-experiments-"));
    receivedDir = dir;
    process.env[ATTACHMENTS_DIR_ENV] = dir;
    process.once("exit", () => fs.rmSync(dir, { recursive: true, force: true }));
  });
}

/** Take in what tests have recorded since the last call. */
function receiveAttachments(): void {
  const dir = receivedDir;
  if (!dir) return;
  handOver(() => {
    for (const file of fs.readdirSync(dir)) {
      const written = fs.readFileSync(path.join(dir, file));
      const from = receivedBytes.get(file) ?? 0;
      const end = written.lastIndexOf("\n") + 1;
      receivedBytes.set(file, end);
      for (const line of written.subarray(from, end).toString("utf8").split("\n")) {
        if (line) mergeAttachment(...(JSON.parse(line) as [string, ExperimentAttachment]));
      }
    }
  });
}

/** Jest joins suite and test names with a space, Vitest with " > ". */
const plainName = (name: string): string => name.replace(/ > /g, " ");

/** What was recorded for a test: under its id, under `file::name` (any trailing part of the file's path), or its name. */
function attachmentFor(testId: string, name = testId, file?: string): ExperimentAttachment | undefined {
  receiveAttachments();
  const byId = getExperimentAttachment(testId);
  if (byId) return byId;
  const location = file === undefined ? undefined : `/${file.replace(/\\/g, "/")}`;
  let byName: ExperimentAttachment | undefined;
  for (const [key, data] of attachmentStore()) {
    // A name may itself contain "::".
    if (plainName(key) === plainName(name)) {
      byName = data;
      continue;
    }
    const at = key.indexOf("::");
    if (at < 0 || plainName(key.slice(at + 2)) !== plainName(name)) continue;
    if (location?.endsWith(`/${key.slice(0, at)}`)) return data;
  }
  return byName;
}

export function clearExperimentAttachments(testId?: string): void {
  const store = attachmentStore();
  if (testId === undefined) {
    store.clear();
  } else {
    store.delete(String(testId).trim());
  }
}

function normalizeScoreValue(raw: ExperimentScoreInput | undefined): ExperimentTestScore {
  const read = readScore(raw);
  if (typeof raw !== "object" || raw === null) return read;
  return {
    ...read,
    ...(raw.reason !== undefined ? { reason: raw.reason } : {}),
    ...(raw.metadata !== undefined ? { metadata: { ...raw.metadata } } : {}),
  };
}

function normalizeScores(
  scores?: Record<string, ExperimentScoreInput>,
): Record<string, ExperimentTestScore> {
  const out: Record<string, ExperimentTestScore> = {};
  if (!scores) return out;
  for (const [k, v] of Object.entries(scores)) {
    out[k] = normalizeScoreValue(v);
  }
  return out;
}

/** The states of a test without a result: it was left out, or it has not ended (`run` in Vitest). */
const WITHOUT_RESULT = new Set(["skip", "skipped", "pending", "todo", "run", "running", "queued", "n/a", ""]);

/** The status of a test. One whose state is missing has no result, so it counts neither as passed nor as failed. */
function normalizeStatus(raw: string | null | undefined): ExperimentTestStatus {
  const lowered = String(raw ?? "").trim().toLowerCase();
  if (lowered === "pass" || lowered === "passed") return "passed";
  if (WITHOUT_RESULT.has(lowered)) return "skipped";
  if (lowered === "error") return "error";
  return "failed";
}

function defaultRunId(): string {
  return typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : `run-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
}

export class ExperimentTestReporter {
  readonly runId: string;
  readonly name: string;
  readonly framework: string;
  readonly options: ExperimentReporterOptions;
  private readonly _startedAtMs: number;
  private readonly _startedAtIso: string;
  private readonly _records: ExperimentTestRecord[] = [];
  private _lastReport?: ExperimentReport;

  constructor(options: ExperimentReporterOptions = {}) {
    this.options = options;
    this.runId = options.runId ?? options.provenance?.runId ?? defaultRunId();
    this.name = options.name ?? "sdk-test-experiment";
    this.framework = options.framework ?? options.provenance?.framework ?? "custom";
    this._startedAtMs = Date.now();
    this._startedAtIso = options.provenance?.startedAt ?? new Date(this._startedAtMs).toISOString();
  }

  get records(): ReadonlyArray<ExperimentTestRecord> {
    return this._records;
  }

  get lastReport(): ExperimentReport | undefined {
    return this._lastReport;
  }

  record(input: RecordTestInput): ExperimentTestRecord {
    const testId = String(input.testId).trim();
    if (!testId) {
      throw new Error("ExperimentTestReporter.record requires a non-empty testId.");
    }
    const attachment = attachmentFor(testId, input.name, input.file);
    this._lastReport = undefined;

    const mergedInputs: Record<string, unknown> = {
      ...(attachment?.inputs ?? {}),
      ...(input.inputs ?? {}),
    };
    const mergedScores: Record<string, ExperimentTestScore> = {
      ...normalizeScores(attachment?.scores),
      ...normalizeScores(input.scores),
    };
    const mergedMetadata: Record<string, unknown> = {
      ...(attachment?.metadata ?? {}),
      ...(input.metadata ?? {}),
    };
    const provenance: ExperimentTestProvenance = {
      framework: input.provenance?.framework ?? attachment?.provenance?.framework ?? this.framework,
      ...(input.suite ?? input.provenance?.suite ?? attachment?.provenance?.suite
        ? { suite: input.suite ?? input.provenance?.suite ?? attachment?.provenance?.suite }
        : {}),
      ...(input.file ?? input.provenance?.file ?? attachment?.provenance?.file
        ? { file: input.file ?? input.provenance?.file ?? attachment?.provenance?.file }
        : {}),
      ...(input.line !== undefined || input.provenance?.line !== undefined || attachment?.provenance?.line !== undefined
        ? { line: input.line ?? input.provenance?.line ?? attachment?.provenance?.line }
        : {}),
      timestamp: input.provenance?.timestamp ?? attachment?.provenance?.timestamp ?? new Date().toISOString(),
    };

    const rec: ExperimentTestRecord = {
      testId,
      ...(input.rowId ?? attachment?.rowId ? { rowId: input.rowId ?? attachment?.rowId } : {}),
      name: input.name ?? testId,
      status: normalizeStatus(input.status === undefined ? "passed" : input.status),
      inputs: mergedInputs,
      ...(input.output !== undefined
        ? { output: input.output }
        : attachment?.output !== undefined
          ? { output: attachment.output }
          : {}),
      ...(input.expected !== undefined
        ? { expected: input.expected }
        : attachment?.expected !== undefined
          ? { expected: attachment.expected }
          : {}),
      scores: mergedScores,
      ...(input.error !== undefined ? { error: input.error } : {}),
      durationMs: Math.max(0, Number(input.durationMs ?? 0)),
      metadata: mergedMetadata,
      provenance,
    };

    const existingIdx = this._records.findIndex((r) => r.testId === rec.testId);
    if (existingIdx >= 0) {
      this._records[existingIdx] = rec;
    } else {
      this._records.push(rec);
    }
    return rec;
  }

  buildReport(): ExperimentReport {
    const finishedAtMs = Date.now();
    const total = this._records.length;
    let passed = 0;
    let failed = 0;
    let skipped = 0;
    const perEvalValues: Record<string, number[]> = {};
    const allScores: number[] = [];

    for (const r of this._records) {
      if (r.status === "passed") passed += 1;
      else if (r.status === "skipped") skipped += 1;
      else failed += 1;

      for (const [evalName, evalScore] of Object.entries(r.scores)) {
        if (!perEvalValues[evalName]) perEvalValues[evalName] = [];
        if (evalScore.score === null) continue;
        perEvalValues[evalName]!.push(evalScore.score);
        allScores.push(evalScore.score);
      }
    }

    const perEvaluator: Record<string, { meanScore: number | null; count: number }> = {};
    for (const [evalName, vals] of Object.entries(perEvalValues)) {
      perEvaluator[evalName] = {
        meanScore: vals.length > 0 ? vals.reduce((a, b) => a + b, 0) / vals.length : null,
        count: vals.length,
      };
    }

    const report: ExperimentReport = {
      schemaVersion: "1.0",
      runId: this.runId,
      name: this.name,
      framework: this.framework,
      provenance: {
        runId: this.runId,
        framework: this.framework,
        ...(this.options.frameworkVersion ?? this.options.provenance?.frameworkVersion
          ? { frameworkVersion: this.options.frameworkVersion ?? this.options.provenance?.frameworkVersion }
          : {}),
        runtime: this.options.provenance?.runtime ?? "node",
        runtimeVersion: this.options.provenance?.runtimeVersion ?? process.version,
        cwd: this.options.provenance?.cwd ?? process.cwd(),
        startedAt: this._startedAtIso,
        finishedAt: this.options.provenance?.finishedAt ?? new Date(finishedAtMs).toISOString(),
        durationMs: Math.max(0, finishedAtMs - this._startedAtMs),
        ...(this.options.provenance?.gitSha ?? process.env.GITHUB_SHA
          ? { gitSha: this.options.provenance?.gitSha ?? process.env.GITHUB_SHA }
          : {}),
        ...(this.options.provenance?.gitBranch ?? process.env.GITHUB_REF_NAME
          ? { gitBranch: this.options.provenance?.gitBranch ?? process.env.GITHUB_REF_NAME }
          : {}),
        metadata: {
          ...(this.options.provenance?.metadata ?? {}),
          ...(this.options.metadata ?? {}),
        },
      },
      results: this._records.map((r) => ({ ...r })),
      summary: {
        total,
        passed,
        failed,
        skipped,
        errorRate: total > 0 ? failed / total : 0,
        meanScore: allScores.length > 0 ? allScores.reduce((a, b) => a + b, 0) / allScores.length : null,
        perEvaluator,
      },
    };
    this._lastReport = report;
    return report;
  }

  toUploadItems(): Record<string, unknown>[] {
    return this._records.map((r) => ({
      example_id: r.rowId ?? r.testId,
      row_id: r.rowId ?? r.testId,
      status: r.status === "passed" ? "completed" : r.status === "skipped" ? "skipped" : "failed",
      output: r.output,
      ...(r.error !== undefined ? { error: r.error } : {}),
      latency_ms: r.durationMs,
      metadata: {
        test_id: r.testId,
        name: r.name,
        inputs: r.inputs,
        ...(r.expected !== undefined ? { expected: r.expected } : {}),
        provenance: r.provenance,
        run_id: this.runId,
        ...r.metadata,
      },
    }));
  }

  /**
   * The items the server can store: each belongs to a dataset row. A skipped test without a row is left out; any other
   * is refused here, since an upload the server refuses half-way leaves an unused dataset version behind.
   */
  private _uploadableItems(): Record<string, unknown>[] {
    const hasRow = (r: ExperimentTestRecord) => UUID_RE.test((r.rowId ?? "").trim());
    const missing = this._records.filter((r) => !hasRow(r) && r.status !== "skipped");
    if (missing.length > 0) {
      throw new Error(
        `${missing.length} of ${this._records.length} tests have no platform row UUID (first: ${missing[0].name}). ` +
          "Uploaded results are attached to platform dataset rows: record each test's `rowId`, or report without `upload`.",
      );
    }
    return this.toUploadItems().filter((_item, index) => hasRow(this._records[index]));
  }

  writeReport(filePath?: string): string {
    const target = filePath ?? this.options.outputFile;
    if (!target) {
      throw new Error("ExperimentTestReporter.writeReport requires an outputFile path.");
    }
    const report = this._lastReport ?? this.buildReport();
    const resolved = path.resolve(target);
    fs.mkdirSync(path.dirname(resolved), { recursive: true });
    fs.writeFileSync(resolved, `${toJson(report, 2)}\n`, "utf8");
    return resolved;
  }

  async finalize(): Promise<ExperimentReport> {
    const report = this.buildReport();
    const isDryRun = Boolean(this.options.dryRun || this.options.noUpload);
    if (isDryRun) {
      report.uploadResult = {
        preview: true,
        dry_run: true,
        uploaded: false,
        dataset_id: this.options.datasetId ?? null,
        name: this.name,
        item_count: report.results.length,
      };
    } else if (this.options.upload) {
      if (this.options.outputFile) {
        this.writeReport(this.options.outputFile); // kept when the upload fails
      }
      if (!this.options.client || !this.options.datasetId) {
        throw new Error("ExperimentTestReporter upload requires both `client` and `datasetId`.");
      }
      report.uploadResult = await this.options.client.experiments.uploadResults(this._uploadableItems(), {
        datasetId: this.options.datasetId,
        name: this.name,
      });
    }
    if (this.options.outputFile) {
      this.writeReport(this.options.outputFile);
    }
    if (this.options.onReport) {
      await this.options.onReport(report);
    }
    this._lastReport = report;
    return report;
  }
}

export interface VitestTaskLike {
  readonly id?: string;
  readonly name: string;
  readonly fullName?: string;
  readonly type?: string;
  readonly suite?: { readonly name?: string };
  readonly file?: { readonly filepath?: string; readonly name?: string };
  readonly location?: { readonly line?: number };
  readonly meta?: Record<string, unknown>;
  readonly result?: {
    readonly state?: string;
    readonly duration?: number;
    readonly errors?: ReadonlyArray<{ readonly message?: string }>;
  };
  readonly tasks?: ReadonlyArray<VitestTaskLike>;
}

export interface VitestTestCaseLike {
  readonly id?: string;
  readonly name: string;
  readonly fullName?: string;
  readonly module?: { readonly moduleId?: string };
  /** The suite of the test, or its module. */
  readonly parent?: { readonly type?: string; readonly name?: string };
  readonly location?: { readonly line?: number };
  readonly meta?: () => Record<string, unknown>;
  readonly result?: () => {
    readonly state?: string;
    readonly errors?: ReadonlyArray<{ readonly message?: string }>;
  };
  readonly diagnostic?: () => { readonly duration?: number } | undefined;
}

export class VitestExperimentReporter {
  readonly reporter: ExperimentTestReporter;
  private _endedRun?: Promise<ExperimentReport>;

  constructor(options: ExperimentReporterOptions = {}) {
    openAttachmentsDir();
    this.reporter = new ExperimentTestReporter({
      ...options,
      framework: options.framework ?? "vitest",
    });
  }

  onInit(_ctx?: unknown): void {
    // Lifecycle hook compatible with Vitest Reporter interface.
  }

  private _ingestMeta(
    rawMeta?: Record<string, unknown>,
  ): {
    rowId?: string;
    inputs?: Record<string, unknown>;
    output?: unknown;
    expected?: unknown;
    scores?: Record<string, ExperimentScoreInput>;
    metadata?: Record<string, unknown>;
  } {
    if (!rawMeta || typeof rawMeta !== "object") return {};
    const scoped =
      rawMeta.futureagi && typeof rawMeta.futureagi === "object"
        ? (rawMeta.futureagi as Record<string, unknown>)
        : rawMeta;
    return {
      rowId: typeof scoped.rowId === "string" ? scoped.rowId : undefined,
      inputs:
        scoped.inputs && typeof scoped.inputs === "object" && !Array.isArray(scoped.inputs)
          ? (scoped.inputs as Record<string, unknown>)
          : undefined,
      output: scoped.output,
      expected: scoped.expected,
      scores:
        scoped.scores && typeof scoped.scores === "object" && !Array.isArray(scoped.scores)
          ? (scoped.scores as Record<string, ExperimentScoreInput>)
          : undefined,
      metadata:
        scoped.metadata && typeof scoped.metadata === "object" && !Array.isArray(scoped.metadata)
          ? (scoped.metadata as Record<string, unknown>)
          : undefined,
    };
  }

  /** `suites` are the names of the suites around the task, from the outermost to the nearest, without the file. */
  private _collectTask(task: VitestTaskLike, filePath: string | undefined, suites: ReadonlyArray<string>): void {
    if (Array.isArray(task.tasks) && task.tasks.length > 0) {
      const nextSuites = task.type === "suite" ? [...suites, task.name] : suites;
      const nextFile = task.file?.filepath ?? task.file?.name ?? filePath;
      for (const child of task.tasks) {
        this._collectTask(child, nextFile, nextSuites);
      }
      return;
    }
    if (task.type && task.type !== "test" && task.type !== "custom") {
      return;
    }
    const resolvedFile = task.file?.filepath ?? task.file?.name ?? filePath;
    const resolvedSuite = suites[suites.length - 1] ?? (task.suite?.name || undefined);
    const outer = suites.length > 0 || resolvedSuite === undefined ? suites : [resolvedSuite];
    const fullName = task.fullName ?? [...outer, task.name].join(" > ");
    const testId = task.id ?? (resolvedFile ? `${resolvedFile}::${fullName}` : fullName);
    const meta = this._ingestMeta(task.meta);
    const errText = task.result?.errors
      ?.map((e) => e.message)
      .filter((m): m is string => Boolean(m))
      .join("\n");

    this.reporter.record({
      testId,
      name: fullName,
      suite: resolvedSuite,
      file: resolvedFile,
      line: task.location?.line,
      // A test that did not run has no state: skipped, to do, left out by a filter, or after a failed `beforeAll`.
      status: normalizeStatus(task.result?.state),
      durationMs: task.result?.duration ?? 0,
      ...(errText ? { error: errText } : {}),
      ...meta,
    });
  }

  onTestCaseResult(testCase: VitestTestCaseLike): void {
    const res = typeof testCase.result === "function" ? testCase.result() : undefined;
    const diag = typeof testCase.diagnostic === "function" ? testCase.diagnostic() : undefined;
    const metaObj = typeof testCase.meta === "function" ? testCase.meta() : undefined;
    const file = testCase.module?.moduleId;
    const fullName = testCase.fullName ?? testCase.name;
    const testId = testCase.id ?? (file ? `${file}::${fullName}` : fullName);
    const meta = this._ingestMeta(metaObj);
    const errText = res?.errors
      ?.map((e) => e.message)
      .filter((m): m is string => Boolean(m))
      .join("\n");

    this.reporter.record({
      testId,
      name: fullName,
      suite: testCase.parent?.type === "suite" ? testCase.parent.name : undefined,
      file,
      line: testCase.location?.line,
      status: normalizeStatus(res?.state),
      durationMs: diag?.duration ?? 0,
      ...(errText ? { error: errText } : {}),
      ...meta,
    });
  }

  /** Vitest 1 and 2 end a run with this call. Vitest 3 makes it after `onTestRunEnd`, for the same run. */
  async onFinished(files: ReadonlyArray<VitestTaskLike> = []): Promise<ExperimentReport> {
    const ended = this._endedRun;
    if (ended) {
      this._endedRun = undefined;
      return ended;
    }
    for (const fileTask of files) {
      const file = fileTask.file?.filepath ?? fileTask.name;
      for (const task of fileTask.tasks ?? [fileTask]) this._collectTask(task, file, []);
    }
    return this.reporter.finalize();
  }

  async onTestRunEnd(): Promise<ExperimentReport> {
    this._endedRun = this.reporter.finalize();
    return this._endedRun;
  }

  getReport(): ExperimentReport {
    return this.reporter.lastReport ?? this.reporter.buildReport();
  }
}

export interface JestAssertionResultLike {
  readonly fullName: string;
  readonly title: string;
  readonly ancestorTitles?: ReadonlyArray<string>;
  readonly status: string;
  readonly duration?: number | null;
  readonly failureMessages?: ReadonlyArray<string>;
  readonly location?: { readonly line?: number } | null;
}

export interface JestTestResultLike {
  readonly testFilePath: string;
  readonly testResults: ReadonlyArray<JestAssertionResultLike>;
}

export class JestExperimentReporter {
  readonly reporter: ExperimentTestReporter;

  constructor(optionsOrGlobalConfig?: ExperimentReporterOptions | Record<string, unknown>, reporterOptions?: ExperimentReporterOptions) {
    openAttachmentsDir();
    // Jest invokes `new CustomReporter(globalConfig, reporterOptions)` while direct callers pass `new JestExperimentReporter(options)`.
    const opts = reporterOptions ?? (optionsOrGlobalConfig as ExperimentReporterOptions | undefined) ?? {};
    this.reporter = new ExperimentTestReporter({
      ...opts,
      framework: opts.framework ?? "jest",
    });
  }

  onRunStart(_results?: unknown, _options?: unknown): void {
    // Lifecycle hook compatible with Jest Reporter interface.
  }

  onTestResult(_test: unknown, testResult: JestTestResultLike): void {
    const file = testResult.testFilePath;
    for (const assertion of testResult.testResults ?? []) {
      const suite = assertion.ancestorTitles?.length ? assertion.ancestorTitles.join(" > ") : undefined;
      const fullName = assertion.fullName || assertion.title;
      const testId = file ? `${file}::${fullName}` : fullName;
      const errText = assertion.failureMessages?.length ? assertion.failureMessages.join("\n") : undefined;

      this.reporter.record({
        testId,
        name: fullName,
        suite,
        file,
        line: assertion.location?.line,
        status: normalizeStatus(assertion.status),
        durationMs: assertion.duration ?? 0,
        ...(errText ? { error: errText } : {}),
      });
    }
  }

  async onRunComplete(): Promise<ExperimentReport> {
    return this.reporter.finalize();
  }

  getReport(): ExperimentReport {
    return this.reporter.lastReport ?? this.reporter.buildReport();
  }
}

export function createVitestExperimentReporter(
  options?: ExperimentReporterOptions,
): VitestExperimentReporter {
  return new VitestExperimentReporter(options);
}

export function createJestExperimentReporter(
  options?: ExperimentReporterOptions,
): JestExperimentReporter {
  return new JestExperimentReporter(options);
}
