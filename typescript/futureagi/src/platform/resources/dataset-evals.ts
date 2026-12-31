import { isRecord } from "../errors";
import type { DatasetTableColumn, EvalTemplateDetailResponseResult } from "../models";
import type { RequestOptions, Transport } from "../transport";
import {
  codeInputs, declaredInputs, defaultSettings, type EvalInputs, evaluatorSettings, getsWholeRow, givenTwice, inputsWithoutDefault, inputsWithValue, isBlank,
  misplacedConfig, newInputs, NOT_INPUTS, notListed, notTaken, ownCodeTakes, quoted, settingsInPlaceOfNull, settingsWithSource, templateCode,
  valueWarnings, written,
} from "../eval-inputs";
import { DatasetsResource } from "./base";
import type { Evals } from "./evals";

export interface EvalRunParams {
  /** Dataset UUID or exact name. */
  dataset: string;
  /** One or more exact evaluation names. */
  evalTemplates: string | readonly string[];
  /**
   * Input name -> dataset column name or ID, e.g. `{ expected: "answer" }`. Default: each input takes the column with
   * its name. A parameter of your own evaluator with a text default, e.g. `keyword = "cat"`, does so too, with a
   * warning, and has its default without such a column. One with a number or boolean default keeps the default, with a
   * warning when a column has its name: map it to use the column, which reaches the code as text. Replaces the mapping
   * of an evaluation that is attached already, which keeps its other settings.
   */
  mapping?: Record<string, string>;
  /**
   * Settings of the evaluation, e.g. `{ run_config: { pass_threshold: 0.8 } }`. A `mapping` in it works like the
   * parameter. For an evaluation that is attached already, they are saved with it, and it keeps those not named here.
   *
   * `{ config: { code } }` runs that code in place of the code of your evaluator. All that the code takes needs a value
   * then: a column of the same name, `mapping`, or `{ params: { strict: true } }`. Without one the call is refused with
   * the line to write, before anything is changed.
   */
  config?: Record<string, unknown>;
  model?: string;
  wait?: boolean;
  timeoutMs?: number;
  pollIntervalMs?: number;
  /** Override the numeric threshold for this report only, without changing the template. */
  passThreshold?: number;
}

/** The results of a row by evaluation name. */
export interface EvalRowScore {
  rowId: string;
  rowIndex: number;
  scores: Record<string, number | null>;
  results: Record<string, unknown>;
  /** Null without a verdict: `errors` has the reason, or is null when the evaluator skipped the row ("N/A"). */
  passed: Record<string, boolean | null>;
  errors: Record<string, string | null>;
}

/**
 * - `completed`: every evaluation has a result for every row that it did not skip.
 * - `partial`: some results are missing. `rows` has the others, and `error` says where one is missing.
 * - `failed`: there is no result, and `error` says why.
 * - `pending`: the run was not waited for, or had not ended when the time was over.
 */
export type EvalRunStatus = "completed" | "partial" | "failed" | "pending";

/** How many rows passed, failed, have no result, and were skipped. Without rows, each number is 0. */
export interface EvalRunCounts {
  /** Judged as passed. */
  passed: number;
  /** Judged as failed. */
  failed: number;
  /** Not judged, because the evaluation broke or was stopped, or its result cannot be read. */
  noResult: number;
  /** Left out by the evaluator, with the result "N/A". */
  skipped: number;
  pending: number;
  /**
   * `passed` / (`passed` + `failed`), or null when nothing was judged. For a gate, count a missing result as not
   * passed: `passed` / (`totalRows` - `skipped`).
   */
  passRate: number | null;
}

/**
 * The counts of the rows. A row with several evaluations failed when one of them failed. Else it has no result when one
 * of them has none, and it passed when the evaluations that did not skip it passed.
 */
export interface EvalRunSummary extends EvalRunCounts {
  totalRows: number;
  /** `averageScore` is the mean of the rows with a score. */
  perEval: Record<string, EvalRunCounts & { averageScore: number | null }>;
}

export interface EvalRunResult {
  datasetId: string;
  datasetName: string | null;
  evalNames: string[];
  userEvalIds: string[];
  status: EvalRunStatus;
  rows: EvalRowScore[];
  summary: EvalRunSummary;
  /** Why results are missing: the run failed, or had not ended when the time was over, or some rows have none. Else null. */
  error: string | null;
}

export class EvalRunError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "EvalRunError";
  }
}

const RUNNING: ReadonlySet<string> = new Set(["NotStarted", "Queued", "Running", "Processing"]);

interface Metric {
  id: string;
  name: string;
  template_id: string;
  status: string;
  column_id?: string;
  pinned_version_id?: string;
  config?: unknown;
}

function checkedThreshold(raw: unknown, name = "passThreshold"): number {
  const value = typeof raw === "string" && raw.trim() ? Number(raw) : raw;
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0 || value > 1) {
    throw new EvalRunError(`${name} must be between 0 and 1`);
  }
  return value;
}

/** The `config` of a call, checked before anything is changed. */
function checkedConfig(config: unknown): Record<string, unknown> {
  if (config == null) return {};
  if (!isRecord(config)) throw new EvalRunError("config must be an object");
  for (const key of ["run_config", "params", "config", "mapping"]) {
    if (config[key] != null && !isRecord(config[key])) throw new EvalRunError(`config.${key} must be an object`);
  }
  const code = isRecord(config.config) ? config.config.code : undefined;
  if (code != null && (typeof code !== "string" || isBlank(code))) {
    throw new EvalRunError(`config.config.code must be the code as a string${typeof code === "string" ? ", not an empty text" : ""}`);
  }
  const run = isRecord(config.run_config) ? config.run_config : {};
  if (run.pass_threshold != null) checkedThreshold(run.pass_threshold, "config.run_config.pass_threshold");
  if (config.pass_threshold != null) checkedThreshold(config.pass_threshold, "config.pass_threshold");
  return config;
}

