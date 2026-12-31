// Hand-written additions to `client.evals`.
//
// Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
// regeneration. The generated methods live in `./base`.
//
//   export class Datasets extends DatasetsResource {
//     async getByName(name: string) {
//       ...                                              // compose generated methods, or
//       return this._t.raw("GET", "/some/path/", {});    // call an endpoint the catalog lacks
//     }
//   }
//
// `scoreTraces` composes generated methods only: the template list, the custom eval config list
// and create, the eval task create and get, and the trace detail read.
//
//   const scores = await client.evals.scoreTraces({ project: "my-app", traceIds, evalTemplate: "is_json" });

import { APIError, isRecord } from "../errors";
import type * as models from "../models";
import type { RequestOptions } from "../transport";
import { EvalsResource, ProjectsResource, TracesResource } from "./base";
import {
  declaredInputs, defaultSettings, evaluatorSettings, getsWholeRow, givenTwice, inputsWithoutDefault, inputsWithValue, inputWarnings, misplacedConfig, quoted,
  settingsWithSource, settingWarnings, spanContexts, written,
} from "../eval-inputs";
import { EvalRunError, type EvalRunParams, type EvalRunResult, runDatasetEvals, templateInputs } from "./dataset-evals";

/** What `client.evals.scoreTraces` takes. */
export interface ScoreTracesParams {
  /** Trace ids as your tracer printed them (32 hex) or as the API returns them (UUID). At least one; duplicates are scored once. */
  traceIds: string[];
  /** Eval template name, e.g. "is_json" (exact name match). */
  evalTemplate: string;
  /** Project id (UUID) or the project name you passed to `register({ projectName })`. */
  project: string;
  /**
   * Template input -> span field path, e.g. `{ text: "output.value" }`. Default: built from the template's
   * required keys, or the parameters of a code evaluator (`text`, `output`, `response`, `answer`, `actual_output`
   * read `output.value`; `input`, `query`, `question`, `prompt` read `input.value`); any other one that the template
   * needs must be mapped. A parameter of your own evaluator with one of these names and a text default, e.g.
   * `text = ""`, reads the span too, with a warning. One with a number or boolean default keeps the default.
   */
  mapping?: Record<string, string>;
  /** Template runtime config. Default `{}`. */
  config?: Record<string, unknown>;
  /** Judge model for LLM templates; default null. */
  model?: string | null;
  /** Config name in the project. Default: the template name. */
  configName?: string;
  /** Default true: wait for each trace's result. false: return the task handle. */
  wait?: boolean;
  /** Wait budget in milliseconds (default 120 000). */
  timeoutMs?: number;
  /** Time between result reads in milliseconds (default 2 000). */
  pollIntervalMs?: number;
}

/** `completed`: a result row exists. `pending`: none yet. `failed`: the evaluation errored or was skipped, or its task failed. */
export type TraceScoreStatus = "completed" | "pending" | "failed";

/** One trace's result for the eval `scoreTraces` ran. */
export interface TraceScore {
  /** The trace id as the API stores it (UUID form). */
  traceId: string;
  /** The root span that was scored. */
  spanId: string | null;
  /** The eval's name on the trace (the config name). */
  evalName: string;
  /** The custom eval config the task ran. */
  configId: string;
  /** The eval task that scores these traces. */
  taskId: string;
  status: TraceScoreStatus;
  /** The Evals-tab row's result as sent (e.g. "Passed", or a boolean); null when pending or failed. */
  result: unknown;
  /** Numeric score when the row carries one, else null. */
  score: number | null;
  /** true/false for pass/fail results, else null. */
  passed: boolean | null;
  /** The server's error text when failed, else null. */
  error: string | null;
}

/** The eval task `scoreTraces({ wait: false })` started, with readers for its per-trace results. */
export interface ScoreTracesTask {
  taskId: string;
  configId: string;
  templateId: string;
  projectId: string;
  /** The config name, as the results report it. */
  evalName: string;
  /** The scored trace ids, in UUID form and input order. */
  traceIds: string[];
  /** The root span scored in each trace, in the same order. */
  spanIds: string[];
  /** Read the current per-trace results once (no waiting). */
  results(options?: RequestOptions): Promise<TraceScore[]>;
  /** Poll until every trace is completed or failed, or the timeout passes; traces still without a result come back `pending`. */
  wait(opts?: { timeoutMs?: number; pollIntervalMs?: number }, options?: RequestOptions): Promise<TraceScore[]>;
}

