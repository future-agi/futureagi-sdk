import { isRecord } from "../errors";
import type { DatasetTableColumn, EvalTemplateDetailResponseResult } from "../models";
import type { RequestOptions, Transport } from "../transport";
import { DatasetsResource } from "./base";
import type { Evals, TraceScoreStatus } from "./evals";

export interface EvalRunParams {
  /** Dataset UUID or exact name. */
  dataset: string;
  /** One or more exact evaluation names. */
  evalTemplates: string | readonly string[];
  /** Settings for a newly attached evaluation. mapping maps input names to column IDs. */
  config?: Record<string, unknown>;
  model?: string;
  wait?: boolean;
  timeoutMs?: number;
  pollIntervalMs?: number;
  /** Override the numeric threshold for this report only, without changing the template. */
  passThreshold?: number;
}

export interface EvalRowScore {
  rowId: string;
  rowIndex: number;
  scores: Record<string, number | null>;
  results: Record<string, unknown>;
  passed: Record<string, boolean | null>;
  errors: Record<string, string | null>;
}

export interface EvalRunSummary {
  totalRows: number;
  passed: number;
  failed: number;
  pending: number;
  passRate: number;
  perEval: Record<string, {
    passed: number;
    failed: number;
    pending: number;
    averageScore: number | null;
    passRate: number;
  }>;
}

export interface EvalRunResult {
  datasetId: string;
  datasetName: string | null;
  evalNames: string[];
  userEvalIds: string[];
  status: TraceScoreStatus;
  rows: EvalRowScore[];
  summary: EvalRunSummary;
}

export class EvalRunError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "EvalRunError";
  }
}

interface Metric {
  id: string;
  name: string;
  template_id: string;
  status: string;
  column_id?: string;
  pinned_version_id?: string;
  config?: unknown;
}

function checkedThreshold(raw: unknown): number {
  const value = typeof raw === "string" && raw.trim() ? Number(raw) : raw;
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0 || value > 1) {
    throw new EvalRunError("passThreshold must be between 0 and 1");
  }
  return value;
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
  const pin = metric.pinned_version_id;
  if (pin || template.has_unsaved_changes || (template.version_count ?? 0) > 1) {
    const id = metric.template_id;
    const data = await transport.raw("GET", "/model-hub/eval-templates/" + encodeURIComponent(id) + "/versions/", {}, options);
    if (!isRecord(data) || data.template_id !== id || !Array.isArray(data.versions)) {
      throw new EvalRunError("Invalid versions for eval template " + id);
    }
    // The server returns live versions in descending order. A deleted pin
    // falls back to the default, or the newest if none is marked default.
    const versions = data.versions.filter(v => isRecord(v) && v.deleted !== true);
    const version = versions.find(v => pin && String(v.id) === String(pin)) ?? versions.find(v => v.is_default) ?? versions[0];
    if (!version && pin) throw new EvalRunError("Cannot resolve pinned version for eval template " + id);
    if (version?.pass_threshold != null) return checkedThreshold(version.pass_threshold);
  }
  return checkedThreshold(template.pass_threshold ?? 0.5);
}

function autoMapping(columns: Array<DatasetTableColumn | null>, template: EvalTemplateDetailResponseResult) {
  const config = isRecord(template.config) ? template.config : {};
  const keys = template.required_keys?.length ? template.required_keys : config.requiredKeys ?? [];
  if (!Array.isArray(keys)) throw new EvalRunError("Invalid template inputs");
  const optional = config.optional_keys ?? config.optionalKeys;
  const mapping: Array<[string, string]> = [];
  for (const key of keys) {
    if (typeof key !== "string" || !key) throw new EvalRunError("Missing template input name");
    const matches = columns.filter(col => col?.id && col.name === key);
    if (!matches.length && Array.isArray(optional) && optional.includes(key)) continue;
    if (matches.length !== 1) throw new EvalRunError("Expected one column named " + key + "; supply config.mapping with column IDs");
    mapping.push([key, matches[0]!.id!]);
  }
  return Object.fromEntries(mapping);
}

function parseCell(cell: unknown, limit: number) {
  if (!isRecord(cell) || (cell.status != null && cell.status !== "pass")) {
    return { score: null, result: null, passed: false, error: "Missing or errored evaluation cell" };
  }
  const result = cell.cell_value;
  let value = isRecord(result) ? result.score : result;
  if (typeof value === "string") {
    let text = value.trim().toLowerCase();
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
  return { score: null, result: result ?? null, passed: false, error: "Unscorable evaluation result" };
}

function summarize(rows: EvalRowScore[], names: string[]): EvalRunSummary {
  const totalRows = rows.length;
  const ratio = (count: number) => totalRows ? Number((count / totalRows).toFixed(4)) : 0;
  const passed = rows.filter(row => names.every(name => row.passed[name])).length;
  const perEval = Object.fromEntries(names.map(name => {
    const count = rows.filter(row => row.passed[name]).length;
    const values = rows.map(row => row.scores[name]).filter((n): n is number => n != null);
    return [name, {
      passed: count, failed: totalRows - count, pending: 0, passRate: ratio(count),
      averageScore: values.length ? Number((values.reduce((a, b) => a + b, 0) / values.length).toFixed(4)) : null,
    }];
  }));
  return { totalRows, passed, failed: totalRows - passed, pending: 0, passRate: ratio(passed), perEval };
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
  let columns: Array<DatasetTableColumn | null> | undefined;
  const checks = [];
  for (const name of evalNames) {
    const matches = existing.filter(m => m.name === name);
    if (matches.length > 1) throw new EvalRunError("Ambiguous attached evaluation: " + name);
    let id = matches[0]?.template_id;
    if (!id) {
      const result = await evals.templates.list({ search: name, page_size: 100, owner_filter: "all", filters: { names: [name] } }, options);
      const templates = result.items?.filter(t => t?.name === name && t.id) ?? [];
      const selected = templates.find(t => t?.owner === "user") ?? templates[0];
      if (!selected?.id) throw new EvalRunError("Eval template not found: " + name);
      id = selected.id;
    }
    const template = await evals.templates.get(id, options);
    const config = { ...params.config };
    if (!matches.length && !Object.hasOwn(config, "mapping")) {
      columns ??= (await datasets.get(datasetId, { column_config_only: true }, options)).column_config ?? [];
      config.mapping = autoMapping(columns, template);
    }
    checks.push({ name, id, template, config, metric: matches[0] });
  }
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
    }
  }

  const userEvalIds = checks.map(c => c.metric.id);
  await datasets.evals.run(datasetId, { user_eval_ids: userEvalIds }, options);
  const rows: EvalRowScore[] = [];
  const result = (status: TraceScoreStatus): EvalRunResult => ({
    datasetId, datasetName, evalNames, userEvalIds, status, rows, summary: summarize(rows, evalNames),
  });
  if (params.wait === false) return result("pending");
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const metrics = new Map((await attached()).map(m => [m.id, m]));
    let pending = false;
    for (const check of checks) {
      const metric = metrics.get(check.metric.id);
      if (!metric || metric.template_id !== check.id) return result("failed");
      if (["NotStarted", "Queued", "Running", "Processing"].includes(metric.status)) pending = true;
      else if (metric.status !== "Completed") return result("failed");
      check.metric = metric;
    }
    if (!pending) break;
    const remaining = deadline - Date.now();
    if (remaining <= 0) return result("pending");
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
  return result("completed");
}