async function threshold(
  transport: Transport, metric: Metric, template: EvalTemplateDetailResponseResult,
  override?: number, options?: RequestOptions,
): Promise<number> {
  // Use the raw attachment config; top-level run_config includes synthetic defaults.
  const config = isRecord(metric.config) ? metric.config : {};
  const run = isRecord(config.run_config) ? config.run_config : {};
  const value = override ?? run.pass_threshold ?? config.pass_threshold;
  if (value != null) return checkedThreshold(value);
  const version = await runningVersion(transport, metric.template_id, metric.pinned_version_id, template, options);
  return checkedThreshold(version?.pass_threshold ?? template.pass_threshold ?? 0.5);
}

async function savedVersions(transport: Transport, id: string, options?: RequestOptions): Promise<Record<string, unknown>[]> {
  const data = await transport.raw("GET", "/model-hub/eval-templates/" + encodeURIComponent(id) + "/versions/", {}, options);
  if (!isRecord(data) || data.template_id !== id || !Array.isArray(data.versions)) {
    throw new EvalRunError("Invalid versions for eval template " + id);
  }
  return data.versions.filter(isRecord);
}

/** The version the runner uses, or undefined when it is the template detail itself. */
async function runningVersion(
  transport: Transport, id: string, pin: string | undefined, template: EvalTemplateDetailResponseResult,
  options?: RequestOptions,
): Promise<Record<string, unknown> | undefined> {
  if (!pin && !template.has_unsaved_changes && (template.version_count ?? 0) <= 1) return undefined;
  // The server returns live versions in descending order. A deleted pin
  // falls back to the default, or the newest if none is marked default.
  const versions = (await savedVersions(transport, id, options)).filter(v => v.deleted !== true);
  const version = versions.find(v => pin && String(v.id) === String(pin)) ?? versions.find(v => v.is_default) ?? versions[0];
  if (!version && pin) throw new EvalRunError("Cannot resolve pinned version for eval template " + id);
  return version;
}

interface OwnCode {
  code: string;
  /** Undefined for the language of the evaluator. */
  language?: unknown;
}

/** The code that `config` gives, which runs in place of that of the evaluator. */
function ownCode({ config }: Record<string, unknown>): OwnCode | undefined {
  if (!isRecord(config) || typeof config.code !== "string" || !config.code) return undefined;
  return { code: config.code, language: config.language || config.code_language };
}

/** The inputs of the version that will run, or undefined when nothing tells them. */
export async function templateInputs(
  transport: Transport, id: string, pin: string | undefined, template: EvalTemplateDetailResponseResult,
  options?: RequestOptions,
): Promise<EvalInputs | undefined> {
  const code = templateCode(template);
  const declared = declaredInputs(template);
  if (declared || !code) return declared;
  const version = await runningVersion(transport, id, pin, template, options);
  const saved = isRecord(version?.config_snapshot) ? version.config_snapshot : {};
  return typeof saved.code === "string" && saved.code
    ? codeInputs(saved.code, saved.language)
    : codeInputs(code, template.code_language);
}

type Columns = ReadonlyArray<DatasetTableColumn | null>;

const columnIds = (columns: Columns, name: string): string[] =>
  columns.filter(col => col?.id && col.name === name).map(col => String(col!.id));

/** The caller's mapping with column names replaced by the IDs that the API takes. */
function resolveColumns(columns: Columns, mapping: unknown): Record<string, string> {
  if (!isRecord(mapping)) throw new EvalRunError("mapping must be an object of template input -> dataset column name or ID");
  const known = new Set(columns.map(col => col?.id));
  return Object.fromEntries(Object.entries(mapping).map(([key, value]) => {
    if (typeof value !== "string" || !value.trim()) throw new EvalRunError(`mapping.${key} must be a column name or ID`);
    const column = value.trim();
    // An ID may be missing in the list of columns, and may be followed by a path into the cell.
    if (known.has(column) || /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}/i.test(column)) return [key, column];
    const ids = columnIds(columns, column);
    if (ids.length !== 1) {
      throw new EvalRunError(ids.length
        ? `The dataset has ${ids.length} columns named '${column}' (mapping.${key}); pass the column ID`
        : `The dataset has no column '${column}' (mapping.${key})`);
    }
    return [key, ids[0]];
  }));
}

const isUsedMapping = (inputs: EvalInputs, mapping: Record<string, string>): boolean =>
  Object.keys(mapping).some(key => inputs.anyName || inputs.names.includes(key));

/**
 * The inputs that still need a column: all of them without a mapping, else those it may not leave out. In a mapping that is
 * saved with the evaluation (`isKept`), an input without a default can only be missing when it is new. One with the default
 * None can be left out on purpose, so it takes no column. Those in `given` have a value already.
 */
function openInputs(inputs: EvalInputs, mapping: Record<string, string>, given: ReadonlySet<string>, isKept: boolean): string[] {
  const isMapped = isUsedMapping(inputs, mapping);
  const isNew = (key: string) => isKept && inputs.unsure.has(key) && !inputs.mayBeNone?.has(key);
  return inputs.names.filter(key =>
    !Object.hasOwn(mapping, key) && !given.has(key) && (inputs.required.has(key) || !isMapped || isNew(key)));
}

/** `mapping` with the names of the columns, as a caller writes it. */
const mappedNames = (columns: Columns, mapping: Record<string, string>): Record<string, string> =>
  Object.fromEntries(Object.entries(mapping).map(([key, id]) => [key, columns.find(col => col?.id === id)?.name ?? id]));

/** `gold = None`, or `gold = null` in JavaScript. */
const isNoneByDefault = (inputs: EvalInputs, key: string): boolean =>
  ![inputs.required, inputs.unsure, inputs.withDefault].some(set => set?.has(key));

interface Ways {
  /** Without a value for one of these the call is refused. */
  needed: ReadonlySet<string>;
  /** The default of these is None, so a mapping may leave them out. */
  withNone: string[];
  /** The platform takes a value for this input in params. */
  canPass: (key: string) => boolean;
  /** The evaluator can use the row that `data_injection` hands over. */
  canUseRow: boolean;
  isJavaScript?: boolean;
}