/** `scoreTraces` refused its arguments or could not resolve a name or trace. The message names ids and names only. */
export class ScoreTracesError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ScoreTracesError";
  }
}

type Json = Record<string, unknown>;

const DEFAULT_TIMEOUT_MS = 120_000;
const DEFAULT_POLL_MS = 2_000;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const HEX32 = /^[0-9a-f]{32}$/i;
const OUTPUT_KEYS = new Set(["text", "output", "response", "answer", "actual_output"]);
const INPUT_KEYS = new Set(["input", "query", "question", "prompt"]);
// A trace read that answers these counts as "no result yet": the trace or its rows are still being ingested.
const READBACK_LAG = new Set([400, 404, 503]);
const BUSY_ROW = new Set(["pending", "running"]);
// A margin around the root spans' start times for the task's date range (half-open on the server).
const DATE_MARGIN_MS = 60_000;
// Project name lookups read up to PROJECT_PAGES pages of PROJECT_PAGE_SIZE substring matches.
const PROJECT_PAGE_SIZE = 100;
const PROJECT_PAGES = 50;

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));
const clockMs = () => new Date().getTime();

/** A trace id in the API's UUID form, or a `ScoreTracesError` naming it. */
function traceUuid(id: unknown): string {
  if (typeof id === "string" && UUID.test(id)) {
    return id.toLowerCase();
  }
  if (typeof id === "string" && HEX32.test(id)) {
    const hex = id.toLowerCase();
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  throw new ScoreTracesError(`trace id ${JSON.stringify(String(id))} is not a trace id: pass 32 hex characters or a UUID`);
}

function checkTiming(timeoutMs: unknown, pollIntervalMs: unknown): void {
  for (const [name, value] of [["timeoutMs", timeoutMs], ["pollIntervalMs", pollIntervalMs]] as const) {
    if (value !== undefined && !(typeof value === "number" && value > 0)) {
      throw new ScoreTracesError(`${name} must be a positive number of milliseconds`);
    }
  }
}

function nonEmpty(value: unknown): value is string {
  return typeof value === "string" && value.trim() !== "";
}

/** Validates the arguments before any request; returns the deduplicated UUID trace ids. */
function checkParams(params: ScoreTracesParams): string[] {
  if (!isRecord(params)) {
    throw new ScoreTracesError("scoreTraces takes { traceIds, evalTemplate, project }");
  }
  if (!Array.isArray(params.traceIds) || params.traceIds.length === 0) {
    throw new ScoreTracesError("traceIds must list at least one trace id");
  }
  const traceIds = [...new Set(params.traceIds.map(traceUuid))];
  if (!nonEmpty(params.evalTemplate)) {
    throw new ScoreTracesError("evalTemplate must be an eval template name");
  }
  if (!nonEmpty(params.project)) {
    throw new ScoreTracesError("project must be a project id or name");
  }
  if (params.mapping !== undefined) {
    if (!isRecord(params.mapping)) {
      throw new ScoreTracesError("mapping must be an object of template input -> span field path");
    }
    for (const [key, path] of Object.entries(params.mapping)) {
      // The server drops empty paths on save, so an empty one would not match the stored config on the next call.
      if (!nonEmpty(path)) {
        throw new ScoreTracesError(`mapping.${key} must be a span field path string, e.g. "output.value"; leave out inputs you do not map`);
      }
    }
  }
  if (params.config !== undefined && !isRecord(params.config)) {
    throw new ScoreTracesError("config must be an object");
  }
  if (params.model !== undefined && params.model !== null && typeof params.model !== "string") {
    throw new ScoreTracesError("model must be a model name or null");
  }
  if (params.configName !== undefined && !nonEmpty(params.configName)) {
    throw new ScoreTracesError("configName must be a config name");
  }
  checkTiming(params.timeoutMs, params.pollIntervalMs);
  return traceIds;
}

/** Same keys and the same path for each (key order aside). */
function sameMapping(stored: unknown, wanted: Record<string, string>): boolean {
  const have = isRecord(stored) ? stored : {};
  const keys = Object.keys(wanted);
  return Object.keys(have).length === keys.length && keys.every((key) => have[key] === wanted[key]);
}

/** Every runtime setting the caller gave has the same value in the stored config (the server may add defaults). */
function sameConfig(stored: unknown, wanted: Record<string, unknown>): boolean {
  const have = isRecord(stored) ? stored : {};
  const isSame = (one: unknown, other: unknown) => JSON.stringify(one ?? null) === JSON.stringify(other ?? null);
  const params = paramsOf(stored);
  return Object.entries(wanted).every(([key, value]) =>
    // The server adds the defaults of the other settings to params.
    key === "params" && isRecord(value) ? Object.entries(value).every(([name, asked]) => isSame(params[name], asked)) : isSame(have[key], value));
}

/** The config `scoreTraces` reuses or creates; `config` and `model` are checked on reuse only when the caller gave them. */
interface ConfigWant {
  projectId: string;
  templateId: string;
  name: string;
  mapping: Record<string, string>;
  config?: Record<string, unknown>;
  model?: string | null;
  /** The warnings about what the code does not get, for the config that is `stored` already, or for a new one. */
  notes?: (stored?: unknown) => string[];
  /** The params that a new config has as null, so that the platform does not fill in an old default. */
  nulls?: readonly string[];
}

const paramsOf = (config: unknown): Record<string, unknown> => (isRecord(config) && isRecord(config.params) ? config.params : {});

/** Says what the code does not get with the config of `want`, which is `stored` already or is new. */
function warnOfConfig(want: ConfigWant, stored?: unknown): void {
  for (const note of want.notes?.(stored) ?? []) {
    console.warn(`${note} The scoring config "${want.name}" exists now and stays as it is, so pass a new configName with any change.`);
  }
}

/** The mapping to paste when `missing` have no value. */
const mappingWith = (mapping: Record<string, string>, missing: readonly string[]): string =>
  `Pass mapping: ${written({ ...mapping, ...Object.fromEntries(missing.map((key) => [key, "<span attribute>"])) })}, for example with "input.value".`;

/** The default mapping for a template's required keys. */
function defaultMapping(template: string, requiredKeys: unknown[]): Record<string, string> {
  const mapping: Record<string, string> = {};
  const unknown: string[] = [];
  for (const key of requiredKeys) {
    if (typeof key !== "string" || key === "") continue;
    if (OUTPUT_KEYS.has(key)) mapping[key] = "output.value";
    else if (INPUT_KEYS.has(key)) mapping[key] = "input.value";
    else unknown.push(key);
  }
  if (unknown.length > 0) {
    throw new ScoreTracesError(
      `eval template "${template}" needs inputs ${unknown.join(", ")}. ${mappingWith(mapping, unknown)}`,
    );
  }
  return mapping;
}

function spanOf(node: unknown): Json {
  return isRecord(node) && isRecord(node.observation_span) ? node.observation_span : {};
}

/**
 * The trace's root span: the top-level one without a parent span, else the first top-level one (a trace
 * whose first span has a parent in another service, or whose root is not stored yet).
 */
function rootSpan(detail: models.TraceDetailResult | null | undefined): Json | null {
  const spans = (detail?.observation_spans ?? []).map(spanOf).filter((span) => nonEmpty(span.id));
  return spans.find((span) => !span.parent_span_id) ?? spans[0] ?? null;
}

/** The node for `spanId` anywhere in the span tree. */
function findNode(nodes: unknown, spanId: string): Json | null {
  for (const node of Array.isArray(nodes) ? nodes : []) {
    if (!isRecord(node)) continue;
    if (spanOf(node).id === spanId) return node;
    const child = findNode(node.children, spanId);
    if (child) return child;
  }
  return null;
}

/** A timestamp in milliseconds; one without a zone is UTC, as the API reports times. */
function instant(value: unknown): number {
  if (typeof value !== "string" || value === "") return NaN;
  const iso = value.replace(" ", "T");
  return Date.parse(/(?:z|[+-]\d\d:?\d\d)$/i.test(iso) ? iso : `${iso}Z`);
}

/** `[earliest - margin, latest + margin]` when every start time parses, else undefined. */
function dateRange(startTimes: unknown[]): [string, string] | undefined {
  const times = startTimes.map(instant);
  if (times.length === 0 || times.some(Number.isNaN)) return undefined;
  return [new Date(Math.min(...times) - DATE_MARGIN_MS).toISOString(), new Date(Math.max(...times) + DATE_MARGIN_MS).toISOString()];
}

function verdict(result: unknown): boolean | null {
  if (typeof result === "boolean") return result;
  if (typeof result !== "string") return null;
  const word = result.trim().toLowerCase();
  if (word === "pass" || word === "passed") return true;
  if (word === "fail" || word === "failed") return false;
  return null;
}

/** A root-span eval row for this config, read the way the Evals tab shows it. */
function fromRow(base: TraceScore, row: Json | undefined): TraceScore {
  if (!row) return base;
  const named = { ...base, evalName: nonEmpty(row.eval_name) ? row.eval_name : base.evalName };
  if (BUSY_ROW.has(String(row.status))) return named;
  if (row.error === true || row.status === "errored") {
    return { ...named, status: "failed", error: nonEmpty(row.explanation) ? row.explanation : "evaluation errored" };
  }
  if (row.skipped === true || row.status === "skipped") {
    return { ...named, status: "failed", error: nonEmpty(row.skipped_reason) ? `skipped: ${row.skipped_reason}` : "skipped" };
  }
  const result = row.result ?? null;
  return { ...named, status: "completed", result, score: typeof row.score === "number" ? row.score : null, passed: verdict(result) };
}

/** The ids `scoreTraces` resolved, and the readers its results come from. */
interface Scoring {
  evals: Evals;
  traces: TracesResource;
  projectId: string;
  configId: string;
  taskId: string;
  evalName: string;
  traceIds: string[];
  spanIds: string[];
  /** Each root span's rows for this config before the task started (rows from earlier runs). */
  before: Json[][];
}

/** This config's rows on the span, from a trace detail read. */
function configRows(detail: models.TraceDetailResult | null | undefined, spanId: string, configId: string): Json[] {
  const rows = findNode(detail?.observation_spans, spanId)?.eval_scores;
  return (Array.isArray(rows) ? rows : []).filter(
    (row): row is Json => isRecord(row) && (row.eval_config_id === configId || row.custom_eval_config_id === configId),
  );
}

const rowKey = (row: Json) =>
  JSON.stringify([row.status, row.result, row.score, row.explanation, row.error, row.skipped, row.skipped_reason]);

/**
 * The rows this task added: the span's rows minus the ones read before the task started. A trace's rows
 * carry no task id, and a repeat run adds a row next to the earlier run's, so earlier rows are set aside.
 */
function newRows(rows: Json[], before: Json[]): Json[] {
  const earlier = new Map<string, number>();
  for (const row of before) earlier.set(rowKey(row), (earlier.get(rowKey(row)) ?? 0) + 1);
  return rows.filter((row) => {
    const left = earlier.get(rowKey(row)) ?? 0;
    if (left > 0) earlier.set(rowKey(row), left - 1);
    return left === 0;
  });
}

async function readTrace(s: Scoring, index: number, options: RequestOptions | undefined): Promise<TraceScore> {
  const traceId = s.traceIds[index];
  const spanId = s.spanIds[index];
  const base: TraceScore = { traceId, spanId, evalName: s.evalName, configId: s.configId, taskId: s.taskId, status: "pending", result: null, score: null, passed: null, error: null };
  let detail: models.TraceDetailResult;
  try {
    detail = await s.traces.get(traceId, { project_id: s.projectId }, options);
  } catch (error) {
    if (error instanceof APIError && READBACK_LAG.has(error.status)) return base;
    throw error;
  }
  const mine = newRows(configRows(detail, spanId, s.configId), s.before[index] ?? []);
  return fromRow(base, mine.find((row) => !BUSY_ROW.has(String(row.status))) ?? mine[0]);
}

/** One round: every trace's row, then the task's status when a trace is still pending. */
async function readScores(s: Scoring, options: RequestOptions | undefined): Promise<TraceScore[]> {
  const scores: TraceScore[] = [];
  for (let i = 0; i < s.traceIds.length; i++) {
    scores.push(await readTrace(s, i, options));
  }
  if (scores.some((score) => score.status === "pending")) {
    const task = await s.evals.tasks.get(s.taskId, options);
    if (task?.status === "failed") {
      return scores.map((score) => (score.status === "pending" ? { ...score, status: "failed", error: "eval task failed" } : score));
    }
  }
  return scores;
}

async function waitScores(s: Scoring, timeoutMs: number, pollIntervalMs: number, options: RequestOptions | undefined): Promise<TraceScore[]> {
  const deadline = clockMs() + timeoutMs;
  for (;;) {
    const scores = await readScores(s, options);
    if (!scores.some((score) => score.status === "pending") || clockMs() + pollIntervalMs > deadline) {
      return scores;
    }
    await sleep(pollIntervalMs);
  }
}

/** `client.evals`: every generated `evals.*` method, plus the hand-written additions in this file. */
export class Evals extends EvalsResource {
  /** Attach missing templates and return a complete snapshot of scores, or a pending/failed status. */
  run(params: EvalRunParams, options?: RequestOptions): Promise<EvalRunResult> {
    return runDatasetEvals(this._t, this, params, options);
  }

  /**
   * Score traces with an eval template in one call: finds the template by name, gets or creates the
   * project's eval config for it (named `configName`, default the template name), starts a historical
   * eval task on exactly those traces' root spans, and waits for each trace's result.
   *
   * Resolves to one `TraceScore` per trace, in input order; a trace still without a result when
   * `timeoutMs` passes comes back `pending` (no error). With `wait: false` it resolves to the task
   * handle as soon as the task exists; read it later with `task.results()` or `task.wait()`.
   *
   * Calling it again with the same template, project and mapping reuses the config. A config of the
   * same name with another mapping is a `ScoreTracesError`: pass a different `configName`.
   */
  scoreTraces(params: ScoreTracesParams & { wait: false }, options?: RequestOptions): Promise<ScoreTracesTask>;
  scoreTraces(params: ScoreTracesParams & { wait?: true }, options?: RequestOptions): Promise<TraceScore[]>;
  scoreTraces(params: ScoreTracesParams, options?: RequestOptions): Promise<TraceScore[] | ScoreTracesTask>;
  async scoreTraces(params: ScoreTracesParams, options?: RequestOptions): Promise<TraceScore[] | ScoreTracesTask> {
    const traceIds = checkParams(params);
    const traces = new TracesResource(this._t);
    const projectId = await this.scoringProject(params.project, options);
    const templateId = await this.scoringTemplate(params.evalTemplate, options);
    const checked = await this.scoringMapping(params, templateId, options);
    const evalName = params.configName ?? params.evalTemplate;
    const want: ConfigWant = { ...checked, projectId, templateId, name: evalName, config: params.config, model: params.model };
    const configId = (await this.findScoringConfig(want, options)) ?? (await this.createScoringConfig(want, options));

    const spanIds: string[] = [];
    const startTimes: unknown[] = [];
    const before: Json[][] = [];
    for (const traceId of traceIds) {
      const { root, detail } = await this.scoringRoot(traces, traceId, projectId, options);
      spanIds.push(String(root.id));
      startTimes.push(root.start_time);
      before.push(configRows(detail, String(root.id), configId));
    }
    const range = dateRange(startTimes);
    const created = await this.tasks.create(
      {
        project: projectId,
        name: `Score ${params.evalTemplate} on ${traceIds.length} trace(s)`,
        run_type: "historical",
        row_type: "spans",
        sampling_rate: 100,
        spans_limit: spanIds.length,
        evals: [configId],
        filters: { trace_id: traceIds, span_id: spanIds, ...(range ? { date_range: range } : {}) },
      },
      options,
    );
    if (!nonEmpty(created?.id)) {
      throw new ScoreTracesError(`the eval task for config ${configId} was created without an id`);
    }

    const scoring: Scoring = { evals: this, traces, projectId, configId, taskId: created.id, evalName, traceIds, spanIds, before };
    const defaults = { timeoutMs: params.timeoutMs ?? DEFAULT_TIMEOUT_MS, pollIntervalMs: params.pollIntervalMs ?? DEFAULT_POLL_MS };
    const task: ScoreTracesTask = {
      taskId: created.id,
      configId,
      templateId,
      projectId,
      evalName,
      traceIds: [...traceIds],
      spanIds: [...spanIds],
      results: (readOptions?: RequestOptions) => readScores(scoring, readOptions),
      wait: async (opts, readOptions) => {
        checkTiming(opts?.timeoutMs, opts?.pollIntervalMs);
        return waitScores(scoring, opts?.timeoutMs ?? defaults.timeoutMs, opts?.pollIntervalMs ?? defaults.pollIntervalMs, readOptions);
      },
    };
    return params.wait === false ? task : task.wait(undefined, options);
  }

  /** A project id as given, or the id of the one observe project with that exact name. */
  private async scoringProject(project: string, options: RequestOptions | undefined): Promise<string> {
    if (UUID.test(project)) return project.toLowerCase();
    // The name filter matches substrings, so read every page of matches and keep the exact names.
    const projects = new ProjectsResource(this._t);
    const ids: string[] = [];
    for (let pageNumber = 0; pageNumber < PROJECT_PAGES; pageNumber++) {
      const page = await projects.list({ name: project, project_type: "observe", page_number: pageNumber, page_size: PROJECT_PAGE_SIZE }, options);
      const rows = isRecord(page) && Array.isArray(page.projects) ? page.projects : [];
      for (const row of rows) {
        if (isRecord(row) && row.name === project && nonEmpty(row.id)) ids.push(String(row.id));
      }
      if (rows.length < PROJECT_PAGE_SIZE) break;
    }
    if (ids.length !== 1) {
      throw new ScoreTracesError(
        ids.length === 0 ? `project "${project}" not found; pass the project id or the exact project name` : `${ids.length} projects are named "${project}"; pass the project id`,
      );
    }
    return ids[0];
  }

  /** The id of the template with exactly this name; with several, the first the user owns, else the first. */
  private async scoringTemplate(name: string, options: RequestOptions | undefined): Promise<string> {
    const page = await this.templates.list({ search: name, page_size: 100, owner_filter: "all", filters: { names: [name] } }, options);
    const matches = (page?.items ?? []).filter((item): item is models.EvalTemplateListItem => item?.name === name && nonEmpty(item.id));
    const pick = matches.find((item) => item.owner === "user") ?? matches[0];
    if (!pick) {
      throw new ScoreTracesError(`eval template "${name}" not found; template names match exactly (see client.evals.templates.list)`);
    }
    return String(pick.id);
  }

  /** The mapping to score spans with. An input without a value is an error, or a warning when it may not be needed. */
  private async scoringMapping(
    { evalTemplate: name, mapping, config }: ScoreTracesParams,
    templateId: string,
    options: RequestOptions | undefined,
  ): Promise<Pick<ConfigWant, "mapping" | "notes" | "nulls">> {
    try {
      const template = (await this.templates.get(templateId, options)) ?? {};
      const inputs = await templateInputs(this._t, templateId, undefined, template, options);
      const defaults = evaluatorSettings(template);
      const isSystem = template.owner === "system";
      const isDeclared = declaredInputs(template) !== undefined;
      const isCode = !isDeclared && !isSystem;
      const listed = isCode && inputs ? [...inputs.names, ...inputs.settings.keys(), ...(inputs.otherNames ?? [])] : [];
      const misplaced = misplacedConfig(name, config ?? {}, { values: new Set([...defaults.keys(), ...listed]), isSystem, isForSpans: true });
      if (!inputs) return { mapping: mapping ?? {}, notes: () => misplaced };
      if (!mapping && isDeclared) return { mapping: defaultMapping(name, [...inputs.names]), notes: () => misplaced };

      const isInSpan = (key: string) => OUTPUT_KEYS.has(key) || INPUT_KEYS.has(key);
      const asked = paramsOf(config);
      const given = inputsWithValue(template, config);
      let complete = mapping ?? defaultMapping(name, inputs.names.filter((key) => isInSpan(key) && !given.has(key)));
      const spanNotes: string[] = [];
      if (!getsWholeRow(template.config, config)) {
        const settings = defaultSettings(inputs, template, complete, config).filter(isInSpan);
        if (settings.length > 0) {
          const taken = settings.filter((key) => !mapping && inputs.settings.get(key)?.isText);
          spanNotes.push(settingsWithSource(name, taken, settings.filter((key) => !taken.includes(key)), "span field", inputs));
          complete = { ...complete, ...defaultMapping(name, taken) };
        }
        const missing = inputs.names.filter((key) => !Object.hasOwn(complete, key) && inputs.required.has(key) && !inputs.optional.has(key) && !given.has(key));
        if (missing.length > 0) {
          throw new ScoreTracesError(`eval template "${name}" needs a value for ${quoted(missing)}. ${mappingWith(complete, missing)}`);
        }
      }

      // The platform fills in the default of a setting that is an input now. A null takes it away in a new config.
      const nulls = isCode ? inputsWithoutDefault(inputs).filter((key) => defaults.get(key) != null && !Object.hasOwn(asked, key)) : [];
      const notes = (stored?: unknown) => {
        const held = stored ?? config;
        return [
          ...spanNotes, ...misplaced, ...(isSystem ? [] : givenTwice(complete, asked)),
          ...inputWarnings(name, inputs, {
            mapping: complete, given: inputsWithValue(template, held), isMappedByCall: mapping !== undefined, isDeclared, isForSpans: true,
            isRowGiven: getsWholeRow(template.config, held), spanContexts: spanContexts(template.config, held),
            canPass: (key: string) => isCode && (!defaults.size || defaults.has(key)),
          }),
          ...(isSystem ? [] : settingWarnings(name, inputs, {
            mapping: complete, params: paramsOf(held), asked, defaults, areDefaultsFilled: stored === undefined, isStoredDefault: () => true, isForSpans: true,
            hasOldVersions: (template.version_count ?? 0) > 1,
          })),
        ];
      };
      return { mapping: complete, notes, nulls };
    } catch (error) {
      if (!mapping || !(error instanceof APIError || error instanceof EvalRunError)) throw error;
      console.warn(`The mapping for '${name}' could not be checked: ${error.message}`);
      return { mapping };
    }
  }

  /** The id of this project's config with this name and template, or null; the same name with another mapping is an error. */
  private async findScoringConfig(
    want: ConfigWant,
    options: RequestOptions | undefined,
  ): Promise<string | null> {
    const extraQuery = { ...options?.extraQuery, project_id: want.projectId, eval_template_id: want.templateId, name: want.name };
    for await (const row of this.configs.list({ limit: 100 }, { ...options, extraQuery })) {
      if (row?.name !== want.name || row.project !== want.projectId || row.eval_template !== want.templateId || !nonEmpty(row.id)) continue;
      const differs = !sameMapping(row.mapping, want.mapping)
        ? "mapping"
        : want.model !== undefined && (row.model ?? null) !== want.model
          ? "model"
          : want.config !== undefined && !sameConfig(row.config, want.config)
            ? "config"
            : null;
      if (differs) {
        throw new ScoreTracesError(`config "${want.name}" exists in project ${want.projectId} with a different ${differs}; pass configName to use another config`);
      }
      warnOfConfig(want, row.config ?? {});
      return row.id;
    }
    return null;
  }

  /** Creates the config; when the create is refused (400) because another caller made it first, adopts that one. */
  private async createScoringConfig(
    want: ConfigWant,
    options: RequestOptions | undefined,
  ): Promise<string> {
    let created: models.EvalsConfigsCreateResult;
    const nulls = Object.fromEntries((want.nulls ?? []).map((key) => [key, null]));
    const config = want.nulls?.length ? { ...want.config, params: { ...paramsOf(want.config), ...nulls } } : want.config ?? {};
    try {
      created = await this.configs.create(
        { eval_template: want.templateId, project: want.projectId, name: want.name, mapping: want.mapping, config, model: want.model ?? null },
        options,
      );
    } catch (error) {
      const winner = error instanceof APIError && error.status === 400 ? await this.findScoringConfig(want, options) : null;
      if (winner) return winner;
      throw error;
    }
    if (!nonEmpty(created?.id)) {
      throw new ScoreTracesError(`config "${want.name}" was created without an id`);
    }
    warnOfConfig(want);
    return created.id;
  }

  /** The root span (`observation_span`) of a trace in the project, and the trace detail it came from. */
  private async scoringRoot(
    traces: TracesResource,
    traceId: string,
    projectId: string,
    options: RequestOptions | undefined,
  ): Promise<{ root: Json; detail: models.TraceDetailResult }> {
    const missing = () =>
      new ScoreTracesError(`trace ${traceId} not found in project ${projectId}; traces can take a few seconds to appear after export`);
    let detail: models.TraceDetailResult;
    try {
      detail = await traces.get(traceId, { project_id: projectId }, options);
    } catch (error) {
      if (error instanceof APIError && error.status === 404) throw missing();
      throw error;
    }
    const root = rootSpan(detail);
    if (!root) throw missing();
    return { root, detail };
  }
}