/** Maps the `open` inputs to columns of the same name, and refuses when one of `needed` stays without a value. */
function completeMapping(
  name: string, columns: Columns, open: string[], mapping: Record<string, string>, { needed, withNone, canPass, canUseRow, isJavaScript }: Ways,
): Record<string, string> {
  const complete = { ...mapping };
  const missing: string[] = [];
  for (const key of open) {
    const ids = columnIds(columns, key);
    if (ids.length === 1) complete[key] = ids[0];
    else if (needed.has(key) || (ids.length && needed.size)) missing.push(key);
  }
  if (missing.length) {
    const names = columns.map(col => col?.name).filter((col): col is string => Boolean(col));
    const canLeaveOut = missing.filter(key => withNone.includes(key));
    const none = isJavaScript ? "null" : "None";
    const params = written(Object.fromEntries(missing.map(key => [key, undefined])));
    throw new EvalRunError([
      `Eval template '${name}' needs a value for ${quoted(missing)}, and the dataset has no single column of that name.`,
      `Pass mapping: ${written({ ...mappedNames(columns, complete), ...Object.fromEntries(missing.map(key => [key, "<column>"])) })}` +
        `${missing.every(canPass) ? `, or a value for all rows, config: { params: ${params} }` : ""}` +
        `${canUseRow ? ", or config: { run_config: { data_injection: { full_row: true } } } when it reads the whole row" : ""}.`,
      canLeaveOut.length && `A mapping that leaves out ${quoted(canLeaveOut)} runs with ${none}, the default in the code.`,
      `Columns: ${quoted(names) || "none"}.`,
    ].filter(Boolean).join(" "));
  }
  return complete;
}

/** What decides the values that code in the call runs with. */
interface OwnCodeCall {
  inputs: EvalInputs;
  isWholeRow: boolean;
  columns: Columns;
  /** The mapping of the call, or undefined to keep the one that is `kept` with the evaluation. */
  requested?: Record<string, string>;
  kept: Record<string, string>;
  /** `config.params` of the call, and the same with those that the evaluation has. */
  asked: Record<string, unknown>;
  params: Record<string, unknown>;
  /** The settings of the evaluator, with the defaults that the server fills in. */
  settings: ReadonlyMap<string, unknown>;
  /** Whether the server stored this value as a default of the evaluator, and nobody chose it. */
  isStoredDefault: (key: string, value: unknown) => boolean;
}

/**
 * The mapping for code that the call gives, and which columns it takes without being asked. A wrong guess would be a
 * wrong score, so the call is refused when something that the code takes has no value, and when the platform would run
 * a setting with another value than the default in the code. Only an input that the code compares with None may be
 * missing, with a warning.
 */
function ownCodeMapping(name: string, call: OwnCodeCall): { mapping: Record<string, string>; taken: string[] } {
  const { inputs, columns, requested, kept, asked, params, settings } = call;
  if (!requested && (inputs.isUnreadable || (inputs.anyName && !call.isWholeRow))) {
    throw new EvalRunError(
      `The code in config for '${name}' does not tell all its inputs. Nothing was changed. ` +
        "Pass mapping with each input, or mapping: {} if it needs none.",
    );
  }
  const mapping: Record<string, string> = { ...requested };
  const taken: string[] = [];
  const takesColumn = (key: string): boolean => {
    const ids = columnIds(columns, key);
    const old = Object.hasOwn(kept, key) ? kept[key] : undefined;
    if (!requested && old) {
      mapping[key] = old;
      return true;
    }
    if (ids.length !== 1 || (old && old !== ids[0])) return false;
    mapping[key] = ids[0];
    taken.push(key);
    return true;
  };

  const mayMiss = (key: string) => inputs.optional.has(key) || inputs.mayBeNone?.has(key) === true;
  const missing = inputs.names.filter(key => {
    const isAsked = Object.hasOwn(asked, key) && (asked[key] !== null || !inputs.required.has(key));
    if (Object.hasOwn(mapping, key) || isAsked || (requested && mayMiss(key))) return false;
    const isKeptValue = params[key] != null && (requested || !Object.hasOwn(kept, key));
    return !isKeptValue && !takesColumn(key) && !mayMiss(key);
  });
  const wanted: Record<string, unknown> = {};
  for (const [key, { isText, value }] of inputs.settings) {
    if (Object.hasOwn(mapping, key) || Object.hasOwn(asked, key)) continue;
    const runs = params[key] ?? settings.get(key);
    // A value that somebody chose for the evaluation counts, and one that is only stored as a default does not.
    const isChosen = runs != null && !call.isStoredDefault(key, runs);
    // A cell is a text, so only a text takes the column with its name.
    if (!requested && (Object.hasOwn(kept, key) || (isText && !isChosen)) && takesColumn(key)) continue;
    if (runs == null && inputs.isJavaScript) continue; // the function uses its own default
    if (!isChosen && runs !== value) wanted[key] = value;
  }
  // An evaluator with settings takes no other name in params. A null is not sent then, which is the same.
  const given = Object.keys(asked).filter(key => asked[key] !== null);
  const unknown = settings.size ? [...new Set([...Object.keys(wanted), ...given])].filter(key => !settings.has(key)) : [];
  // The function fails on a value that it does not take.
  const unused = Object.keys(asked).filter(key => asked[key] != null && inputs.accepted && !inputs.accepted.has(key));
  // For an empty text, the server fills in the default of the evaluator.
  const blank = [...inputs.settings.keys()].filter(key =>
    settings.has(key) && !Object.hasOwn(mapping, key) && isBlank({ ...asked, ...wanted }[key]) && !isBlank(settings.get(key)));
  if (!missing.length && !Object.keys(wanted).length && !unused.length && !unknown.length && !blank.length) return { mapping, taken };

  const reasons = [
    missing.length && `needs a ${settings.size && !missing.every(key => settings.has(key)) ? "column" : "column or a value"} for ${quoted(missing)}`,
    Object.keys(wanted).length && `needs a value for ${quoted(Object.keys(wanted))}, because the platform does not use the default in this code`,
    unused.length && `does not take ${quoted(unused)}: leave it out of params`,
  ].filter(Boolean);
  const columnName = (id: string) => columns.find(col => col?.id === id)?.name ?? id;
  const lines: string[] = [];
  if (missing.length) {
    const full = [...Object.keys(mapping), ...missing].map(key => [key, columnName(mapping[key] ?? kept[key] ?? "<column>")]);
    lines.push(`mapping: ${written(Object.fromEntries(full))}`);
  }
  const cannotPass = new Set([...unknown, ...unused, ...blank]);
  if (Object.keys(wanted).some(key => !cannotPass.has(key))) {
    const values = Object.entries({ ...asked, ...wanted }).filter(([key]) => !cannotPass.has(key));
    lines.push(`config: { config: { code }, params: ${written(Object.fromEntries(values))} }`);
  }
  const names = columns.map(col => col?.name).filter((col): col is string => Boolean(col));
  const notPassed = `The platform takes only the settings of the evaluator (${quoted(settings.keys())}) in params, not `;
  const newSettings = unknown.filter(key => inputs.settings.has(key) && !unused.includes(key));
  const noSettings = unknown.filter(key => !inputs.settings.has(key) && !unused.includes(key));
  // A cell reaches the code as text, so "false" would count as true.
  const areTexts = newSettings.every(key => inputs.settings.get(key)?.isText);
  const withNone = missing.filter(key => isNoneByDefault(inputs, key));
  throw new EvalRunError([
    `The code in config for '${name}' ${reasons.join("; it ") || "cannot run with these params"}. Nothing was changed.`,
    lines.length && `Pass ${lines.join(", ")}.`,
    withNone.length && `To run with its default, ${inputs.isJavaScript ? "null" : "None"}, pass config: { config: { code }, params: ${written(Object.fromEntries(withNone.map(key => [key, null])))} }.`,
    newSettings.length && `${notPassed}${quoted(newSettings)}: make a new version of the evaluator with this code and repeat this call, ` +
      `${areTexts ? "map it to a column, " : ""}or write the value into the code.`,
    noSettings.length && `${notPassed}${quoted(noSettings)}: leave it out of params and map it to a column, or write the value into the code.`,
    blank.length && `The platform uses the default of the evaluator for an empty text in params, so write the value of ${quoted(blank)} into the code.`,
    missing.length && `Columns: ${quoted(names) || "none"}.`,
  ].filter(Boolean).join(" "));
}

function mappingOf(config: unknown): Record<string, string> {
  const mapping = isRecord(config) && isRecord(config.mapping) ? config.mapping : {};
  return Object.fromEntries(Object.entries(mapping).filter((entry): entry is [string, string] => Boolean(entry[1])));
}

/** `config` with the settings of `extra`, also inside `run_config` and `params`: the server replaces the whole config. */
function withSettings(config: Record<string, unknown>, extra: Record<string, unknown>): Record<string, unknown> {
  const merged = Object.entries(extra).map(([key, value]) => {
    const old = config[key];
    return [key, isRecord(old) && isRecord(value) ? { ...old, ...value } : value];
  });
  const settings: Record<string, unknown> = { ...config, ...Object.fromEntries(merged) };
  // The threshold in `run_config` counts before this one, so an older one there must not hide it.
  const run = settings.run_config;
  const isHidden = extra.pass_threshold != null && isRecord(run) && run.pass_threshold != null && !(isRecord(extra.run_config) && extra.run_config.pass_threshold != null);
  return isHidden ? { ...settings, run_config: { ...run, pass_threshold: extra.pass_threshold } } : settings;
}

/**
 * `config` without the code that the app stores in an evaluation when it is attached. The platform runs the code of the
 * evaluator, and takes stored code that differs from it for an edit.
 */
function withoutStoredCode(config: Record<string, unknown>): Record<string, unknown> {
  const definition = config.config;
  if (!isRecord(definition) || !Object.hasOwn(definition, "code")) return config;
  return { ...config, config: Object.fromEntries(Object.entries(definition).filter(([key]) => key !== "code")) };
}

function sameMapping(a: Record<string, string>, b: Record<string, string>): boolean {
  const keys = Object.keys(a);
  return keys.length === Object.keys(b).length && keys.every(key => a[key] === b[key]);
}

/** The text of the platform in the first errored cell of each metric, or undefined. */
async function failureReasons(datasets: DatasetsResource, datasetId: string, metrics: Metric[], options?: RequestOptions): Promise<(string | undefined)[]> {
  try {
    const { table } = await datasets.get(datasetId, { page_size: 100, current_page_index: 0 }, options);
    return metrics.map(metric => {
      const cells = (table ?? []).map(row => (row as Record<string, unknown> | null)?.[metric.column_id ?? ""]).filter(isRecord);
      const infos = cells.find(cell => cell.status === "error")?.value_infos;
      const reason = isRecord(infos) ? infos.reason : undefined;
      return typeof reason === "string" && reason.trim() ? reason.trim() : undefined;
    });
  } catch {
    return []; // The state is told without it.
  }
}

/** The result in a cell. Without one it neither passed nor failed; `error` is null when the evaluator skipped the row. */
function parseCell(cell: unknown, limit: number) {
  if (!isRecord(cell) || (cell.status != null && cell.status !== "pass")) {
    return { score: null, result: null, passed: null, error: "Missing or errored evaluation cell" };
  }
  const result = cell.cell_value;
  let value = isRecord(result) ? result.score : result;
  if (typeof value === "string") {
    let text = value.trim().toLowerCase();
    if (text === "n/a") return { score: null, result, passed: null, error: null };
    const choice = /^\{\s*['"]score['"]\s*:\s*([^,]+),\s*['"]choices?['"]\s*:.*\}$/.exec(text);
    if (choice) text = choice[1];
    if (["passed", "pass", "true", "yes"].includes(text)) value = true;
    else if (["failed", "fail", "false", "no"].includes(text)) value = false;
    else if (/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/.test(text)) value = Number(text);
  }
  if (typeof value === "boolean") return { score: Number(value), result, passed: value, error: null };
  if (typeof value === "number" && value >= 0 && value <= 1) {
    return { score: value, result, passed: value >= limit, error: null };
  }
  const given = `The result is ${value}, but evals.run needs a score between 0 and 1`;
  const error = typeof value === "number" && !Number.isNaN(value) ? given : "Unscorable evaluation result";
  return { score: null, result: result ?? null, passed: null, error };
}

/** Counts the rows by what the evaluations `names` say about each of them. */
function countRows(rows: EvalRowScore[], names: string[]): EvalRunCounts {
  const counts = { passed: 0, failed: 0, noResult: 0, skipped: 0, pending: 0 };
  for (const { passed, errors } of rows) {
    if (names.some(name => passed[name] === false)) counts.failed++;
    else if (names.some(name => errors[name] !== null)) counts.noResult++;
    else if (names.some(name => passed[name])) counts.passed++;
    else counts.skipped++;
  }
  const judged = counts.passed + counts.failed;
  return { ...counts, passRate: judged ? Number((counts.passed / judged).toFixed(4)) : null };
}

function summarize(rows: EvalRowScore[], names: string[]): EvalRunSummary {
  const perEval = Object.fromEntries(names.map(name => {
    const values = rows.map(row => row.scores[name]).filter((n): n is number => n != null);
    const averageScore = values.length ? Number((values.reduce((a, b) => a + b, 0) / values.length).toFixed(4)) : null;
    return [name, { ...countRows(rows, [name]), averageScore }];
  }));
  return { totalRows: rows.length, ...countRows(rows, names), perEval };
}

/** The status of a run that has ended, and the text on the rows without a result. */
function outcome(rows: EvalRowScore[], names: string[]): [EvalRunStatus, string | null] {
  const missing = names.flatMap(name => {
    const ids = rows.filter(row => row.errors[name] !== null).map(row => row.rowId);
    const more = ids.length > 5 ? ` and ${ids.length - 5} more` : "";
    return ids.length ? [`'${name}' for ${ids.length} of ${rows.length} rows (${ids.slice(0, 5).join(", ")}${more})`] : [];
  });
  if (!missing.length) return ["completed", null];
  if (rows.some(row => names.some(name => row.passed[name] !== null))) {
    return ["partial", `Some rows have no result: ${missing.join(", ")}. The others are in the result.`];
  }
  return ["failed", `No row has a result: ${missing.join(", ")}.`];
}

export async function runDatasetEvals(
  transport: Transport, evals: Evals, params: EvalRunParams, options?: RequestOptions,
): Promise<EvalRunResult> {
  const { dataset, evalTemplates, timeoutMs = 120000, pollIntervalMs = 2000, passThreshold } = params;
  const names = typeof evalTemplates === "string" ? [evalTemplates] : evalTemplates;
  if (!dataset?.trim() || !Array.isArray(names) || !names.length || names.some(n => typeof n !== "string" || !n.trim())) {
    throw new EvalRunError("Provide a dataset and at least one eval template");
  }
  const evalNames = [...new Set<string>(names.map(n => n.trim()))];
  if (![timeoutMs, pollIntervalMs].every(n => Number.isFinite(n) && n > 0)) throw new EvalRunError("Invalid polling interval or timeout");
  if (passThreshold != null) checkedThreshold(passThreshold);
  const given = checkedConfig(params.config);

  const datasets = new DatasetsResource(transport);
  let datasetId = dataset.toLowerCase();
  let datasetName = null;
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(datasetId)) {
    const ids: string[] = [];
    for await (const row of datasets.list({ search_text: dataset, page_size: 100 }, options)) {
      if (row.name === dataset && row.id) ids.push(row.id);
    }
    if (ids.length !== 1) throw new EvalRunError("Expected one exact dataset match; pass its UUID");
    datasetId = ids[0];
    datasetName = dataset;
  }
  const attached = async () => {
    const response = await datasets.evals.list(datasetId, { eval_type: "user" }, options);
    if (!response.evals) throw new EvalRunError("Missing attached evaluations");
    return response.evals.filter((m): m is Metric => isRecord(m) &&
      typeof m.id === "string" && typeof m.template_id === "string" && typeof m.name === "string");
  };
  const existing = await attached();
  let read: Columns | undefined;
  const columns = async () =>
    (read ??= (await datasets.get(datasetId, { column_config_only: true }, options)).column_config ?? []);
  const requested = params.mapping ?? given.mapping;
  const code = ownCode(given);
  const checks = [];
  for (const name of evalNames) {
    const matches = existing.filter(m => m.name === name);
    if (matches.length > 1) throw new EvalRunError("Ambiguous attached evaluation: " + name);
    const metric = matches[0];
    const evaluatorsNamed = async () => {
      const result = await evals.templates.list({ search: name, page_size: 100, owner_filter: "all", filters: { names: [name] } }, options);
      return result.items?.filter(t => t?.name === name && t.id) ?? [];
    };
    let id = metric?.template_id;
    if (!id) {
      const templates = await evaluatorsNamed();
      const selected = templates.find(t => t?.owner === "user") ?? templates[0];
      if (!selected?.id) throw new EvalRunError("Eval template not found: " + name);
      id = selected.id;
    }
    const template = await evals.templates.get(id, options);
    // The evaluator was renamed, or the evaluation got another name than its evaluator, and the name is that of another one now.
    if (metric && template.name && template.name !== name && (await evaluatorsNamed()).some(t => t?.id !== metric.template_id)) {
      throw new EvalRunError(
        `The evaluation '${name}' attached to this dataset uses the evaluator '${template.name}', not the evaluator named '${name}'. ` +
          `Nothing was run or changed. To run the evaluator named '${name}', attach it to the dataset under another name ` +
          "(client.datasets.evals.add) and pass that name. " +
          `To run the attached evaluation, start it by its ID '${metric.id}' (client.datasets.evals.run).`,
      );
    }
    const current = isRecord(metric?.config) ? metric.config : {};
    const attachedMapping = mappingOf(current);
    if (code && (template.owner === "system" || template.template_type === "composite" || (template.eval_type ?? "code") !== "code")) {
      throw new EvalRunError(`Eval template '${name}' does not run code from config: only a code evaluator of your own does`);
    }
    // An attached evaluation keeps what this call does not name: its mapping, version and other settings.
    // A null in its params left out a setting that earlier code did not take. It says nothing about the code of this call.
    let stored = isRecord(current.params) ? Object.fromEntries(Object.entries(current.params).filter(([, value]) => !code || value !== null)) : undefined;
    let settings = withSettings(stored ? { ...current, params: stored } : current, given);
    const language = code?.language || template.code_language;
    const inputs = code ? codeInputs(code.code, language) : await templateInputs(transport, id, metric?.pinned_version_id, template, options);
    const asked = isRecord(given.params) ? given.params : {};
    const defaults = evaluatorSettings(template);
    // The function fails on every other name. What is stored may belong to earlier code of the evaluator.
    const accepted = template.owner === "system" ? undefined : inputs?.accepted;
    const isTaken = (key: string) => !accepted || accepted.has(key);
    const isUsed = (key: string) => isTaken(key) || Object.hasOwn(asked, key);
    if (isRecord(settings.params) && !Object.keys(settings.params).every(isUsed)) {
      // The server fills in the default of a setting of the evaluator again, unless null is sent for it.
      const values = Object.entries(settings.params).filter(([key]) => isUsed(key) || defaults.has(key));
      settings = { ...settings, params: Object.fromEntries(values.map(([key, value]) => [key, isUsed(key) ? value : null])) };
    }
    // The server prefers a column to a value, so a value of this call takes the place of the column.
    const kept = Object.fromEntries(Object.entries(attachedMapping).filter(([key]) => isTaken(key) && asked[key] == null));
    // The server stores the defaults of the evaluator in an evaluation, where they stay when a later version has others.
    const oldDefaults: ReadonlyMap<string, unknown>[] = [defaults];
    const isOther = (key: string, value?: unknown) =>
      stored?.[key] != null && !Object.hasOwn(asked, key) && stored[key] !== value && stored[key] !== defaults.get(key);
    // The inputs of code, which can have been settings in an earlier version of the evaluator.
    const read = template.owner !== "system" && (code || !declaredInputs(template)) ? inputs : undefined;
    // Code that may read any name can read each stored value.
    const mayRead = read && [...read.names, ...(read.otherNames ?? []), ...(read.anyName && !read.areOthersKnown ? Object.keys(stored ?? {}) : [])];
    const hasOldVersions = (template.version_count ?? 0) > 1;
    if (read && hasOldVersions && ([...read.settings].some(([key, { value }]) => isOther(key, value)) || mayRead?.some(key => !read.settings.has(key) && isOther(key)))) {
      const versions = await savedVersions(transport, id, options);
      oldDefaults.push(...versions.map(version => evaluatorSettings({ config: version.config_snapshot })));
    }
    const isStoredDefault = (key: string, value: unknown) => oldDefaults.some(old => old.has(key) && old.get(key) === value);
    // The platform keeps the default of a setting that is an input now, and fills it in. Nobody chose it, and a null takes it away.
    const isFilledIn = (key: string) =>
      !Object.hasOwn(asked, key) && (stored?.[key] != null ? isStoredDefault(key, stored[key]) : defaults.get(key) != null);
    const notChosen = read ? inputsWithoutDefault(read).filter(isFilledIn) : [];
    if (notChosen.length) {
      stored = stored && Object.fromEntries(Object.entries(stored).filter(([key]) => !notChosen.includes(key)));
      const all = { ...(isRecord(settings.params) ? settings.params : {}), ...Object.fromEntries(notChosen.map(key => [key, null])) };
      settings = { ...settings, params: Object.fromEntries(Object.entries(all).filter(([key]) => !notChosen.includes(key) || defaults.has(key))) };
    }
    const chosen = requested == null ? undefined : resolveColumns(await columns(), requested);
    if (chosen && name === evalNames[0]) {
      const all = await columns();
      const unknown = Object.values(chosen).filter(value => all.length && !all.some(col => col?.id && value.startsWith(String(col.id))));
      if (unknown.length) console.warn(`The mapping has the column ID ${quoted(unknown)}, which the dataset does not have. The code gets no value for it.`);
    }
    const notAccepted = Object.keys(chosen ?? {}).filter(key => !isTaken(key));
    if (notAccepted.length) console.warn(notTaken(name, notAccepted));
    let mapping = chosen ? Object.fromEntries(Object.entries(chosen).filter(([key]) => isTaken(key))) : kept;
    const needsValues = !getsWholeRow(template.config, { ...current, ...settings });
    const isCode = inputs !== undefined && !declaredInputs(template) && inputs.names.length + inputs.settings.size > 0;
    // Code that reads `context["row"]` finds every mapped name there.
    const isListed = (key: string) =>
      !isCode || inputs.names.includes(key) || inputs.settings.has(key) || NOT_INPUTS.has(key) ||
      [...(inputs.otherNames ?? []), ...(inputs.rowKeys ?? [])].includes(key) || inputs.rowKeys?.length === 0;
    // A null of this call says that an input is left out on purpose. The code of an input without a default expects a value.
    const meant = isCode && template.owner !== "system" ? Object.keys(asked).filter(key => asked[key] !== null || !inputs.required.has(key)) : [];
    const valuesOf = (config: unknown) => new Set([...inputsWithValue(template, config), ...meant]);
    // An evaluator with settings takes only their names. One that is an input now stays among them.
    const canPass = (key: string) => isCode && template.owner !== "system" && (!defaults.size || defaults.has(key));
    if (code && inputs) {
      const own = ownCodeMapping(name, {
        inputs, isWholeRow: !needsValues, columns: await columns(),
        requested: chosen && mapping, kept, asked, params: { ...stored, ...asked }, settings: defaults, isStoredDefault,
      });
      mapping = own.mapping;
      if (defaults.size && isRecord(settings.params)) {
        settings = { ...settings, params: Object.fromEntries(Object.entries(settings.params).filter(([key, value]) => value !== null || defaults.has(key))) };
      }
      // The evaluation keeps the language of earlier code.
      const definition = isRecord(settings.config) ? settings.config : {};
      if (String(definition.language || template.code_language || "python").toLowerCase() !== String(language || "python").toLowerCase()) {
        settings = { ...settings, config: { ...definition, language } };
      }
      if (own.taken.length) console.warn(ownCodeTakes(name, own.taken));
    } else if (inputs) {
      const isMapped = Object.keys(mapping).length > 0;
      const open = openInputs(inputs, mapping, valuesOf(settings), chosen === undefined && isCode && template.owner !== "system");
      if (open.length) {
        // An evaluation that is attached already ran without the declared keys that are only possibly needed.
        const ranBefore = metric !== undefined && !isCode;
        const readsRow = inputs.contexts.has("context") || inputs.contexts.has("row_context");
        const mayMiss = ranBefore || readsRow || isUsedMapping(inputs, mapping);
        const mayBeMissing = (key: string) => inputs.optional.has(key) || inputs.mayBeNone?.has(key);
        const needed = inputs.names.filter(key => !mayBeMissing(key) && (!mayMiss || inputs.required.has(key)));
        const withNone = isCode ? inputs.names.filter(key => isNoneByDefault(inputs, key)) : [];
        const complete = completeMapping(name, await columns(), open, mapping, {
          needed: new Set(needsValues ? needed : []), withNone, canPass, canUseRow: !isCode || inputs.contexts.has("row_context"),
          isJavaScript: inputs.isJavaScript,
        });
        const added = Object.keys(complete).filter(key => !Object.hasOwn(mapping, key));
        if (chosen === undefined && isMapped && added.length) console.warn(newInputs(name, added));
        mapping = complete;
      }
      const byDefault = needsValues ? defaultSettings(inputs, template, mapping, params.config, metric && current) : [];
      const all = byDefault.length ? await columns() : [];
      const withColumn = byDefault.filter(key => columnIds(all, key).length === 1);
      if (withColumn.length) {
        const taken = withColumn.filter(key => !isMapped && inputs.settings.get(key)?.isText);
        console.warn(settingsWithSource(name, taken, withColumn.filter(key => !taken.includes(key)), "dataset column", inputs));
        mapping = { ...mapping, ...Object.fromEntries(taken.map(key => [key, columnIds(all, key)[0]])) };
      }
      if (template.owner !== "system" && !inputs.isJavaScript) {
        // Python code gets None for a setting without a value, and not its default. The server fills in the settings of
        // the evaluator when an evaluation is attached or edited, so one that came later has no value.
        const params = isRecord(settings.params) ? settings.params : {};
        // A null of an earlier call says that the code of that time did not take it.
        const isOpen = (key: string) => (Object.hasOwn(params, key) ? params[key] === null && !Object.hasOwn(asked, key) : metric || !defaults.has(key));
        const added = [...inputs.settings]
          .filter(([key]) => !Object.hasOwn(mapping, key) && isOpen(key))
          .map(([key, { value }]): [string, unknown] => [key, value ?? defaults.get(key)])
          // For an empty text, the server fills in the default of the evaluator.
          .filter(([key, value]) => value != null && (!defaults.size || (defaults.has(key) && (!isBlank(value) || isBlank(defaults.get(key))))));
        if (added.length) settings = { ...settings, params: { ...params, ...Object.fromEntries(added) } };
        const replaced = added.filter(([key]) => params[key] === null);
        if (replaced.length) console.warn(settingsInPlaceOfNull(name, Object.fromEntries(replaced)));
      }
    }
    if (chosen && inputs) {
      const others = Object.keys(mapping).filter(key => !isListed(key));
      // Code that uses **kwargs may read another name, so that is only doubtful while an input is left out.
      if (others.length && (!inputs.anyName || inputs.names.some(key => !Object.hasOwn(mapping, key) && !inputs.optional.has(key)))) console.warn(notListed(name, others));
    }
    // Own code can be equal to the stored copy while the evaluator has a newer one, so it is always sent.
    const edited = metric !== undefined &&
      (code !== undefined || !sameMapping(attachedMapping, mapping) || JSON.stringify({ ...settings, mapping: 0 }) !== JSON.stringify({ ...current, mapping: 0 }));
    if (inputs) {
      // Mapping and params are final. The settings of a built-in evaluator are not read from its code.
      const found = template.owner === "system" ? { ...inputs, settings: new Map(), othersWithDefault: undefined } : inputs;
      const values = valuesOf(settings);
      const isOpen = [...inputs.names, ...(inputs.otherNames ?? []), ...inputs.contexts].some(key => !Object.hasOwn(mapping, key) && !values.has(key));
      const known = isOpen ? await columns() : [];
      const columnMapping = (keys: readonly string[]) => {
        const added = keys.filter(key => columnIds(known, key).length === 1);
        return added.length ? { added, full: { ...mappedNames(known, mapping), ...Object.fromEntries(added.map(key => [key, key])) } } : undefined;
      };
      const listed = new Set([...defaults.keys(), ...(read ? [...read.names, ...read.settings.keys(), ...(read.otherNames ?? [])] : [])]);
      const notes = misplacedConfig(name, given, { current, values: listed, isSystem: template.owner === "system" });
      if (template.owner !== "system") notes.push(...givenTwice(mapping, asked));
      notes.push(...valueWarnings(name, found, {
        columnMapping, mapping, params: isRecord(settings.params) ? settings.params : {}, asked, given: values, defaults, isStoredDefault,
        // A built-in evaluator does not get new inputs, so what a kept mapping leaves out was meant.
        isMappedByCall: chosen !== undefined || (template.owner === "system" && Object.keys(mapping).length > 0),
        isRowGiven: !needsValues, isDeclared: !code && declaredInputs(template) !== undefined, areDefaultsFilled: !metric || edited,
        hasOldVersions: read !== undefined && (hasOldVersions || code !== undefined),
        isOwnCode: code !== undefined, canPass, nulls: Object.keys(asked).filter(key => asked[key] === null),
      }));
      for (const note of notes) console.warn(note);
    }
    const unused = [...defaults].filter(([key, value]) => value != null && !isTaken(key)).map(([key]) => [key, null]);
    if (unused.length && (edited || !metric)) {
      // The server fills in the defaults of these, and the function fails on them.
      settings = { ...settings, params: { ...Object.fromEntries(unused), ...(isRecord(settings.params) ? settings.params : {}) } };
    }
    // The version the evaluation is bound to, or null when it follows the evaluator: so does one whose version is deleted.
    const pin = metric?.pinned_version_id;
    const isKept = edited && pin && String((await runningVersion(transport, id, pin, template, options))?.id) === String(pin);
    checks.push({ name, id, template, config: { ...settings, mapping }, metric, edited, chosenVersion: isKept ? pin : null });
  }

  // Every template has passed its checks: only now change anything.
  const edit = async (metric: Metric, check: { name: string; id: string; config: Record<string, unknown>; chosenVersion?: string | null }) => {
    const { name, id, config, chosenVersion } = check;
    const path = `/model-hub/develops/${datasetId}/edit_and_run_user_eval/${encodeURIComponent(metric.id)}/`;
    // Without the version, the server makes a new one of the current code and binds the evaluation to it.
    const sent = code ? config : withoutStoredCode(config);
    const body = { name, template_id: id, config: sent, model: params.model, pinned_version_id: chosenVersion, run: false };
    await transport.raw("POST", path, { body }, options);
  };
  for (const check of checks.filter(c => c.edited)) await edit(check.metric, check);
  const additions = checks.filter(c => !c.metric);
  for (const { name, id, config } of additions) {
    await datasets.evals.add(datasetId, { name, template_id: id, config, model: params.model, run: false }, options);
  }
  if (additions.length) {
    const metrics = await attached();
    for (const check of additions) {
      const matches = metrics.filter(m => m.name === check.name && m.template_id === check.id);
      if (matches.length !== 1) throw new EvalRunError("Cannot identify newly attached eval: " + check.name);
      check.metric = matches[0];
      // The server only stores the code of an evaluation that it attaches, and would run that of the evaluator.
      if (code) await edit(check.metric, check);
    }
  }

  const userEvalIds = checks.map(c => c.metric.id);
  await datasets.evals.run(datasetId, { user_eval_ids: userEvalIds }, options);
  const rows: EvalRowScore[] = [];
  const result = (status: EvalRunStatus, error: string | null = null): EvalRunResult => ({
    datasetId, datasetName, evalNames, userEvalIds, status, rows, summary: summarize(rows, evalNames), error,
  });
  if (params.wait === false) return result("pending");
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const metrics = new Map((await attached()).map(m => [m.id, m]));
    const pending: string[] = [];
    const stopped: Metric[] = [];
    for (const check of checks) {
      const metric = metrics.get(check.metric.id);
      if (!metric || metric.template_id !== check.id) return result("failed", `The run failed: '${check.name}' is no longer attached`);
      if (RUNNING.has(metric.status)) pending.push(`'${metric.name}' is ${metric.status}`);
      else if (metric.status !== "Completed") stopped.push(metric);
      check.metric = metric;
    }
    if (stopped.length) {
      // After a failed run, the list says "Failed" until the next run has ended. The table has the state of that run.
      const table = (await datasets.get(datasetId, { column_config_only: true }, options)).column_config ?? [];
      const stateOf = (metric: Metric) => table.find(col => col?.id && col.id === metric.column_id)?.status ?? "";
      // One that failed for some rows only has ended, and the other rows have their results.
      const unended = stopped.filter(metric => stateOf(metric) !== "PartialCompleted");
      const failed = unended.filter(metric => !RUNNING.has(stateOf(metric)) && stateOf(metric) !== "Completed");
      if (failed.length) {
        const reasons = await failureReasons(datasets, datasetId, failed, options);
        const states = failed.map((metric, i) => `'${metric.name}' is ${stateOf(metric) || metric.status}${reasons[i] ? ` (${reasons[i]})` : ""}`);
        return result("failed", `The run failed: ${states.join(", ")}`);
      }
      // For one that has just ended, the list follows at the next look.
      pending.push(...unended.map(metric => `'${metric.name}' is ${RUNNING.has(stateOf(metric)) ? stateOf(metric) : "Running"}`));
    }
    if (!pending.length) break;
    const remaining = deadline - Date.now();
    if (remaining <= 0) {
      return result("pending", `No result after ${timeoutMs / 1000} seconds: ${pending.join(", ")}. The platform may still finish the run; ` +
        "its scores are then in the dataset. Pass a longer timeoutMs to wait for them.");
    }
    await new Promise(resolve => setTimeout(resolve, Math.min(remaining, pollIntervalMs)));
  }
  const scored = [];
  for (const { metric, name, template } of checks) {
    if (!metric.column_id) throw new EvalRunError("Missing score column for " + name);
    const limit = await threshold(transport, metric, template, passThreshold, options);
    scored.push({ name, columnId: metric.column_id, limit });
  }

  const seen = new Set<string>();
  let cursor: string | undefined;
  for (let index = 0; ; index++) {
    const { metadata, table } = await datasets.get(datasetId, {
      exact_snapshot: true, page_size: 100, current_page_index: index, cursor,
    }, options);
    if (!metadata?.is_exact || metadata.error_messages?.length || !table?.length) {
      throw new EvalRunError("Dataset is empty or scored snapshot is incomplete");
    }
    for (const row of table) {
      if (!row?.row_id || seen.has(row.row_id)) throw new EvalRunError("Missing or repeated row ID");
      seen.add(row.row_id);
      const cells = row as Record<string, unknown>;
      const results = scored.map(({ name, columnId, limit }) => ({ name, ...parseCell(cells[columnId], limit) }));
      rows.push({
        rowIndex: rows.length, rowId: row.row_id,
        scores: Object.fromEntries(results.map(r => [r.name, r.score])),
        passed: Object.fromEntries(results.map(r => [r.name, r.passed])),
        results: Object.fromEntries(results.map(r => [r.name, r.result])),
        errors: Object.fromEntries(results.map(r => [r.name, r.error])),
      });
    }
    if (!metadata.has_more) {
      if (rows.length !== metadata.total_rows) throw new EvalRunError("Incomplete dataset row count");
      break;
    }
    if (!metadata.next_cursor || metadata.next_cursor === cursor || metadata.next_page_index !== index + 1) {
      throw new EvalRunError("Missing or repeated dataset cursor");
    }
    cursor = metadata.next_cursor;
  }
  return result(...outcome(rows, evalNames));
}
